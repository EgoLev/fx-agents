"""Small provider contract, inspired by AgentLab's provider boundary.

Normalized proposals and usage are separate from original provider evidence.
JSON adapters make independent requests; the opt-in Ollama tool adapter accepts
an exactly prepared, journalled conversation from the native host.
"""
from dataclasses import asdict, dataclass
import os
import json
import sys
import time

from framex.tools import ToolResponseError, model_live


def reject_nonfinite(_value):
    raise ValueError("non-finite JSON number")


def utf8_safe(value):
    """False for escaped lone surrogates, valid JSON that no UTF-8 journal can store."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except (ValueError, TypeError):
        return False
    return True


SURROGATE = "Provider response contained an incomplete Unicode character; return complete characters."


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    model: str
    endpoint: str
    key_env: str = "OPENAI_API_KEY"
    effort: str = ""
    adapter_version: str = "praxis-json-1"
    timeout_seconds: int | None = None
    max_output_tokens: int | None = None
    thinking: bool | None = None
    temperature: float | None = None

    def __post_init__(self):
        if self.adapter_version not in {"praxis-json-1", "praxis-json-2", "praxis-ollama-tools-1", "praxis-ollama-tools-2", "praxis-openai-responses-1", "praxis-openrouter-tools-1", "praxis-chatgpt-responses-1"}:
            raise ValueError("unsupported pinned provider adapter")
        if self.adapter_version == "praxis-json-1":
            if any(value is not None for value in (self.timeout_seconds, self.max_output_tokens, self.thinking, self.temperature)):
                raise ValueError("legacy adapter cannot accept v2 generation options")
            return
        # The ChatGPT subscription speaks the same Responses dialogue; only the transport differs.
        responses = self.adapter_version in {"praxis-openai-responses-1", "praxis-chatgpt-responses-1"}
        openrouter = self.adapter_version == "praxis-openrouter-tools-1"
        if self.provider != ("openai" if responses or openrouter else "ollama"):
            raise ValueError("pinned adapter and provider do not match")
        from framex.provider import validate_endpoint
        validate_endpoint(self.endpoint)
        if openrouter:
            from urllib.parse import urlsplit
            if not urlsplit(self.endpoint).path.endswith("/chat/completions"):
                raise ValueError("OpenRouter adapter requires a /chat/completions endpoint")
            if self.thinking is not None or self.temperature is not None or self.effort:
                raise ValueError("OpenRouter v1 uses model defaults for reasoning and temperature")
            if not isinstance(self.key_env, str) or not self.key_env.isidentifier():
                raise ValueError("credential environment variable name is required")
        if responses:
            from urllib.parse import urlsplit
            if not urlsplit(self.endpoint).path.endswith("/responses"):
                raise ValueError("Responses adapter requires an explicit /responses endpoint")
            if self.thinking is not None or self.temperature is not None:
                raise ValueError("Responses reasoning uses effort, without Ollama thinking or temperature options")
            if self.effort not in {"low", "medium", "high", "xhigh", "max"}:
                raise ValueError("Responses reasoning effort must be explicitly selected")
            if not isinstance(self.key_env, str) or not self.key_env.isidentifier():
                raise ValueError("credential environment variable name is required")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("a model is required")
        # Upper bounds match the explicit --model-timeout / --model-output-tokens options.
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 600:
            raise ValueError("model request timeout must be 1..600 seconds")
        if type(self.max_output_tokens) is not int or not 128 <= self.max_output_tokens <= 32768:
            raise ValueError("model output limit must be 128..32768 tokens")
        if self.thinking is not None and type(self.thinking) is not bool:
            raise ValueError("thinking must be an explicit boolean or unset")
        if self.temperature is not None and (type(self.temperature) not in (int, float) or not 0 <= self.temperature <= 2):
            raise ValueError("temperature must be 0..2 or unset")

    def snapshot(self):
        return asdict(self)

    @classmethod
    def environment(cls):
        provider = os.environ.get("FRAMEX_MODEL_PROVIDER", "ollama")
        model = os.environ.get("FRAMEX_MODEL", "")
        if provider not in {"ollama", "openai"} or not model.strip():
            raise ValueError("set FRAMEX_MODEL and provider ollama or openai")
        endpoint = os.environ.get("FRAMEX_MODEL_ENDPOINT", "http://127.0.0.1:11434" if provider == "ollama"
                                  else "https://api.openai.com/v1/chat/completions")
        from framex.provider import validate_endpoint, validate_url
        from urllib.parse import urlsplit
        adapter = os.environ.get("PRAXIS_MODEL_ADAPTER", "praxis-json-2" if provider == "ollama" else "praxis-json-1")
        if provider == "ollama" or adapter in {"praxis-openai-responses-1", "praxis-openrouter-tools-1", "praxis-chatgpt-responses-1"}:
            validate_endpoint(endpoint)
        else:
            validate_url(endpoint)
        if urlsplit(endpoint).query:
            raise ValueError("model endpoint must not contain a query")
        options = {}
        if adapter in {"praxis-json-2", "praxis-ollama-tools-1", "praxis-ollama-tools-2", "praxis-openai-responses-1", "praxis-openrouter-tools-1", "praxis-chatgpt-responses-1"}:
            thinking = os.environ.get("PRAXIS_MODEL_THINK")
            if thinking not in (None, "true", "false"):
                raise ValueError("PRAXIS_MODEL_THINK must be true or false, or unset")
            options = {"timeout_seconds": int(os.environ.get("PRAXIS_MODEL_TIMEOUT", "60")),
                       "max_output_tokens": int(os.environ.get("PRAXIS_MODEL_OUTPUT_TOKENS", "4096")),
                       "thinking": None if thinking is None else thinking == "true",
                       "temperature": float(os.environ["PRAXIS_MODEL_TEMPERATURE"]) if "PRAXIS_MODEL_TEMPERATURE" in os.environ else None}
        return cls(provider, model, endpoint, os.environ.get("FRAMEX_MODEL_KEY_ENV", "OPENAI_API_KEY"),
                   os.environ.get("FRAMEX_MODEL_EFFORT", ""), adapter, **options)


# Account errors: the provider refused this account (credentials, access, credit or
# quota). No later call in the task can succeed, so the task ends at once.
ACCOUNT_STATUSES = {401, 402, 403}


def account_error(exc, key=""):
    """The account error's journal evidence for a received ProviderHTTPError, or None
    for any other HTTP failure (a plain 429 rate limit, 404, 5xx, ...). A provider
    type or code that contains the credential is dropped, like any credential echo."""
    if exc.status not in ACCOUNT_STATUSES and exc.category != "insufficient_quota":
        return None
    error = {"status": exc.status, "category": exc.category}
    error.update((name, value) for name, value in (("type", exc.error_type), ("code", exc.error_code))
                 if value and not (key and key in value))
    return error


def account_message(error):
    """The fixed diagnostic: status and category, then the provider's type and code when present."""
    detail = ", ".join(f"{key} {error[key]}" for key in ("type", "code") if key in error)
    return f"provider request failed: HTTP {error['status']} {error['category']}" + (f" ({detail})" if detail else "")


def account_refusal(exc, provider):
    """For a provider account error: a Refused that becomes a definite failed receipt carrying the
    error as evidence (usage unknown), after saying why on stderr (the host's stderr is the
    engine's, so the CLI shows it). None for any other HTTP failure."""
    key = os.environ.get(provider.get("key_env") or "", "") if isinstance(provider, dict) else ""
    error = account_error(exc, key)
    if error is None:
        return None
    from .runtime import Refused
    message = account_message(error)
    print("FrameX-Agents: " + message, file=sys.stderr, flush=True)
    refusal = Refused(message)
    refusal.evidence = {"provider": provider, "account_error": error, "usage_tokens": None,
                        "response_status": "account_error"}
    return refusal


def recorded_account_error(calls):
    """The evidence of an account error already recorded in this task's receipts, or None."""
    for call in calls:
        if call["reply"] is None or json.loads(call["request"])["tool"] not in {"_praxis_plan", "_praxis_delegate"}:
            continue
        reply = json.loads(call["reply"])
        evidence = reply.get("evidence")
        if not reply.get("ok") and isinstance(evidence, dict) and evidence.get("response_status") == "account_error":
            return reply["error"], evidence
    return None


@dataclass(frozen=True)
class ModelReply:
    proposal: object
    evidence: dict
    tokens: int | None
    problem: str | None = None
    response_status: str = "complete"
    elapsed_seconds: float | None = None


def token_usage(evidence, provider):
    if provider == "ollama":
        values = [evidence.get("prompt_eval_count"), evidence.get("eval_count")]
    else:
        usage = evidence.get("usage") or {}
        values = [usage.get("prompt_tokens"), usage.get("completion_tokens")] if isinstance(usage, dict) else [None, None]
    return sum(values) if all(type(n) is int and n >= 0 for n in values) else None


def usage_split(evidence, provider):
    """Reported (input, output) tokens of one response, or None when either is
    missing. Cached input is counted as ordinary input, an upper bound for cost."""
    if not isinstance(evidence, dict):
        return None
    if provider == "ollama":
        values = [evidence.get("prompt_eval_count"), evidence.get("eval_count")]
    else:
        usage = evidence.get("usage")
        if not isinstance(usage, dict):
            return None
        values = ([usage.get("input_tokens"), usage.get("output_tokens")] if "input_tokens" in usage
                  else [usage.get("prompt_tokens"), usage.get("completion_tokens")])
    return tuple(values) if all(type(n) is int and n >= 0 for n in values) else None


class JsonProvider:
    def __init__(self, config):
        self.config = ModelConfig(**config)

    def complete(self, prompt, context, *, schema=None):
        if self.config.adapter_version == "praxis-openrouter-tools-1":
            from .openrouter import prepare_json
            return self.complete_tools(prepare_json(self.config.snapshot(), prompt, context, schema))
        if self.config.adapter_version in {"praxis-openai-responses-1", "praxis-chatgpt-responses-1"}:
            from .responses import prepare_json
            return self.complete_tools(prepare_json(self.config.snapshot(), prompt, context, schema))
        if self.config.adapter_version in {"praxis-json-2", "praxis-ollama-tools-1", "praxis-ollama-tools-2"}:
            return self._complete_v2(prompt, context, schema)
        # Each native host is a dedicated subprocess, not a shared provider server.
        keys = {"FRAMEX_MODEL_PROVIDER": self.config.provider, "FRAMEX_MODEL": self.config.model,
                "FRAMEX_MODEL_ENDPOINT": self.config.endpoint, "FRAMEX_MODEL_KEY_ENV": self.config.key_env,
                "FRAMEX_MODEL_EFFORT": self.config.effort}
        previous = {key: os.environ.get(key) for key in (*keys, "FRAMEX_MODEL_TEMPERATURE")}
        try:
            os.environ.update(keys)
            os.environ.pop("FRAMEX_MODEL_TEMPERATURE", None)
            try:
                output, evidence = model_live({"prompt": prompt, "input": context}, self.config.provider)
            except ToolResponseError as exc:
                # A response arrived and its evidence is known. Record invalid data;
                # the rule feedback path may ask for a new bounded proposal.
                output, evidence = {"invalid": "Model response was not valid JSON"}, exc.evidence
            if not (utf8_safe(output) and utf8_safe(evidence)):
                # Keep the evidence as ASCII-escaped text; the journal cannot store it raw.
                output, evidence = {"invalid": SURROGATE}, {"escaped_evidence": json.dumps(evidence)}
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return ModelReply(output, evidence, token_usage(evidence, self.config.provider))

    def _complete_v2(self, prompt, context, schema):
        config = self.config
        payload = {"model": config.model, "stream": False, "format": schema or "json",
                   "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": context}],
                   "options": {"num_predict": config.max_output_tokens}}
        if config.thinking is not None:
            payload["think"] = config.thinking
        if config.temperature is not None:
            payload["options"]["temperature"] = config.temperature
        return self._dispatch(payload)

    def complete_tools(self, payload):
        from . import cooperation, tool_dialogue
        if self.config.adapter_version == "praxis-openrouter-tools-1":
            if not tool_dialogue.within_limit(payload):
                raise ValueError("OpenRouter conversation exceeds the request bound")
            return self._dispatch_openrouter(payload)
        if self.config.adapter_version in {"praxis-openai-responses-1", "praxis-chatgpt-responses-1"}:
            if not tool_dialogue.within_limit(payload):
                raise ValueError("Responses conversation exceeds the request bound")
            return self._dispatch_responses(payload)
        if self.config.adapter_version not in {tool_dialogue.ADAPTER, cooperation.ADAPTER}:
            raise ValueError("native tools require the pinned Ollama tools adapter")
        if not tool_dialogue.within_limit(payload):
            raise ValueError("tool conversation exceeds the request bound")
        return self._dispatch(payload, native=True)

    def _dispatch_openrouter(self, payload):
        from framex.provider import _exchange, ProviderHTTPError
        from . import openrouter
        from .grounding import strict_json
        config = self.config
        key = os.environ.get(config.key_env, "")
        if not key or any(c.isspace() for c in key):
            raise ValueError("provider credential is missing or invalid")
        started = time.monotonic()
        try:
            raw = _exchange({"url": config.endpoint, "method": "POST", "headers": {"Authorization": "Bearer " + key},
                             "payload": payload}, timeout=config.timeout_seconds, max_bytes=1048576)
        except ProviderHTTPError as exc:
            if account_error(exc):
                raise  # an account error ends the task (assistant.py); no feedback round
            # A known HTTP failure supplied no usable proposal. Keep usage
            # unknown; the native limited-task gate stops before local effects.
            # A timeout/disconnect still propagates as an uncertain intention.
            return ModelReply(None, {"http_error": {"status": exc.status, "category": exc.category}}, None,
                              f"OpenRouter rejected the request (HTTP {exc.status}); no proposal was received.",
                              "http_error", round(time.monotonic() - started, 6))
        elapsed = round(time.monotonic() - started, 6)
        if key.encode() in raw:
            return ModelReply(None, {"withheld": "provider echoed a credential"}, None,
                              "Provider evidence withheld because it contains a credential.", "credential_echo", elapsed)
        try:
            evidence = strict_json(raw)
        except (ValueError, UnicodeError, RecursionError):
            return ModelReply(None, {"raw_utf8": raw.decode("utf-8", errors="replace")}, None,
                              "Provider returned an invalid JSON envelope.", "invalid_envelope", elapsed)
        if key in json.dumps(evidence, ensure_ascii=False):
            return ModelReply(None, {"withheld": "provider echoed a credential"}, None,
                              "Provider evidence withheld because it contains a credential.", "credential_echo", elapsed)
        if not isinstance(evidence, dict):
            return ModelReply(None, {"envelope": evidence}, None,
                              "Provider returned a non-object envelope.", "invalid_envelope", elapsed)
        tokens = token_usage(evidence, config.provider)
        proposal, problem = openrouter.decode(evidence, native=bool(payload.get("tools")))
        previous = {call["id"] for item in payload["messages"] for call in item.get("tool_calls", [])}
        value = openrouter.message(evidence)
        if not problem and value is not None and any(identity in previous for identity in openrouter.call_ids(value)):
            proposal, problem = None, "Provider reused a previous tool call ID; no calls were executed."
        return ModelReply(proposal, evidence, tokens, problem, "invalid_response" if problem else "complete", elapsed)

    def _dispatch_responses(self, payload):
        from framex.provider import _exchange
        from .grounding import strict_json
        config = self.config
        if config.adapter_version == "praxis-chatgpt-responses-1":
            return self._chatgpt(payload)
        key = os.environ.get(config.key_env, "")
        if not key or any(c.isspace() for c in key):
            raise ValueError("provider credential is missing or invalid")
        started = time.monotonic()
        # Configuration validates HTTPS or loopback HTTP (synthetic fixtures).
        # Headers are sent only here, never included in prepared request evidence.
        raw = _exchange({"url": config.endpoint, "method": "POST", "headers": {"Authorization": "Bearer " + key},
                         "payload": payload}, timeout=config.timeout_seconds, max_bytes=1048576)
        elapsed = round(time.monotonic() - started, 6)
        if key.encode() in raw:
            return ModelReply(None, {"withheld": "provider echoed a credential"}, None,
                              "Provider evidence withheld because it contains a credential.", "credential_echo", elapsed)
        try:
            evidence = strict_json(raw)
        except (ValueError, UnicodeError, RecursionError):
            return ModelReply(None, {"raw_utf8": raw.decode("utf-8", errors="replace")}, None,
                              "Provider returned an invalid JSON envelope.", "invalid_envelope", elapsed)
        if key in json.dumps(evidence, ensure_ascii=False):
            return ModelReply(None, {"withheld": "provider echoed a credential"}, None,
                              "Provider evidence withheld because it contains a credential.", "credential_echo", elapsed)
        if not isinstance(evidence, dict):
            return ModelReply(None, {"envelope": evidence}, None,
                              "Provider returned a non-object envelope.", "invalid_envelope", elapsed)
        return self._responses_reply(payload, evidence, elapsed)

    @staticmethod
    def _responses_tokens(evidence):
        usage = evidence.get("usage")
        values = [usage.get(k) for k in ("input_tokens", "output_tokens")] if isinstance(usage, dict) else []
        return sum(values) if len(values) == 2 and all(type(n) is int and n >= 0 for n in values) else None

    def _chatgpt(self, payload):
        """One request over the ChatGPT subscription. A sign-in problem, a refused sign-in or the
        plan's usage limit ends the task like an account error; other failures yield no proposal."""
        from framex.provider import ProviderHTTPError
        from . import chatgpt
        started = time.monotonic()
        try:
            evidence = chatgpt.respond(payload, timeout=self.config.timeout_seconds, endpoint=self.config.endpoint)
        except chatgpt.ChatGPTError as exc:
            elapsed = round(time.monotonic() - started, 6)
            if exc.kind == "sign_in" or exc.status in (401, 403):
                print("FrameX-Agents: " + str(exc), file=sys.stderr, flush=True)
                raise ProviderHTTPError(exc.status or 401, "chatgpt_sign_in") from None
            if exc.status == 429:
                print("FrameX-Agents: " + str(exc), file=sys.stderr, flush=True)
                raise ProviderHTTPError(429, "insufficient_quota") from None
            evidence = {"http_error": {"status": exc.status, "category": "chatgpt"}} if exc.status else {"stream_error": str(exc)[:300]}
            return ModelReply(None, evidence, None, f"ChatGPT gave no usable answer ({exc}); no proposal was received.",
                              "http_error" if exc.status else "invalid_envelope", elapsed)
        elapsed = round(time.monotonic() - started, 6)
        if not isinstance(evidence, dict) or not utf8_safe(evidence):
            return ModelReply(None, {"envelope": "invalid"}, None, "Provider returned an invalid response.", "invalid_envelope", elapsed)
        return self._responses_reply(payload, evidence, elapsed)

    def _responses_reply(self, payload, evidence, elapsed):
        from . import responses
        tokens = self._responses_tokens(evidence)
        if evidence.get("status") != "completed" or evidence.get("error") is not None or evidence.get("incomplete_details") is not None:
            return ModelReply(None, evidence, tokens, "Provider response was incomplete or failed; no calls were executed.", "incomplete", elapsed)
        output, problem = responses.decode(evidence, native=bool(payload.get("tools")))
        previous = {item["call_id"] for item in payload["input"] if item.get("type") == "function_call"}
        if not problem and any(item.get("call_id") in previous for item in evidence["output"] if item.get("type") == "function_call"):
            output, problem = None, "Provider reused a previous tool call ID; no calls were executed."
        return ModelReply(output, evidence, tokens, problem, "invalid_response" if problem else "complete", elapsed)

    def _dispatch(self, payload, *, native=False):
        from framex.provider import post_json
        from framex.tools import model_json
        config = self.config
        started = time.monotonic()
        # One dispatch only. Transport failure leaves the durable caller intention
        # uncertain; a received invalid/incomplete response is preserved for repair.
        raw = post_json(config.endpoint, payload, timeout=config.timeout_seconds, max_bytes=262144)
        elapsed = round(time.monotonic() - started, 6)
        try:
            if native:
                from .grounding import strict_json
                evidence = strict_json(raw)
            else:
                evidence = json.loads(raw, parse_constant=reject_nonfinite)
        except (ValueError, UnicodeError, RecursionError):
            return ModelReply(None, {"raw_utf8": raw.decode("utf-8", errors="replace")}, None,
                              "Provider returned an invalid JSON envelope.", "invalid_envelope", elapsed)
        if not utf8_safe(evidence):
            return ModelReply(None, {"raw_utf8": raw.decode("utf-8", errors="replace")}, None,
                              SURROGATE, "invalid_envelope", elapsed)
        if not isinstance(evidence, dict):
            return ModelReply(None, {"envelope": evidence}, None,
                              "Provider returned a non-object envelope.", "invalid_envelope", elapsed)
        tokens = token_usage(evidence, config.provider)
        if evidence.get("done") is not True or evidence.get("done_reason") == "length":
            return ModelReply(None, evidence, tokens,
                              ("Provider response was incomplete; return a shorter complete tool response." if native else
                               "Provider response was incomplete; return a shorter complete JSON response."), "incomplete", elapsed)
        if native:
            from .tool_dialogue import proposal
            output, problem = proposal(evidence.get("message"))
            return ModelReply(output, evidence, tokens, problem,
                              "invalid_tool_message" if problem else "complete", elapsed)
        try:
            output, _ = model_json(evidence["message"]["content"], evidence)
            json.dumps(output, allow_nan=False)
        except (ValueError, KeyError, TypeError, AttributeError):
            return ModelReply(None, evidence, tokens, "Model response was not valid JSON.", "invalid_json", elapsed)
        if not utf8_safe(output):
            return ModelReply(None, evidence, tokens, SURROGATE, "invalid_json", elapsed)
        return ModelReply(output, evidence, tokens, elapsed_seconds=elapsed)
