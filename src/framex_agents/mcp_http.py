"""Bounded Streamable HTTP leaf and client, with one explicitly scoped credential.

No redirects, environment proxy, reconnect, event replay or server-initiated work.
The leaf owns the opaque session ID; neither it nor Authorization enter receipts.
"""
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import sys

from . import mcp
from .research_http import resolved, target

VERSION = "praxis-mcp-2"
BODY_LIMIT = 32768
REQUEST_TIMEOUT = 10
SESSION_LIMIT = 256


def endpoint(value):
    parts, port, local = target(value)
    if parts.query or "?" in value:
        raise ValueError("MCP endpoints cannot contain query parameters or credentials")
    return parts, port, local


def frames(body):
    """Complete SSE events only; preserve the original bytes separately."""
    messages = []
    # SSE permits CRLF, CR and LF per line, including mixed adjacent endings.
    # Normalize before splitting so one CRLF is never two empty-line markers.
    normalized = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    for block in normalized.split(b"\n\n")[0:-1]:
        text = block.decode("utf-8").lstrip("\ufeff")
        data, event = [], "message"
        for line in text.split("\n"):
            if not line or line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                data.append(value)
            elif field == "event":
                event = value
        if data:
            if event != "message":
                raise ValueError("unsupported MCP SSE event")
            messages.append(mcp.loads("\n".join(data)))
        if len(messages) > 64:
            raise ValueError("MCP SSE message bound exceeded")
    return messages


def terminal(messages, identifier):
    return any(isinstance(m, dict) and ("id" in m or m.get("method") == "notifications/tools/list_changed")
               for m in messages) if identifier is not None else False


def credential_echo(body, metadata, secret):
    # Check literal, URL/base64 and JSON escapes (including duplicate properties)
    # before returning bytes to the journal. Never persist a reflected credential.
    from urllib.parse import unquote
    text = body.decode("utf-8", errors="replace")
    candidates = [text, unquote(text), json.dumps(metadata)]
    for value in [text, *[line[5:].strip() for line in text.splitlines() if line.startswith("data:")]]:
        try:
            candidates.append(json.dumps(json.loads(value, object_pairs_hook=list), ensure_ascii=False))
        except (ValueError, RecursionError):
            pass
    variants = [secret, base64.b64encode(secret.encode()).decode()]
    # A clipped response must not expose a long prefix/suffix either.
    variants += [secret[i:i + 16] for i in range(max(0, len(secret) - 15))]
    return any(part in value for part in variants for value in candidates)


def post(url, key, session, initialized, message):
    capture = {"status": 0, "content_type": "", "encoding": "", "address": "", "body_base64": "",
               "complete": False, "truncated": False, "error": "", "session_sha256": ""}
    body, connection, raw = bytearray(), None, None
    next_session = session
    try:
        parts, port, local = endpoint(url)
        family, kind, protocol, _, sockaddr = resolved(parts, port, local)
        capture["address"] = sockaddr[0]
        raw = socket.socket(family, kind, protocol)
        raw.settimeout(REQUEST_TIMEOUT)
        raw.connect(sockaddr)
        connection = http.client.HTTPConnection(parts.hostname, port, timeout=REQUEST_TIMEOUT)
        if parts.scheme == "https":
            context = ssl.create_default_context()
            context.set_alpn_protocols(["http/1.1"])
            connection.sock = context.wrap_socket(raw, server_hostname=parts.hostname)
        else:
            connection.sock = raw
        headers = {"Host": parts.netloc, "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Accept-Encoding": "identity", "Authorization": "Bearer " + key, "Connection": "close"}
        if initialized:
            headers["MCP-Protocol-Version"] = mcp.PROTOCOL
        if session:
            headers["MCP-Session-Id"] = session
        connection.request("POST", parts.path or "/", mcp.encode(message).encode(), headers)
        response = connection.getresponse()
        capture.update(status=response.status, content_type=response.getheader("Content-Type", ""),
                       encoding=response.getheader("Content-Encoding", "identity"))
        if len(capture["content_type"]) > 256 or len(capture["encoding"]) > 64:
            capture.update(content_type="", encoding="")
            raise ValueError("header bound exceeded")
        received_session = response.getheader("MCP-Session-Id")
        if received_session is not None:
            if (not received_session.isascii() or not 1 <= len(received_session) <= SESSION_LIMIT
                    or any(ord(c) < 33 or ord(c) > 126 for c in received_session)
                    or (initialized and received_session != session)):
                raise ValueError("invalid or changed MCP session")
            next_session = received_session
        capture["session_sha256"] = hashlib.sha256(next_session.encode()).hexdigest() if next_session else ""
        media = capture["content_type"].split(";", 1)[0].strip().lower()
        while True:
            chunk = response.read1(min(4096, BODY_LIMIT + 1 - len(body)))
            if not chunk:
                capture["complete"] = response.length in {0, None}
                break
            body.extend(chunk)
            if len(body) > BODY_LIMIT:
                capture["truncated"] = True
                break
            if media == "text/event-stream" and terminal(frames(body), message.get("id")):
                capture["complete"] = True
                break  # A matching POST response need not wait for an SSE EOF.
    except Exception as exc:
        # Exception text may contain remote headers; persist only fixed classes.
        capture["error"] = type(exc).__name__
    finally:
        if connection:
            connection.close()
        if raw:
            raw.close()
    if credential_echo(bytes(body), capture, key):
        capture.update(body_base64="", complete=False, error="credential_echo_withheld")
    else:
        capture["body_base64"] = base64.b64encode(body[:BODY_LIMIT]).decode()
    return capture, next_session


def worker():
    session, initialized, selected = "", False, None
    def timed_out(_signal, _frame):
        raise TimeoutError("MCP HTTP deadline")
    signal.signal(signal.SIGALRM, timed_out)
    for _ in range(8):
        line = sys.stdin.buffer.readline(mcp.WIRE_BYTES + 1)
        if not line:
            return
        if len(line) > mcp.WIRE_BYTES:
            return
        envelope = mcp.loads(line.decode())
        request = envelope["params"]
        identity = (request["endpoint"], request["key_env"])
        if selected is not None and identity != selected:
            return
        selected = identity
        key = os.environ.get(request["key_env"], "")
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]{8,512}={0,2}", key):
            result = {"error": "credential_unavailable"}
        else:
            signal.setitimer(signal.ITIMER_REAL, REQUEST_TIMEOUT)
            try:
                result, session = post(request["endpoint"], key, session, initialized, request["message"])
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            initialized = True
        print(mcp.encode({"jsonrpc": "2.0", "id": envelope["id"], "result": result}), flush=True)


class Peer:
    def __init__(self, server, alive):
        self.server, self.sequence, self.called = server, 0, False
        self.captures, self.trace = [], []
        self.cleanup_error = None
        key_env = server["key_env"]
        self.child = mcp.Peer([str(Path(sys.executable).resolve()), "-m", "framex_agents.mcp_http"], alive,
                              credential=(key_env, os.environ.get(key_env, "")), timeout=30)

    def send(self, message):
        self.trace.append({"direction": "client", "message": message})
        capture, error = self.child.request("_http", {"endpoint": self.server["endpoint"],
            "key_env": self.server["key_env"], "message": message})
        if error or not isinstance(capture, dict):
            raise ValueError("invalid HTTP leaf reply")
        self.captures.append(capture)
        if capture.get("error") or not capture.get("complete") or capture.get("truncated"):
            raise ValueError("MCP HTTP transport unavailable or incomplete: " + str(capture.get("error", "")))
        body = base64.b64decode(capture["body_base64"], validate=True)
        if capture["encoding"].strip().lower() != "identity":
            raise ValueError("encoded MCP HTTP responses are unsupported")
        if "id" not in message:
            if capture["status"] != 202 or body:
                raise ValueError("MCP notification acknowledgement must be empty HTTP 202")
            return []
        if capture["status"] in {401, 403, 429}:
            return [{"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32001,
                "message": "MCP service refused this request; no automatic retry"}}]
        if capture["status"] != 200:
            raise ValueError("MCP HTTP status " + str(capture["status"]) + "; no redirect or retry")
        media = capture["content_type"].split(";", 1)[0].strip().lower()
        if media == "application/json":
            return [mcp.loads(body.decode("utf-8"))]
        if media == "text/event-stream":
            return frames(body)
        raise ValueError("unsupported MCP HTTP response type")

    def request(self, method, params):
        self.sequence += 1
        if method == "tools/call":
            self.called = True
        messages = self.send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params})
        answer = None
        for data in messages:
            if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
                raise ValueError("invalid MCP HTTP JSON-RPC message")
            if "method" in data:
                if "id" in data or data["method"] == "notifications/tools/list_changed":
                    raise ValueError("MCP server requests or changed inventories are unsupported")
                continue
            if (answer is not None or type(data.get("id")) is not int or data["id"] != self.sequence
                    or ("result" in data) == ("error" in data)):
                raise ValueError("MCP HTTP response ID or shape mismatch")
            answer = data
        if answer is None:
            raise ValueError("MCP HTTP response missing; no automatic retry")
        return answer.get("result"), answer.get("error")

    def close(self):
        self.child.close()
        self.cleanup_error = self.child.cleanup_error

    def evidence(self):
        return self.child.evidence() | {"version": VERSION, "transport": "streamable-http",
            "requests": self.trace, "http": self.captures, "tool_dispatch_started": self.called}


if __name__ == "__main__":
    worker()
