"""One credential-free GET to an exact selected URL, in a timed leaf process."""
import base64
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import sys
from urllib.parse import urlsplit

TIMEOUT = 6
BODY_LIMIT = 524288  # 512 KiB: current web pages; base64 stays below the engine reply bound (1 MiB)
OUTPUT_LIMIT = BODY_LIMIT * 4 // 3 + 16384  # the reader's JSON: base64 body plus bounded metadata


def target(url):
    if (not isinstance(url, str) or not url.isascii() or not 1 <= len(url) <= 2048
            or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url):
        raise ValueError("source URL must be bounded ASCII without whitespace or backslashes")
    parts = urlsplit(url)
    if (parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.fragment or "#" in url):
        raise ValueError("source URL needs HTTP(S), a host, no credentials and no fragment")
    host = parts.hostname
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("invalid source port")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host) or any(not label or len(label) > 63 for label in host.split(".")):
            raise ValueError("invalid ASCII source hostname")
    local = host in {"127.0.0.1", "::1"}
    if (parts.scheme == "http" and not local) or (address is not None and not local and not public(address)):
        raise ValueError("sources require public HTTPS or an explicitly selected literal loopback URL")
    return parts, port, local


def public(address):
    return (address.is_global and not address.is_multicast and not address.is_reserved
            and not address.is_unspecified and not address.is_loopback and not address.is_link_local
            and not getattr(address, "ipv4_mapped", None) and not getattr(address, "sixtofour", None)
            and not getattr(address, "teredo", None))


def resolved(parts, port, local):
    addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    if not addresses or len(addresses) > 32:
        raise ValueError("unsupported address result")
    for family, _kind, _protocol, _name, sockaddr in addresses:
        address = ipaddress.ip_address(sockaddr[0])
        if family not in {socket.AF_INET, socket.AF_INET6} or not (str(address) == parts.hostname if local else public(address)):
            raise ValueError("source resolved outside the permitted address scope")
    return addresses[0]  # One attempt, pinned socket address; no implicit retries.


def fetch(url, *, headers=None):
    parts, port, local = target(url)
    family, kind, protocol, _name, sockaddr = resolved(parts, port, local)
    connection = http.client.HTTPConnection(parts.hostname, port, timeout=TIMEOUT)
    raw_socket = socket.socket(family, kind, protocol)
    try:
        raw_socket.settimeout(TIMEOUT)
        raw_socket.connect(sockaddr)  # Never re-resolve the hostname at connection time.
        if parts.scheme == "https":
            context = ssl.create_default_context()
            context.set_alpn_protocols(["http/1.1"])
            connection.sock = context.wrap_socket(raw_socket, server_hostname=parts.hostname)
        else:
            connection.sock = raw_socket
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        connection.request("GET", path, headers={"Host": parts.netloc, "Accept": "text/html, text/plain, text/markdown",
            "Accept-Encoding": "identity", "User-Agent": "Praxis/0.12", "Connection": "close"} | (headers or {}))
        response = connection.getresponse()
        complete = True
        try:
            body = response.read(BODY_LIMIT + 1)
            complete = response.length in {None, 0}
        except http.client.IncompleteRead as exc:
            body, complete = exc.partial[:BODY_LIMIT + 1], False
        content_type = response.getheader("Content-Type", "")
        encoding = response.getheader("Content-Encoding", "identity")
        return {"body": base64.b64encode(body[:BODY_LIMIT]).decode(), "complete": complete and len(body) <= BODY_LIMIT,
                "truncated": len(body) > BODY_LIMIT, "status": response.status,
                "content_type": content_type[:256], "encoding": encoding[:64],
                "headers_complete": len(content_type) <= 256 and len(encoding) <= 64,
                "address": sockaddr[0], "error": ""}
    finally:
        connection.close()
        raw_socket.close()


def read(url):
    return read_child(Path(__file__).resolve(), {"url": url})


def read_child(script, request):
    inherited = tuple(int(os.environ[name]) for name in ("PRAXIS_LEASE_FD", "PRAXIS_LIFELINE_FD") if name in os.environ)
    process = subprocess.Popen([sys.executable, "-P", str(script)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=inherited)
    try:
        output, _error = process.communicate(json.dumps(request).encode(), timeout=TIMEOUT + 1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=2)
        return failure("timeout")
    if process.returncode != 0 or len(output) > OUTPUT_LIMIT:
        return failure("transport_interrupted")
    result = json.loads(output)
    required = {"body", "complete", "truncated", "status", "content_type", "encoding", "address", "error", "headers_complete"}
    if (not isinstance(result, dict) or set(result) != required or type(result["complete"]) is not bool
            or type(result["truncated"]) is not bool or type(result["headers_complete"]) is not bool or type(result["status"]) is not int
            or not 0 <= result["status"] <= 999 or any(not isinstance(result[k], str) for k in required - {"complete", "truncated", "status", "headers_complete"})
            or len(base64.b64decode(result["body"], validate=True)) > BODY_LIMIT):
        raise ValueError("invalid research transport result")
    return result


def failure(reason):
    return {"body": "", "complete": False, "truncated": False, "status": 0,
            "content_type": "", "encoding": "", "headers_complete": False, "address": "", "error": reason}


if __name__ == "__main__":
    # Bounds DNS, TLS and slow streaming even if the host process dies.
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT)
    try:
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            raise ValueError("oversized source request")
        result = fetch(json.loads(raw)["url"])
    except ValueError:
        result = failure("address_or_request_refused")
    except Exception:
        result = failure("transport_unavailable")
    print(json.dumps(result), flush=True)
