"""Model calls for DreamRAG, each with a receipt: purpose, model, tokens, cost, latency.

Calls are recorded per model in recorded/calls/<model>.jsonl and replayed by default,
so every analysis runs offline and gives the same numbers. A replayed receipt says
mode "replay" and shows the latency measured when the call was recorded. --live asks
the model for calls that are not recorded yet; --refresh asks again for every call.

Transport: framex.tools.model_live, OpenAI-compatible, to one of two services (transport()):
  openrouter  https://openrouter.ai, key OPENROUTER_API_KEY, model ids as recorded (openai/gpt-6-luna)
  openai      https://api.openai.com, key OPENAI_API_KEY, the same model without its prefix (gpt-6-luna)
DREAMRAG_TRANSPORT=openrouter|openai chooses; without it, OpenRouter when its key is set, else OpenAI for
openai/... models when OPENAI_API_KEY is set. Calls are recorded under the model id (openai/gpt-6-luna)
whichever service answered, so a recording replays the same; each record names its transport. Keys are
read from the environment and never written anywhere.

Models.caller(model) gives the call the agent's answer core expects (dreamrag_pipeline):
call(purpose, system, user, prompt_name) -> (output, receipt).
"""

import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "src")]
from framex import tools  # noqa: E402

from framex_agents import dreamrag_pipeline  # noqa: E402

PRICES = json.loads((HERE / "prices.json").read_text())
STORE = Path(os.environ.get("DREAMRAG_CALLS", HERE / "recorded" / "calls"))  # override for trial runs
ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
# temperature: OpenRouter passes 0 to models that accept it; OpenAI's gpt-6 models accept only their default.
TRANSPORTS = {"openrouter": {"endpoint": ENDPOINT, "key_env": "OPENROUTER_API_KEY", "temperature": "0"},
              "openai": {"endpoint": "https://api.openai.com/v1/chat/completions", "key_env": "OPENAI_API_KEY",
                         "temperature": None}}


def transport(model):
    """The service for a live call: {"name", "endpoint", "key_env", "model"} (the model id that service uses)."""
    name = os.environ.get("DREAMRAG_TRANSPORT")
    if name is None:
        name = ("openai" if not os.environ.get("OPENROUTER_API_KEY") and os.environ.get("OPENAI_API_KEY")
                and model.startswith("openai/") else "openrouter")
    if name not in TRANSPORTS:
        raise ValueError("DREAMRAG_TRANSPORT is openrouter or openai")
    return {"name": name, **TRANSPORTS[name], "model": model.removeprefix("openai/") if name == "openai" else model}


def stored_user(user):
    """A long user message (a whole conversation) is stored as its hash and length: it is
    rebuilt exactly from the dataset by the same command, and the key covers it anyway."""
    if len(user) <= 4000:
        return {"user": user}
    return {"user": None, "user_sha256": hashlib.sha256(user.encode()).hexdigest(), "user_chars": len(user)}


class NotRecorded(LookupError):
    pass


def slug(model):
    return model.replace("/", "--")


def price(model, input_tokens, output_tokens):
    entry = PRICES["models"].get(model)
    if entry is None or input_tokens is None or output_tokens is None:
        return None
    return round((input_tokens * entry["input"] + output_tokens * entry["output"]) / 1_000_000, 8)


def prompt(name):
    """Versioned prompts: the agent's own prompt files, src/framex_agents/prompts/dreamrag/<name>.txt; the file
    name is part of every receipt."""
    return dreamrag_pipeline.prompt(name)


class Models:
    """mode: replay (default), live (call what is missing), refresh (call everything)."""

    def __init__(self, mode="replay", store=STORE):
        if mode not in ("replay", "live", "refresh"):
            raise ValueError("mode must be replay, live or refresh")
        self.mode, self.store = mode, Path(store)
        self.records = {}
        self.spent = 0.0
        self.lock = threading.Lock()  # calls may run in parallel threads

    def _load(self, model):
        if model not in self.records:
            path = self.store / f"{slug(model)}.jsonl"
            self.records[model] = {}
            if path.exists():
                for line in path.read_text().splitlines():
                    if line:
                        record = json.loads(line)
                        self.records[model][record["key"]] = record
        return self.records[model]

    def _append(self, model, record):
        with self.lock:
            self._write(model, record)

    def _write(self, model, record):
        self.store.mkdir(parents=True, exist_ok=True)
        with (self.store / f"{slug(model)}.jsonl").open("a") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._load(model)[record["key"]] = record

    def call(self, purpose, model, system_prompt, user, prompt_name):
        """One JSON-answering call. Returns (output or None, receipt)."""
        identity = [model, prompt_name, system_prompt, user]
        key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]
        with self.lock:
            records = self._load(model)
        record = records.get(key)
        if record is None or self.mode == "refresh":
            if self.mode == "replay":
                raise NotRecorded(f"{purpose} call for {model} is not recorded (key {key}); use --live")
            record = self._live(key, model, system_prompt, user, prompt_name)
            self._append(model, record)
            mode = "live"
        else:
            mode = "replay"
        receipt = {"purpose": purpose, "model": model, "prompt": prompt_name, "key": key, "mode": mode,
                   "input_tokens": record.get("input_tokens"), "output_tokens": record.get("output_tokens"),
                   "cost_usd": price(model, record.get("input_tokens"), record.get("output_tokens")),
                   "provider_cost_usd": record.get("provider_cost_usd"),
                   "latency_ms": record.get("latency_ms"), "latency": "measured" if mode == "live" else "recorded",
                   "recorded_at": record.get("recorded_at"), "error": record.get("error")}
        return record.get("output"), receipt

    def _live(self, key, model, system_prompt, user, prompt_name):
        service = transport(model)
        if not os.environ.get(service["key_env"]):
            raise NotRecorded(f"{prompt_name} call for {model} is not recorded and {service['key_env']} is not set "
                              f"for a live call through {service['name']}")
        settings = {"FRAMEX_MODEL_PROVIDER": "openai", "FRAMEX_MODEL_ENDPOINT": service["endpoint"],
                    "FRAMEX_MODEL": service["model"], "FRAMEX_MODEL_KEY_ENV": service["key_env"],
                    "FRAMEX_MODEL_RETRY": "1", "FRAMEX_MODEL_TIMEOUT": "180",
                    "FRAMEX_MODEL_JSON_EXTRACT": "1"}  # a reply with text around its JSON object is read, for every model
        if service["temperature"] is not None:
            settings["FRAMEX_MODEL_TEMPERATURE"] = service["temperature"]
        started = time.perf_counter()
        output, envelope, error = None, {}, None
        try:
            output, envelope = tools.model_live({"prompt": system_prompt, "input": user}, "openai", settings)
        except Exception as exc:  # recorded as it happened; a failure is a measured outcome
            error = f"{type(exc).__name__}: {exc}"[:300]
            envelope = getattr(exc, "evidence", None) or {}
        latency = round((time.perf_counter() - started) * 1000, 1)
        usage = envelope.get("usage") if isinstance(envelope, dict) else None
        usage = usage if isinstance(usage, dict) else {}
        record = {"key": key, "model": model, "prompt": prompt_name, "transport": service["name"],
                  "temperature": service["temperature"] or "default",
                  "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "system": system_prompt, "output": output, "error": error, **stored_user(user),
                  "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
                  "provider_cost_usd": usage.get("cost"), "latency_ms": latency,
                  "served_by": envelope.get("model") if isinstance(envelope, dict) else None}
        cost = price(model, record["input_tokens"], record["output_tokens"])
        with self.lock:
            self.spent += cost or 0.0
        return record


def caller(models, model):
    """The answer core's call for one model: every orange box goes through the record and replay store."""
    def call(purpose, system, user, prompt_name):
        return models.call(purpose, model, system, user, prompt_name)
    return call
