"""One bounded HTTP receiver call in a lease-holding, independently timed process."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import urllib.error
import urllib.request

TIMEOUT = 3
MAX_REPLY = 8192


def credential(environment_name):
    value = os.environ.get(environment_name, "")
    return value if value.isascii() and 32 <= len(value) <= 256 and not any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in value) else None


def send(target, envelope, lease_fd):
    # Credentials are read only in the child environment, never in arguments,
    # persisted requests, returned diagnostics or remote response text.
    # -P keeps this directory off sys.path: framex_agents/calendar.py would otherwise
    # shadow the standard library module that email and urllib import on Python < 3.14.
    payload = json.dumps({"target": target, "envelope": envelope}, ensure_ascii=False, allow_nan=False).encode()
    process = subprocess.Popen([sys.executable, "-P", str(Path(__file__).resolve())], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(lease_fd,))
    try:
        output, _error = process.communicate(payload, timeout=TIMEOUT + 1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=2)
        return {"accepted": False, "error": "timeout"}
    if process.returncode != 0:
        return {"accepted": False, "error": "transport_uncertain"}
    try:
        result = json.loads(output)
        if not isinstance(result, dict) or type(result.get("accepted")) is not bool:
            raise ValueError("invalid worker result")
        return result
    except (ValueError, TypeError):
        return {"accepted": False, "error": "transport_uncertain"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("redirect rejected")


def worker():
    # Also bounds DNS/slow streaming if the supervisor is killed. This runtime
    # already requires POSIX flock/pass_fds; no Windows qualification is claimed.
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT)
    raw = sys.stdin.buffer.read(131073)
    if len(raw) > 131072:
        return {"accepted": False, "error": "invalid_request"}
    request = json.loads(raw)
    token = credential(request["target"]["token_env"])
    if token is None:
        return {"accepted": False, "error": "credential_unavailable"}
    envelope = request["envelope"]
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Idempotency-Key": envelope["id"]}
    call = urllib.request.Request(request["target"]["url"],
        data=json.dumps(envelope, ensure_ascii=False, sort_keys=True, allow_nan=False).encode(), headers=headers)
    try:
        # No environment proxy and no redirect may forward this scoped token.
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(call, timeout=TIMEOUT) as reply:
            body = reply.read(MAX_REPLY + 1)
            code = reply.status
        if len(body) > MAX_REPLY:
            return {"accepted": False, "error": "response_too_large"}
        evidence = {"response_sha256": hashlib.sha256(body).hexdigest(), "http_status": code}
        receipt = json.loads(body)
        if (200 <= code < 300 and isinstance(receipt, dict) and set(receipt) == {"id", "accepted"}
                and receipt["id"] == envelope["id"] and receipt["accepted"] is True):
            return {"accepted": True, "receipt": receipt, **evidence}
        return {"accepted": False, "error": "invalid_acknowledgement", **evidence}
    except urllib.error.HTTPError as exc:
        return {"accepted": False, "error": "http_error", "http_status": exc.code}
    except Exception:
        return {"accepted": False, "error": "transport_uncertain"}


if __name__ == "__main__":
    try:
        print(json.dumps(worker(), allow_nan=False), flush=True)
    except Exception:
        print('{"accepted":false,"error":"transport_uncertain"}', flush=True)
