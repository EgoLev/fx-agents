"""Filtering egress proxy for network-enabled operator commands: standard library only.

One proxy serves one task and binds 127.0.0.1 at a random port. Each run or process
gets a token through ``register(entries)`` and reaches the proxy at
``http://<token>:x@127.0.0.1:<port>``; the token is the user name of a
``Proxy-Authorization: Basic`` header. A missing, unknown or released token gets 407
and no upstream connection.

Admission, in this order, before anything leaves the machine:

1. The request head is read within ``HEADER_LIMIT`` bytes and ``header_timeout``
   seconds; it must be printable ASCII with CRLF line ends and no folded headers.
2. The token is checked.
3. The target is parsed strictly. ``CONNECT host:port`` (``[v6]:port`` for IPv6)
   opens a tunnel whose bytes are spliced both ways without inspection; the proxy
   never terminates TLS. Plain HTTP is accepted only with an absolute ``http://``
   URI; the proxy forwards exactly one request per connection in origin form with
   ``Connection: close``, its own ``Host`` header, ``Content-Length`` bodies only
   (``Transfer-Encoding`` is refused), and without ``Proxy-Authorization``,
   ``Proxy-Connection`` or other hop-by-hop headers. The proxy writes ``Content-Length``
   itself; a ``Connection`` header naming Content-Length, Transfer-Encoding, Host or
   Connection is refused, so the body can never turn into a second request upstream.
   Redirects are relayed to the client, never followed. Anything else is 400.
4. The host is normalized once with ``egress_rules.normalize_host``; that string is
   used for matching, resolution and the log, never the raw text.
5. ``egress_rules.host_allowed`` must accept host and port.
6. The token's caps must leave room: ``byte_cap`` bytes in both directions together
   (including a rewritten plain HTTP request head) and ``connection_cap`` upstream
   connections. The connection cap counts every upstream connection over the token's
   lifetime, not concurrent ones: a closed connection does not give its slot back.
7. A name is resolved exactly once; an IP literal is not resolved. The ``blocked``
   predicate runs on every resulting address, literal ones included, and any
   blocked address refuses the request. The proxy then connects to the checked
   socket address itself and never resolves again.

Every authenticated request leaves one log entry for its token: host, port,
resolved address, bytes sent (to the upstream), bytes received (from it), duration
in seconds, outcome and refusal reason. ``release(token)`` closes the token's open
tunnels, waits briefly for them to finish and returns that log.

Residual risk: inside a CONNECT tunnel the client chooses the TLS SNI and the HTTP Host
header, which the proxy never sees. On a shared CDN address an allowed name can thus front
for another site served from the same address (domain fronting). The bytes still reach
only the checked address of an allowed name; the host list limits addresses, not the
virtual hosts behind them.
"""
import base64
import binascii
import ipaddress
import re
import secrets
import selectors
import socket
import threading
import time

from . import egress_rules

BYTE_CAP = 209715200
CONNECTION_CAP = 64
IDLE_TIMEOUT = 60
HEADER_LIMIT = 16384
HEADER_TIMEOUT = 10
CONNECT_TIMEOUT = 10
MAX_HANDLERS = 128
MAX_ENTRIES = 16
LOG_LIMIT = 1024
CHUNK = 65536
RELEASE_WAIT = 15  # longer than CONNECT_TIMEOUT, so a connection mid-connect is still logged

HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"}
HOP_BY_HOP = {"proxy-authorization", "proxy-connection", "connection", "keep-alive", "host",
              "te", "trailer", "upgrade", "proxy-authenticate"}
PROTECTED = {"content-length", "transfer-encoding", "host", "connection"}
TOKEN_CHARS = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
HOST_TEXT = re.compile(r"[A-Za-z0-9._-]+")
PORT_TEXT = re.compile(r"[1-9][0-9]{0,4}")
REASONS = {400: "Bad Request", 403: "Forbidden", 407: "Proxy Authentication Required",
           408: "Request Timeout", 431: "Request Header Fields Too Large",
           502: "Bad Gateway", 503: "Service Unavailable"}


class Refusal(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


class _Token:
    def __init__(self, entries):
        self.entries = entries
        self.bytes = 0
        self.connections = 0
        self.log = []
        self.unlogged = 0
        self.active = set()
        self.released = False


def _response(status, reason, extra=""):
    body = (reason + "\n").encode("ascii", "replace")
    return (("HTTP/1.1 %d %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"
             "Connection: close\r\n%s\r\n") % (status, REASONS[status], len(body), extra)
            ).encode("ascii") + body


def _parse_authority(text, default_port):
    """(host, port) from host:port or [v6]:port; the port may be omitted only with a default."""
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise Refusal(400, "malformed IPv6 target")
        host, rest = text[1:end], text[end + 1:]
        if ":" not in host:
            raise Refusal(400, "brackets are only for IPv6 addresses")
    else:
        host, sep, port = text.partition(":")
        rest = sep + port
        if not HOST_TEXT.fullmatch(host):
            raise Refusal(400, "malformed target host")
    if rest:
        if not rest.startswith(":") or not PORT_TEXT.fullmatch(rest[1:]) or int(rest[1:]) > 65535:
            raise Refusal(400, "malformed target port")
        port = int(rest[1:])
    elif default_port is None:
        raise Refusal(400, "target needs a port")
    else:
        port = default_port
    try:
        host = egress_rules.normalize_host(host)
    except ValueError as exc:
        raise Refusal(400, "malformed target host: %s" % exc) from None
    return host, port


def _parse_head(head):
    """(method, target, version, headers) from a CRLF request head without the blank line."""
    lines = head.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not all(parts):
        raise Refusal(400, "malformed request line")
    method, target, version = parts
    if version not in ("HTTP/1.0", "HTTP/1.1") or not TOKEN_CHARS.fullmatch(method):
        raise Refusal(400, "malformed request line")
    headers = []
    for line in lines[1:]:
        if not line or line[0] in " \t":
            raise Refusal(400, "folded or empty header line")
        name, sep, value = line.partition(":")
        if not sep or not TOKEN_CHARS.fullmatch(name):
            raise Refusal(400, "malformed header line")
        headers.append((name, value.strip(" \t")))
    return method, target, version, headers


def _token_from(headers):
    values = [v for n, v in headers if n.lower() == "proxy-authorization"]
    if len(values) != 1:
        return None
    scheme, _, credentials = values[0].partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(credentials.strip(), validate=True).decode("ascii")
    except (binascii.Error, ValueError):
        return None
    return decoded.partition(":")[0] or None


class Proxy:
    def __init__(self, resolver=socket.getaddrinfo, blocked=egress_rules.address_blocked,
                 byte_cap=BYTE_CAP, connection_cap=CONNECTION_CAP, idle_timeout=IDLE_TIMEOUT,
                 header_timeout=HEADER_TIMEOUT, max_handlers=MAX_HANDLERS):
        self.resolver = resolver
        self.blocked = blocked
        self.byte_cap = byte_cap
        self.connection_cap = connection_cap
        self.idle_timeout = idle_timeout
        self.header_timeout = header_timeout
        self._slots = threading.BoundedSemaphore(max_handlers)
        self._lock = threading.Condition()
        self._tokens = {}
        self._sockets = set()
        self._threads = set()
        self._listener = None
        self._acceptor = None
        self._stopping = False

    # Lifecycle -----------------------------------------------------------

    def start(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        listener.settimeout(0.2)
        self._listener = listener
        self._acceptor = threading.Thread(target=self._accept_loop, name="egress-accept", daemon=True)
        self._acceptor.start()
        return listener.getsockname()[1]

    def address(self):
        return self._listener.getsockname()

    def url(self, token):
        return "http://%s:x@127.0.0.1:%d" % (token, self.address()[1])

    def stop(self):
        with self._lock:
            self._stopping = True
            for sock in list(self._sockets):
                self._shutdown(sock)
        if self._acceptor is not None:
            self._acceptor.join(timeout=RELEASE_WAIT)
        if self._listener is not None:
            self._listener.close()
        deadline = time.monotonic() + RELEASE_WAIT
        for thread in list(self._threads):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def register(self, entries):
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
            raise ValueError("entries must be a list of 1 to %d host entries" % MAX_ENTRIES)
        canonical = [egress_rules.canonical_entry(entry) for entry in entries]
        token = secrets.token_hex(16)
        with self._lock:
            self._tokens[token] = _Token(canonical)
        return token

    def log(self, token):
        with self._lock:
            state = self._tokens.get(token)
            return [dict(e) for e in state.log] if state else []

    def release(self, token):
        with self._lock:
            state = self._tokens.pop(token, None)
            if state is None:
                return []
            state.released = True
            for sock in list(state.active):
                self._shutdown(sock)
            deadline = time.monotonic() + RELEASE_WAIT
            while state.active and time.monotonic() < deadline:
                self._lock.wait(timeout=max(0.0, deadline - time.monotonic()))
            log = [dict(e) for e in state.log]
            if state.unlogged:
                log.append({"outcome": "log truncated",
                            "reason": "%d further connections not logged" % state.unlogged})
            return log

    @staticmethod
    def _shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _accept_loop(self):
        while not self._stopping:
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if self._stopping:
                conn.close()
                return
            if not self._slots.acquire(blocking=False):
                try:
                    conn.settimeout(0.5)
                    conn.sendall(_response(503, "too many open connections"))
                except OSError:
                    pass
                conn.close()
                continue
            thread = threading.Thread(target=self._handle, args=(conn,), name="egress-conn", daemon=True)
            with self._lock:
                self._threads.add(thread)
            thread.start()

    # One connection --------------------------------------------------------

    def _track(self, state, *socks):
        with self._lock:
            for sock in socks:
                self._sockets.add(sock)
                if state is not None:
                    state.active.add(sock)
            if self._stopping or (state is not None and state.released):
                for sock in socks:
                    self._shutdown(sock)

    def _untrack(self, state, *socks):
        with self._lock:
            for sock in socks:
                self._sockets.discard(sock)
                if state is not None:
                    state.active.discard(sock)
            self._lock.notify_all()

    def _read_head(self, client):
        deadline = time.monotonic() + self.header_timeout
        data = b""
        while True:
            end = data.find(b"\r\n\r\n")
            head = data if end < 0 else data[:end]
            if re.search(rb"(?<!\r)\n|\r(?!\n)|[^\t\r\n\x20-\x7e]", head):
                raise Refusal(400, "request head must be printable ASCII with CRLF line ends")
            if end >= 0:
                if end > HEADER_LIMIT:
                    raise Refusal(431, "request head too large")
                return data[:end].decode("ascii"), data[end + 4:]
            if len(data) > HEADER_LIMIT:
                raise Refusal(431, "request head too large")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Refusal(408, "request head not received in time")
            client.settimeout(remaining)
            try:
                chunk = client.recv(CHUNK)
            except socket.timeout:
                raise Refusal(408, "request head not received in time") from None
            if not chunk:
                return None, b""
            data += chunk

    def _handle(self, client):
        state = None
        entry = None
        upstream = None
        started = time.monotonic()
        self._track(None, client)
        try:
            try:
                head, rest = self._read_head(client)
                if head is None:
                    return
                method, target, version, headers = _parse_head(head)
                token = _token_from(headers)
                with self._lock:
                    state = self._tokens.get(token) if token else None
                    if state is not None:
                        state.active.add(client)
                if state is None:
                    raise Refusal(407, "proxy authentication required")
                entry = {"host": None, "port": None, "address": None, "bytes_sent": 0,
                         "bytes_received": 0, "duration": 0.0, "outcome": "refused", "reason": None}
                if method == "CONNECT":
                    host, port = _parse_authority(target, None)
                    body_left = None
                else:
                    host, port, path = self._parse_absolute(method, target)
                    body_left = self._content_length(headers)
                    self._check_connection_header(headers)
                entry["host"], entry["port"] = host, port
                if not egress_rules.host_allowed(host, port, state.entries):
                    raise Refusal(403, "host %s port %d is not allowed" % (host, port))
                self._check_caps(state)
                addresses = self._resolve(host, port)
                for sockaddr in addresses:
                    entry["address"] = sockaddr[1][0]
                    if self.blocked(sockaddr[1][0]):
                        raise Refusal(403, "blocked address %s" % sockaddr[1][0])
                with self._lock:
                    if state.released or self._stopping:
                        raise Refusal(407, "proxy authentication required")
                    if state.connections >= self.connection_cap:
                        raise Refusal(403, "connection cap of %d reached" % self.connection_cap)
                    state.connections += 1
                upstream = self._connect(addresses, entry)
                self._track(state, upstream)
            except Refusal as refusal:
                if entry is not None:
                    entry["reason"] = refusal.reason
                extra = 'Proxy-Authenticate: Basic realm="framex"\r\n' if refusal.status == 407 else ""
                try:
                    client.settimeout(1)
                    client.sendall(_response(refusal.status, refusal.reason, extra))
                except OSError:
                    pass
                return
            if method == "CONNECT":
                try:
                    client.settimeout(self.idle_timeout)
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                except OSError:
                    entry["outcome"] = "closed"
                    return
                first = rest
            else:
                first = self._rewrite(method, path, version, host, port, headers, body_left) + rest[:body_left]
                body_left -= min(body_left, len(rest))
            entry["outcome"], entry["reason"] = self._splice(
                state, entry, client, upstream, first, body_left)
        except Exception as exc:  # one connection never takes down the proxy
            if entry is not None:
                entry["outcome"], entry["reason"] = "failed", "internal error: %s" % type(exc).__name__
        finally:
            socks = [s for s in (client, upstream) if s is not None]
            for sock in socks:
                try:
                    sock.close()
                except OSError:
                    pass
            if entry is not None:
                entry["duration"] = round(time.monotonic() - started, 3)
            with self._lock:
                if state is not None and entry is not None:
                    if len(state.log) < LOG_LIMIT:
                        state.log.append(entry)
                    else:
                        state.unlogged += 1
                self._threads.discard(threading.current_thread())
            self._untrack(state, *socks)
            self._slots.release()

    @staticmethod
    def _parse_absolute(method, target):
        if method not in HTTP_METHODS:
            raise Refusal(400, "method %s is not supported" % method)
        if target[:7].lower() != "http://":
            raise Refusal(400, "plain HTTP requests need an absolute http:// URI")
        rest = target[7:]
        if "#" in rest or "\\" in rest:
            raise Refusal(400, "malformed URI")
        cut = min([i for i in (rest.find("/"), rest.find("?")) if i >= 0], default=len(rest))
        authority, path = rest[:cut], rest[cut:]
        if "@" in authority:
            raise Refusal(400, "user information is not allowed in the URI")
        if not path.startswith("/"):
            path = "/" + path
        host, port = _parse_authority(authority, 80)
        return host, port, path

    @staticmethod
    def _content_length(headers):
        if any(n.lower() == "transfer-encoding" for n, _ in headers):
            raise Refusal(400, "Transfer-Encoding request bodies are not supported")
        values = [v for n, v in headers if n.lower() == "content-length"]
        if len(values) > 1:
            raise Refusal(400, "duplicate Content-Length")
        if not values:
            return 0
        if not values[0].isascii() or not values[0].isdigit() or len(values[0]) > 15:
            raise Refusal(400, "malformed Content-Length")
        return int(values[0])

    @staticmethod
    def _connection_names(headers):
        named = set()
        for name, value in headers:
            if name.lower() == "connection":
                named.update(t.strip().lower() for t in value.split(","))
        return named

    @classmethod
    def _check_connection_header(cls, headers):
        """A Connection header may not name a header that frames the request or that the proxy
        writes itself: dropping Content-Length while forwarding the body would let the body
        become a second request upstream."""
        protected = cls._connection_names(headers) & PROTECTED
        if protected:
            raise Refusal(400, "Connection header names %s" % ", ".join(sorted(protected)))

    @classmethod
    def _rewrite(cls, method, path, version, host, port, headers, body_length):
        """The forwarded head: proxy-set Host, Content-Length (when the client sent a body
        length, the value the proxy forwards) and Connection: close; client copies of these and
        hop-by-hop headers are dropped."""
        named = cls._connection_names(headers)
        sent_length = any(n.lower() == "content-length" for n, _ in headers)
        shown = "[%s]" % host if ":" in host else host
        if port != 80:
            shown += ":%d" % port
        lines = ["%s %s %s" % (method, path, version), "Host: " + shown]
        for name, value in headers:
            if name.lower() not in HOP_BY_HOP and name.lower() not in named \
                    and name.lower() != "content-length":
                lines.append("%s: %s" % (name, value))
        if sent_length or body_length:
            lines.append("Content-Length: %d" % body_length)
        lines.append("Connection: close")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

    def _check_caps(self, state):
        with self._lock:
            if state.connections >= self.connection_cap:
                raise Refusal(403, "connection cap of %d reached" % self.connection_cap)
            if state.bytes >= self.byte_cap:
                raise Refusal(403, "byte cap of %d reached" % self.byte_cap)

    def _resolve(self, host, port):
        """[(family, sockaddr)]: the literal itself, or one resolver call for a name."""
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if ip.version == 6:
                return [(socket.AF_INET6, (host, port, 0, 0))]
            return [(socket.AF_INET, (host, port))]
        try:
            infos = self.resolver(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise Refusal(502, "resolution failed: %s" % type(exc).__name__) from None
        found = []
        for info in infos:
            family, sockaddr = info[0], info[4]
            if family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(sockaddr, tuple):
                raise Refusal(403, "blocked address %r" % (sockaddr,))
            found.append((family, sockaddr))
        if not found:
            raise Refusal(502, "resolution returned no address")
        return found

    @staticmethod
    def _connect(addresses, entry):
        last = None
        for family, sockaddr in addresses:
            entry["address"] = sockaddr[0]
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(CONNECT_TIMEOUT)
            try:
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                last = exc
                sock.close()
        raise Refusal(502, "connect failed: %s" % type(last).__name__)

    def _reserve(self, state, size):
        with self._lock:
            allowed = max(0, min(size, self.byte_cap - state.bytes))
            state.bytes += allowed
            return allowed

    def _splice(self, state, entry, client, upstream, first, body_left):
        """Relay bytes until done; returns (outcome, reason). body_left is None for a tunnel,
        otherwise the request body bytes still to forward before the client is ignored."""
        tunnel = body_left is None
        for sock in (client, upstream):
            sock.settimeout(self.idle_timeout)
        if first:
            allowed = self._reserve(state, len(first))
            try:
                upstream.sendall(first[:allowed])
            except socket.timeout:
                return "idle timeout", None
            except OSError:
                return "closed", None
            entry["bytes_sent"] += allowed
            if allowed < len(first):
                return "byte cap", "byte cap of %d reached" % self.byte_cap
        selector = selectors.DefaultSelector()
        try:
            if tunnel or body_left > 0:
                selector.register(client, selectors.EVENT_READ, upstream)
            selector.register(upstream, selectors.EVENT_READ, client)
            deadline = time.monotonic() + self.idle_timeout
            while selector.get_map():
                if state.released or self._stopping:
                    return "released", None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "idle timeout", None
                for key, _ in selector.select(remaining):
                    if state.released or self._stopping:
                        return "released", None
                    source, target = key.fileobj, key.data
                    try:
                        data = source.recv(CHUNK)
                    except OSError:
                        data = b""
                    if not data:
                        selector.unregister(source)
                        if source is upstream:
                            if tunnel:
                                self._half_close(client)
                            return "closed", None
                        if tunnel:
                            self._half_close(upstream)
                        continue
                    if source is client and not tunnel:
                        data = data[:body_left]
                        body_left -= len(data)
                        if body_left == 0:
                            selector.unregister(client)
                    allowed = self._reserve(state, len(data))
                    try:
                        target.sendall(data[:allowed])
                    except socket.timeout:
                        return "idle timeout", None
                    except OSError:
                        return "closed", None
                    entry["bytes_sent" if target is upstream else "bytes_received"] += allowed
                    if allowed < len(data):
                        return "byte cap", "byte cap of %d reached" % self.byte_cap
                    deadline = time.monotonic() + self.idle_timeout
            return "closed", None
        finally:
            selector.close()

    @staticmethod
    def _half_close(sock):
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
