"""Filtering egress proxy: admission, caps, logging and pass-through, against local servers only."""
import base64
from pathlib import Path
import socket
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import egress, egress_rules


def local_public(address):
    """Test-only predicate: 127.0.0.1 counts as public, everything else uses the real rule."""
    return address != "127.0.0.1" and egress_rules.address_blocked(address)


class Server:
    """A local TCP server: echo mode returns what it gets, http mode answers one request
    with the received request head as body, blob mode sends n bytes and closes."""

    def __init__(self, mode="echo", blob=0):
        self.mode, self.blob = mode, blob
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        self.accepted = 0
        self.received = []
        self.conns = []
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.accepted += 1
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            if self.mode == "echo":
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    self.received.append(data)
                    conn.sendall(data)
            elif self.mode == "http":
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                head, _, rest = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n")[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        length = int(value.strip())
                while len(rest) < length:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    rest += chunk
                self.received.append(head + b"\r\n\r\n" + rest)
                body = head + b"\r\n\r\n" + rest
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                             % len(body) + body)
            elif self.mode == "redirect":
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                self.received.append(data)
                conn.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://elsewhere.test/\r\n"
                             b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            elif self.mode == "sink":
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    self.received.append(data)
            elif self.mode == "blob":
                conn.sendall(b"x" * self.blob)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()
        for conn in self.conns:
            try:
                conn.close()
            except OSError:
                pass


def auth(token):
    return "Proxy-Authorization: Basic %s\r\n" % base64.b64encode(
        ("%s:x" % token).encode()).decode()


def read_head(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return head.decode("latin-1"), rest


def read_all(sock):
    data = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return data
        data += chunk


def drain(sock):
    """Read to the end; a reset counts as the end (the proxy closed with unread upload data)."""
    try:
        return read_all(sock)
    except ConnectionResetError:
        return b""


class ProxyCase(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.answers = {}
        self.servers = []
        self.proxies = []

    def tearDown(self):
        for proxy in self.proxies:
            proxy.stop()
        for server in self.servers:
            server.close()

    def resolver(self, host, port, *args, **kwargs):
        self.calls.append(host)
        answer = self.answers[host]
        address = answer.pop(0) if isinstance(answer, list) else answer
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    def proxy(self, **kwargs):
        kwargs.setdefault("resolver", self.resolver)
        kwargs.setdefault("blocked", local_public)
        proxy = egress.Proxy(**kwargs)
        self.proxies.append(proxy)
        self.port = proxy.start()
        return proxy

    def server(self, mode="echo", blob=0):
        server = Server(mode, blob)
        self.servers.append(server)
        return server

    def client(self, request):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall(request.encode("latin-1") if isinstance(request, str) else request)
        return sock

    def connect(self, token, target):
        sock = self.client("CONNECT %s HTTP/1.1\r\nHost: %s\r\n%s\r\n" % (target, target, auth(token)))
        head, rest = read_head(sock)
        return sock, head, rest

    def wait_log(self, proxy, token, count=1):
        deadline = time.time() + 5
        while time.time() < deadline:
            log = proxy.log(token)
            if len(log) >= count:
                return log
            time.sleep(0.02)
        return proxy.log(token)


class TestDefaults(ProxyCase):
    def test_defaults_are_the_real_ones(self):
        proxy = egress.Proxy()
        self.assertIs(proxy.blocked, egress_rules.address_blocked)
        self.assertIs(proxy.resolver, socket.getaddrinfo)
        self.assertEqual(egress.BYTE_CAP, 209715200)
        self.assertEqual(egress.CONNECTION_CAP, 64)
        self.assertEqual(proxy.byte_cap, egress.BYTE_CAP)
        self.assertEqual(proxy.connection_cap, egress.CONNECTION_CAP)
        self.assertEqual(proxy.idle_timeout, 60)

    def test_binds_loopback_only(self):
        proxy = self.proxy()
        self.assertEqual(proxy.address(), ("127.0.0.1", self.port))
        token = proxy.register(["example.org"])
        self.assertEqual(proxy.url(token), "http://%s:x@127.0.0.1:%d" % (token, self.port))


class TestAdmission(ProxyCase):
    def test_connect_allowed_host_passes(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertTrue(head.startswith("HTTP/1.1 200 Connection Established"), head)
        sock.sendall(b"ping")
        self.assertEqual(sock.recv(4), b"ping")
        sock.close()
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["host"], "allowed.test")
        self.assertEqual(entry["port"], server.port)
        self.assertEqual(entry["address"], "127.0.0.1")
        self.assertEqual(entry["bytes_sent"], 4)
        self.assertEqual(entry["bytes_received"], 4)
        self.assertEqual(entry["outcome"], "closed")
        self.assertIsNone(entry["reason"])
        self.assertGreaterEqual(entry["duration"], 0)

    def test_host_is_normalized_before_resolution(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "Allowed.TEST.:%d" % server.port)
        self.assertIn(" 200 ", head)
        sock.close()
        self.assertEqual(self.calls, ["allowed.test"])
        self.assertEqual(self.wait_log(proxy, token)[0]["host"], "allowed.test")

    def test_unlisted_host_refused_and_logged(self):
        server = self.server()
        self.answers["other.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "other.test:%d" % server.port)
        self.assertTrue(head.startswith("HTTP/1.1 403"), head)
        sock.close()
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["outcome"], "refused")
        self.assertEqual(entry["host"], "other.test")
        self.assertIn("not allowed", entry["reason"])
        self.assertEqual(self.calls, [])
        self.assertEqual(server.accepted, 0)

    def test_default_port_only_unless_named(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test"])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 403 ", head)
        sock.close()

    def test_private_resolution_refused(self):
        server = self.server()
        self.answers["allowed.test"] = "10.0.0.5"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 403 ", head)
        sock.close()
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["outcome"], "refused")
        self.assertEqual(entry["address"], "10.0.0.5")
        self.assertIn("blocked address", entry["reason"])

    def test_any_blocked_address_refuses(self):
        server = self.server()
        proxy = self.proxy(resolver=lambda host, port, *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", port))])
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 403 ", head)
        sock.close()
        self.assertEqual(server.accepted, 0)

    def test_loopback_refused_with_real_predicate(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy(blocked=egress_rules.address_blocked)
        token = proxy.register(["allowed.test:%d" % server.port, "127.0.0.1:%d" % server.port])
        for target in ("allowed.test:%d" % server.port, "127.0.0.1:%d" % server.port):
            sock, head, _ = self.connect(token, target)
            self.assertIn(" 403 ", head, target)
            sock.close()
        log = self.wait_log(proxy, token, 2)
        self.assertTrue(all("blocked address" in e["reason"] for e in log), log)
        self.assertEqual(server.accepted, 0)

    def test_connects_to_checked_address(self):
        server = self.server()
        self.answers["allowed.test"] = ["127.0.0.1", "10.0.0.5"]
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        sock.sendall(b"abc")
        self.assertEqual(sock.recv(3), b"abc")
        sock.close()
        self.assertEqual(self.calls, ["allowed.test"])
        self.assertEqual(server.accepted, 1)

    def test_real_resolver_and_predicate(self):
        server = self.server()
        proxy = egress.Proxy()
        self.proxies.append(proxy)
        self.port = proxy.start()
        token = proxy.register(["localhost:%d" % server.port])
        sock, head, _ = self.connect(token, "localhost:%d" % server.port)
        self.assertIn(" 403 ", head)
        sock.close()
        entry = self.wait_log(proxy, token)[0]
        self.assertIn("blocked address", entry["reason"])
        self.assertIn(entry["address"], ("127.0.0.1", "::1"))
        self.assertEqual(server.accepted, 0)

    def test_resolution_and_connect_failures(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        self.answers["allowed.test"] = "127.0.0.1"

        def resolver(host, port, *args, **kwargs):
            if host == "missing.test":
                raise socket.gaierror(socket.EAI_NONAME, "not known")
            return self.resolver(host, port)
        proxy = self.proxy(resolver=resolver)
        token = proxy.register(["allowed.test:%d" % port, "missing.test:%d" % port])
        for target, reason in (("allowed.test:%d" % port, "connect failed"),
                               ("missing.test:%d" % port, "resolution failed")):
            sock, head, _ = self.connect(token, target)
            self.assertIn(" 502 ", head, target)
            sock.close()
        log = self.wait_log(proxy, token, 2)
        self.assertEqual(sorted(e["reason"].split(":")[0] for e in log),
                         ["connect failed", "resolution failed"])
        self.assertTrue(all(e["outcome"] == "refused" for e in log))

    def test_strict_connect_target(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        bad = ["allowed.test", "user@allowed.test:%d" % server.port, "allowed.test:%d/x" % server.port,
               "allowed.test:", "allowed.test:99999", "allowed.test:+80", "::1:80",
               "http://allowed.test:%d" % server.port]
        for target in bad:
            sock, head, _ = self.connect(token, target)
            self.assertIn(" 400 ", head, target)
            sock.close()
        self.assertEqual(server.accepted, 0)
        self.assertEqual(self.calls, [])

    def test_bracketed_ipv6_literal_target(self):
        proxy = self.proxy(blocked=egress_rules.address_blocked)
        token = proxy.register(["[::1]:8443"])
        sock, head, _ = self.connect(token, "[::1]:8443")
        self.assertIn(" 403 ", head)
        sock.close()
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["host"], "::1")
        self.assertIn("blocked address", entry["reason"])

    def test_plain_http_absolute_uri(self):
        server = self.server("http")
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock = self.client("POST http://allowed.test:%d/a/b?q=1 HTTP/1.1\r\nHost: wrong.test\r\n"
                           "%sProxy-Connection: keep-alive\r\nContent-Length: 5\r\n\r\nhello"
                           "GET /second HTTP/1.1\r\n\r\n" % (server.port, auth(token)))
        reply = read_all(sock)
        sock.close()
        self.assertTrue(reply.startswith(b"HTTP/1.1 200 OK"), reply)
        upstream = server.received[0]
        self.assertTrue(upstream.startswith(b"POST /a/b?q=1 HTTP/1.1\r\n"), upstream)
        self.assertNotIn(b"proxy-authorization", upstream.lower())
        self.assertNotIn(b"proxy-connection", upstream.lower())
        self.assertIn(b"\r\nConnection: close\r\n", upstream)
        self.assertIn(b"\r\nHost: allowed.test:%d\r\n" % server.port, upstream)
        self.assertNotIn(b"wrong.test", upstream)
        self.assertTrue(upstream.endswith(b"\r\n\r\nhello"), upstream)
        self.assertNotIn(b"/second", b"".join(server.received))
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["outcome"], "closed")
        self.assertEqual(entry["bytes_received"], len(reply))

    def test_connection_header_cannot_smuggle_a_second_request(self):
        server = self.server("http")
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        body = "GET /second HTTP/1.1\r\nHost: other.test\r\n\r\n"
        for named in ("content-length", "Content-Length", "transfer-encoding", "host", "connection",
                      "keep-alive, Content-Length"):
            sock = self.client("POST http://allowed.test:%d/first HTTP/1.1\r\n%sConnection: %s\r\n"
                               "Content-Length: %d\r\n\r\n%s" % (server.port, auth(token), named, len(body), body))
            head, _ = read_head(sock)
            self.assertIn(" 400 ", head.split("\r\n")[0], named)
            sock.close()
        self.assertEqual(server.accepted, 0)

    def test_proxy_writes_content_length(self):
        server = self.server("http")
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock = self.client("POST http://allowed.test:%d/first HTTP/1.1\r\n%scontent-LENGTH:  5 \r\n"
                           "Connection: keep-alive, X-Drop\r\nX-Drop: 1\r\n\r\nhelloGET /x HTTP/1.1\r\n\r\n"
                           % (server.port, auth(token)))
        reply = read_all(sock)
        sock.close()
        self.assertTrue(reply.startswith(b"HTTP/1.1 200 OK"), reply)
        upstream = server.received[0]
        self.assertEqual(upstream.lower().count(b"content-length"), 1, upstream)
        self.assertIn(b"\r\nContent-Length: 5\r\n", upstream)
        self.assertNotIn(b"x-drop", upstream.lower())
        self.assertTrue(upstream.endswith(b"\r\n\r\nhello"), upstream)
        self.assertEqual(len(server.received), 1)

    def test_redirect_relayed_not_followed(self):
        server = self.server("redirect")
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock = self.client("GET http://allowed.test:%d/ HTTP/1.1\r\n%s\r\n" % (server.port, auth(token)))
        reply = read_all(sock)
        sock.close()
        self.assertTrue(reply.startswith(b"HTTP/1.1 302 Found"), reply)
        self.assertIn(b"Location: http://elsewhere.test/", reply)
        self.assertEqual(self.calls, ["allowed.test"])
        self.assertEqual(server.accepted, 1)

    def test_plain_http_rejections(self):
        server = self.server("http")
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        a = auth(token)
        p = server.port
        bad = ["GET /path HTTP/1.1\r\nHost: allowed.test\r\n%s\r\n" % a,
               "GET https://allowed.test:%d/ HTTP/1.1\r\n%s\r\n" % (p, a),
               "GET http://u@allowed.test:%d/ HTTP/1.1\r\n%s\r\n" % (p, a),
               "GET http://allowed.test:%d/#f HTTP/1.1\r\n%s\r\n" % (p, a),
               "GET http://allowed.test:%d/ HTTP/2.0\r\n%s\r\n" % (p, a),
               "GET  http://allowed.test:%d/ HTTP/1.1\r\n%s\r\n" % (p, a),
               "POST http://allowed.test:%d/ HTTP/1.1\r\n%sTransfer-Encoding: chunked\r\n\r\n" % (p, a),
               "POST http://allowed.test:%d/ HTTP/1.1\r\n%sContent-Length: 1\r\nContent-Length: 2\r\n\r\n"
               % (p, a),
               "GET http://allowed.test:%d/ HTTP/1.1\r\n%sX: a\r\n folded\r\n\r\n" % (p, a),
               "GET http://allowed.test:%d/ HTTP/1.1\n%s\n" % (p, a),
               "GET http://allowed.test:%d/ HTTP/1.1\r\n%sX: a\rInjected: b\r\n\r\n" % (p, a)]
        for request in bad:
            sock = self.client(request)
            head, _ = read_head(sock)
            self.assertIn(" 400 ", head.split("\r\n")[0], request)
            sock.close()
        self.assertEqual(server.accepted, 0)

    def test_tls_not_terminated(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        hello = bytes(range(256)) * 8
        early = b"\x16\x03\x01\x02\x00early-client-hello"
        sock = self.client(("CONNECT allowed.test:%d HTTP/1.1\r\n%s\r\n" % (server.port, auth(token)))
                           .encode() + early)
        head, rest = read_head(sock)
        self.assertIn(" 200 ", head)
        sock.sendall(hello)
        expected = early + hello
        got = rest
        while len(got) < len(expected):
            got += sock.recv(65536)
        sock.close()
        self.assertEqual(got, expected)
        self.assertEqual(b"".join(server.received), expected)


class TestCaps(ProxyCase):
    def test_byte_cap(self):
        server = self.server("blob", 5000)
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy(byte_cap=1000)
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, rest = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        data = rest + read_all(sock)
        sock.close()
        self.assertEqual(len(data), 1000)
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["outcome"], "byte cap")
        self.assertEqual(entry["bytes_received"], 1000)
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 403 ", head)
        sock.close()
        self.assertIn("byte cap", self.wait_log(proxy, token, 2)[1]["reason"])

    def test_byte_cap_upload_tunnel(self):
        server = self.server("sink")
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy(byte_cap=1000)
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        try:
            for _ in range(10):
                sock.sendall(b"u" * 500)
        except OSError:
            pass
        self.assertEqual(drain(sock), b"")
        sock.close()
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["outcome"], "byte cap")
        self.assertEqual(entry["bytes_sent"], 1000)
        deadline = time.time() + 5
        while sum(map(len, server.received)) < 1000 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(sum(map(len, server.received)), 1000)

    def test_byte_cap_upload_plain_http(self):
        server = self.server("sink")
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy(byte_cap=1000)
        token = proxy.register(["allowed.test:%d" % server.port])
        sock = self.client("POST http://allowed.test:%d/ HTTP/1.1\r\n%sContent-Length: 5000\r\n\r\n"
                           % (server.port, auth(token)))
        try:
            for _ in range(10):
                sock.sendall(b"u" * 500)
        except OSError:
            pass
        drain(sock)
        sock.close()
        entry = self.wait_log(proxy, token)[0]
        self.assertEqual(entry["outcome"], "byte cap")
        self.assertEqual(entry["bytes_sent"], 1000)
        deadline = time.time() + 5
        while sum(map(len, server.received)) < 1000 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(sum(map(len, server.received)), 1000)

    def test_connection_cap(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        for _ in range(egress.CONNECTION_CAP):
            sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
            self.assertIn(" 200 ", head)
            sock.close()
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 403 ", head)
        sock.close()
        log = self.wait_log(proxy, token, egress.CONNECTION_CAP + 1)
        self.assertEqual(sum("connection cap" in (e["reason"] or "") for e in log), 1, log)
        self.assertEqual(server.accepted, egress.CONNECTION_CAP)
        other = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(other, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        sock.close()

    def test_idle_timeout(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy(idle_timeout=0.3)
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        self.assertEqual(read_all(sock), b"")
        sock.close()
        self.assertEqual(self.wait_log(proxy, token)[0]["outcome"], "idle timeout")


class TestTokensAndLimits(ProxyCase):
    def test_missing_or_stale_token_refused(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        target = "allowed.test:%d" % server.port
        for extra in ("", auth("unknown"), "Proxy-Authorization: Basic !!!\r\n",
                      "Proxy-Authorization: Bearer %s\r\n" % token):
            sock = self.client("CONNECT %s HTTP/1.1\r\n%s\r\n" % (target, extra))
            head, _ = read_head(sock)
            self.assertIn(" 407 ", head.split("\r\n")[0], extra)
            self.assertIn("Proxy-Authenticate: Basic", head)
            sock.close()
        log = proxy.release(token)
        self.assertEqual(log, [])
        sock, head, _ = self.connect(token, target)
        self.assertIn(" 407 ", head)
        sock.close()
        self.assertEqual(server.accepted, 0)
        self.assertEqual(self.calls, [])

    def test_release_closes_open_tunnels(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        sock.sendall(b"hi")
        self.assertEqual(sock.recv(2), b"hi")
        started = time.time()
        log = proxy.release(token)
        self.assertLess(time.time() - started, 5)
        self.assertEqual(read_all(sock), b"")
        sock.close()
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["outcome"], "released")
        self.assertEqual(log[0]["bytes_sent"], 2)

    def test_tokens_accounted_separately(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        first = proxy.register(["allowed.test:%d" % server.port])
        second = proxy.register(["other.test"])
        sock, head, _ = self.connect(second, "allowed.test:%d" % server.port)
        self.assertIn(" 403 ", head)
        sock.close()
        sock, head, _ = self.connect(first, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        sock.close()
        self.assertEqual(len(self.wait_log(proxy, first)), 1)
        self.assertEqual(self.wait_log(proxy, second)[0]["outcome"], "refused")

    def test_register_rejects_bad_entries(self):
        proxy = self.proxy()
        for entries in ([], ["bad host"], ["*.org"], "allowed.test"):
            with self.assertRaises(ValueError):
                proxy.register(entries)

    def test_header_size_bound(self):
        proxy = self.proxy()
        token = proxy.register(["allowed.test"])
        sock = self.client("CONNECT allowed.test:443 HTTP/1.1\r\n%sX: %s\r\n\r\n"
                           % (auth(token), "a" * (egress.HEADER_LIMIT + 10)))
        head, _ = read_head(sock)
        self.assertIn(" 431 ", head.split("\r\n")[0])
        sock.close()

    def test_slow_client_header_timeout(self):
        proxy = self.proxy(header_timeout=0.3)
        started = time.time()
        sock = self.client("CONNECT allowed.test:443 HTTP/1.1\r\n")
        head, _ = read_head(sock)
        self.assertIn(" 408 ", head.split("\r\n")[0])
        self.assertLess(time.time() - started, 3)
        sock.close()

    def test_handler_bound(self):
        proxy = self.proxy(max_handlers=2, header_timeout=2)
        held = [self.client("CONNECT a") for _ in range(2)]
        time.sleep(0.2)
        sock = self.client("CONNECT allowed.test:443 HTTP/1.1\r\n\r\n")
        head, _ = read_head(sock)
        self.assertIn(" 503 ", head.split("\r\n")[0])
        sock.close()
        for s in held:
            s.close()

    def test_stop_closes_everything(self):
        server = self.server()
        self.answers["allowed.test"] = "127.0.0.1"
        proxy = self.proxy()
        token = proxy.register(["allowed.test:%d" % server.port])
        sock, head, _ = self.connect(token, "allowed.test:%d" % server.port)
        self.assertIn(" 200 ", head)
        proxy.stop()
        self.assertEqual(read_all(sock), b"")
        sock.close()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1).close()


if __name__ == "__main__":
    unittest.main()
