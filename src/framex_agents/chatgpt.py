"""The ChatGPT subscription as a model transport (Codex backend, no per-token billing).

Requests go to chatgpt.com/backend-api/codex/responses, the Responses API that the Codex CLI
uses with a ChatGPT sign-in; usage counts against the plan's limits, not against an API key.
The credential is the Codex CLI's sign-in in ~/.codex/auth.json (or $CODEX_HOME). It is read
only, never refreshed or written here: Codex refresh tokens are single use, so a second
refresher could sign the user out. When the access token is about to expire, the caller is
told to use the Codex CLI once, which refreshes it. The token is never printed or recorded;
a response that echoes it is withheld.

The backend accepts only streamed requests without storage; this module sends stream true and
store false and returns the final response object of the event stream (response.completed),
in the same shape as a non-streamed Responses API answer.
"""
import base64
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request

ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
ADAPTER = "praxis-chatgpt-responses-1"  # the Responses dialogue (praxis-dialogue-6) over this transport
PREFIX = "chatgpt/"  # model names offered in the service, e.g. chatgpt/gpt-6-luna
ORIGINATOR = "framex-agents"  # third-party harnesses identify themselves to the backend
MARGIN_SECONDS = 300
MAX_BYTES = 8 * 1048576


class ChatGPTError(Exception):
    """A refusal or failure with a message that is safe to show (never contains the token)."""

    def __init__(self, message, status=None, kind="http"):
        super().__init__(message)
        self.status, self.kind = status, kind  # kind: sign_in, http or stream


def auth_file():
    home = os.environ.get("CODEX_HOME", "").strip() or str(Path.home() / ".codex")
    return Path(home).expanduser() / "auth.json"


def claims(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def credential(now=None):
    """(access_token, headers) from the Codex CLI sign-in; raises ChatGPTError if unusable."""
    path = auth_file()
    try:
        tokens = json.loads(path.read_text(encoding="utf-8-sig")).get("tokens") or {}
        token = tokens["access_token"]
        info = claims(token)
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise ChatGPTError(f"no ChatGPT sign-in in {path}: run `codex login` (Sign in with ChatGPT)",
                           kind="sign_in") from None
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ChatGPTError(f"the ChatGPT sign-in in {path} is unreadable: run `codex login`", kind="sign_in")
    if info.get("exp", 0) - (now or time.time()) < MARGIN_SECONDS:
        raise ChatGPTError("the ChatGPT sign-in has expired: run any `codex` command once (it refreshes "
                           "the sign-in), then retry; FrameX-Agents never refreshes it itself", kind="sign_in")
    auth = info.get("https://api.openai.com/auth") or {}
    headers = {"Authorization": "Bearer " + token, "originator": ORIGINATOR, "User-Agent": "FrameX-Agents/1.0",
               "Content-Type": "application/json", "Accept": "text/event-stream"}
    if isinstance(auth.get("chatgpt_account_id"), str) and auth["chatgpt_account_id"]:
        headers["ChatGPT-Account-ID"] = auth["chatgpt_account_id"]
    residency = auth.get("chatgpt_data_residency") or auth.get("chatgpt_compute_residency")
    if isinstance(residency, str) and residency.strip():
        headers["x-openai-internal-codex-residency"] = residency.strip()
    return token, headers


def plan():
    """The ChatGPT plan of the sign-in (for reports), or None."""
    try:
        token, _ = credential()
        return (claims(token).get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type")
    except ChatGPTError:
        return None


def final_response(stream_text):
    """The response object of the last response.completed / .incomplete / .failed event."""
    final, error = None, None
    for line in stream_text.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:])
        except ValueError:
            continue
        kind = event.get("type")
        if kind in ("response.completed", "response.incomplete", "response.failed"):
            final = event.get("response")
        elif kind == "error":
            error = event.get("error") or {"message": event.get("message")}
    if final is None and error is not None:
        raise ChatGPTError("ChatGPT refused the request: " + str(error.get("message") or error)[:300], kind="stream")
    if not isinstance(final, dict):
        raise ChatGPTError("ChatGPT stream ended without a final response", kind="stream")
    return final


def respond(payload, timeout=600, endpoint=ENDPOINT):
    """Send one Responses payload over the subscription; return the final response object."""
    token, headers = credential()
    body = payload | {"stream": True, "store": False, "model": str(payload.get("model", "")).removeprefix(PREFIX)}
    request = urllib.request.Request(endpoint, data=json.dumps(body, ensure_ascii=False).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode(errors="replace").replace(token, "<withheld>")
        hint = " (sign-in rejected: run `codex login`)" if exc.code in (401, 403) else (
            " (plan usage limit reached)" if exc.code == 429 else "")
        raise ChatGPTError(f"ChatGPT answered HTTP {exc.code}{hint}: {detail[:300]}", exc.code) from None
    if len(raw) > MAX_BYTES:
        raise ChatGPTError("ChatGPT response exceeds the size bound", kind="stream")
    text = raw.decode("utf-8", errors="replace")
    if token in text:
        raise ChatGPTError("ChatGPT response withheld because it contains the credential", kind="stream")
    return final_response(text)


def output_text(response):
    """The concatenated output_text of the response's message items."""
    return "".join(part.get("text") or "" for item in response.get("output") or [] if item.get("type") == "message"
                   for part in item.get("content") or [] if part.get("type") == "output_text")


def provider(model, timeout_seconds=90, max_output_tokens=4096, effort="medium"):
    """The pinned provider configuration (ModelConfig fields) for a chatgpt/ model of the service."""
    return {"provider": "openai", "model": model, "endpoint": ENDPOINT, "key_env": "CODEX_HOME",
            "effort": effort, "adapter_version": ADAPTER, "timeout_seconds": timeout_seconds,
            "max_output_tokens": max_output_tokens}


def call_cost(evidence):
    """A model call's cost in USD as reported: 0 for calls over the subscription (no per-token
    bill), else the provider's reported usage.cost, or None when unknown."""
    if ((evidence or {}).get("provider") or {}).get("adapter_version") == ADAPTER:
        return 0.0
    return (((evidence or {}).get("response") or {}).get("usage") or {}).get("cost")
