"""Loopback transport for the one local user, with an optional same-origin conversation UI.

There is no sign-in: the service runs on this machine only (127.0.0.1). What keeps other parties out is
the exact loopback Host (no DNS rebinding) and the same-origin checks (no other website can drive it)."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import signal
import threading
from urllib.parse import quote

from .runtime import encode
from .service import Conflict, NotFound, Service, VERSION


class TooLarge(Exception):
    pass


class Unsupported(Exception):
    pass


def server(service, port=0, *, web_ui=False):
    from .web import assets, CSP, ActivityViews
    from .artifacts import ArtifactViews
    static = assets() if web_ui else {}
    activity = ActivityViews(service)
    artifacts = ArtifactViews(service) if web_ui else None
    owner = service.owner
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        block_on_close = False

        def __init__(self):
            self.slots = threading.BoundedSemaphore(8)
            super().__init__(("127.0.0.1", port), Handler)

        def process_request(self, request, address):
            if not self.slots.acquire(blocking=False):
                try:
                    request.settimeout(1)
                    request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                finally:
                    self.shutdown_request(request)
                return
            try:
                super().process_request(request, address)
            except BaseException:
                self.slots.release()
                raise

        def process_request_thread(self, request, address):
            try:
                super().process_request_thread(request, address)
            finally:
                self.slots.release()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *_args):
            pass

        def send_bytes(self, code, data, media, headers=()):
            self.send_response(code)
            self.send_header("Content-Type", media)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def respond(self, code, value, headers=()):
            data = encode(value).encode()
            if len(data) > 262144:
                code, data = 500, b'{"error":"response exceeds the transport bound"}'
            self.send_bytes(code, data, "application/json; charset=utf-8", headers)

        def read_payload(self):
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) > 1 or (lengths and not lengths[0].isdecimal()):
                raise ValueError("one valid Content-Length is required")
            length = int(lengths[0]) if lengths else 0
            if (self.command == "POST" and not 0 < length <= 65536) or (self.command == "GET" and length != 0):
                raise TooLarge
            if self.command != "POST":
                return None
            if self.headers.get_content_type() != "application/json":
                raise Unsupported
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError("incomplete request body")
            def invalid_constant(_value):
                raise ValueError("non-finite JSON number")
            return json.loads(data.decode("utf-8"), parse_constant=invalid_constant)

        def dispatch(self):
            try:
                host = f"127.0.0.1:{self.server.server_port}"
                origins = self.headers.get_all("Origin", [])
                hosts = self.headers.get_all("Host", [])
                if hosts != [host] or origins and not (web_ui and origins == ["http://" + host]):
                    raise PermissionError("exact loopback Host and an enabled same-origin browser are required")
                site = self.headers.get_all("Sec-Fetch-Site", [])
                if site not in ([], ["same-origin"], ["none"]):
                    raise PermissionError("cross-origin browser requests are unsupported")
                if self.headers.get("Transfer-Encoding") is not None or self.headers.get("Expect") is not None or "?" in self.path:
                    raise ValueError("chunked, Expect and query-string requests are unsupported")
                if self.command == "GET" and self.path in static:
                    if self.headers.get_all("Content-Length", []) not in ([], ["0"]):
                        raise ValueError("static requests cannot contain a body")
                    data, media = static[self.path]
                    self.send_bytes(200, data, media)
                    return
                payload = self.read_payload()
                if web_ui and self.command == "GET":
                    match = re.fullmatch(r"/v1/ui/messages/([a-f0-9]{32})/artifacts(?:/([a-f0-9]{64})(/(?:content|change))?)?", self.path)
                    if match:
                        if match[3] == "/change":
                            self.respond(200, artifacts.change(owner, match[1], match[2]))
                        elif match[3]:
                            item, data = artifacts.content(owner, match[1], match[2])
                            self.send_bytes(200, data, "text/plain; charset=utf-8", (
                                ("Content-Disposition", "attachment; filename=\"praxis-recorded.txt\"; filename*=UTF-8''" + quote(item["filename"], safe="")),
                                ("X-Praxis-Content-SHA256", item["sha256"])))
                        else:
                            result = artifacts.detail(owner, match[1], match[2]) if match[2] else artifacts.listing(owner, match[1])
                            self.respond(200, result)
                        return
                    match = re.fullmatch(r"/v1/ui/schedules(?:/before/([a-f0-9]{32}))?", self.path)
                    if match:
                        self.respond(200, activity.schedules(owner, match[1]))
                        return
                    match = re.fullmatch(r"/v1/ui/schedules/([a-f0-9]{32})", self.path)
                    if match:
                        self.respond(200, activity.schedule(owner, match[1]))
                        return
                    match = re.fullmatch(r"/v1/ui/notifications/(pending|acknowledged)(?:/before/([a-f0-9]{32}))?", self.path)
                    if match:
                        self.respond(200, activity.notifications(owner, match[1], match[2]))
                        return
                    if self.path == "/v1/ui/session":
                        self.respond(200, service.ui_session(owner))
                        return
                    match = re.fullmatch(r"/v1/ui/conversations(?:/before/([0-9]{1,19}))?", self.path)
                    if match:
                        self.respond(200, service.ui_conversations(owner, int(match[1]) if match[1] else None))
                        return
                    match = re.fullmatch(r"/v1/ui/messages/([a-f0-9]{32})", self.path)
                    if match:
                        self.respond(200, service.ui_message(owner, match[1]))
                        return
                if self.command == "POST" and self.path == "/v1/messages":
                    result = service.submit(owner, payload)
                    self.respond(200 if result["duplicate"] else 202, result)
                    return
                if self.path == "/v1/destinations" and self.command == "GET":
                    self.respond(200, {"destinations": sorted(service.destinations[owner])})
                    return
                if self.path == "/v1/deliveries" and self.command == "GET":
                    self.respond(200, service.delivery.listing(owner))
                    return
                match = re.fullmatch(r"/v1/deliveries/([a-f0-9]{32})(/cancel)?", self.path)
                if match and self.command == "GET" and match[2] is None:
                    self.respond(200, service.delivery.status(owner, match[1]))
                    return
                if match and self.command == "POST" and match[2] == "/cancel":
                    if payload != {}:
                        raise ValueError("cancel takes an empty JSON object")
                    self.respond(200, service.delivery.cancel(owner, match[1]))
                    return
                if self.path == "/v1/agents" and self.command == "GET":
                    self.respond(200, service.agents(owner))
                    return
                if self.path == "/v1/agents/order" and self.command == "POST":
                    if not isinstance(payload, dict) or "order" not in payload or set(payload) - {"order", "collapsed"}:
                        raise ValueError("send {\"order\": [names], \"collapsed\": [names]}")
                    self.respond(200, service.order_agents(owner, payload["order"], payload.get("collapsed", [])))
                    return
                match = re.fullmatch(r"/v1/agents/([a-z][a-z0-9-]{0,47})/(title|delete)", self.path)
                if match and self.command == "POST":
                    if match[2] == "title":
                        if not isinstance(payload, dict) or set(payload) != {"title"}:
                            raise ValueError("send {\"title\": TEXT}")
                        self.respond(200, service.retitle_agent(owner, match[1], payload["title"]))
                    else:
                        if payload != {}:
                            raise ValueError("delete takes an empty JSON object")
                        self.respond(200, service.delete_agent(owner, match[1]))
                    return
                match = re.fullmatch(r"/v1/agents/([a-z][a-z0-9-]{0,47})/run", self.path)
                if match and self.command == "POST":
                    if not isinstance(payload, dict) or set(payload) - {"model"} or not isinstance(payload.get("model", ""), str):
                        raise ValueError("run takes an empty JSON object or {\"model\": NAME}")
                    result = service.run_agent(owner, match[1], payload.get("model") or None)
                    self.respond(200 if result["duplicate"] else 202, result)
                    return
                if self.path == "/v1/memory" and self.command == "GET":
                    self.respond(200, service.memories(owner))
                    return
                match = re.fullmatch(r"/v1/memory/([A-Za-z0-9_-]{1,96})/(forget|ingest|reset|rules|dream|ask|message)", self.path)
                if match and self.command == "POST":
                    action = {"forget": service.memory_forget, "ingest": service.memory_ingest,
                              "reset": service.memory_reset, "rules": service.memory_rule_change,
                              "dream": service.memory_dream, "ask": service.memory_ask,
                              "message": service.memory_message}[match[2]]
                    self.respond(200, action(owner, match[1], payload))
                    return
                if self.path == "/v1/rules" and self.command == "GET":
                    self.respond(200, service.rules(owner))
                    return
                match = re.fullmatch(r"/v1/rules/([a-z][a-z0-9-]{0,47})", self.path)
                if match and self.command == "POST":
                    self.respond(200, service.rules_change(owner, match[1], payload))
                    return
                if self.path == "/v1/schedules":
                    if self.command == "POST":
                        result = service.scheduler.create(owner, payload)
                        self.respond(200 if result["duplicate"] else 202, result)
                    else:
                        self.respond(200, service.scheduler.listing(owner))
                    return
                match = re.fullmatch(r"/v1/schedules/([a-f0-9]{32})(/cancel)?", self.path)
                if match and self.command == "GET" and match[2] is None:
                    self.respond(200, service.scheduler.status(owner, match[1]))
                    return
                if match and self.command == "POST" and match[2] == "/cancel":
                    if payload != {}:
                        raise ValueError("cancel takes an empty JSON object")
                    self.respond(200, service.scheduler.cancel(owner, match[1]))
                    return
                if self.path == "/v1/notifications" and self.command == "GET":
                    self.respond(200, service.scheduler.notifications(owner))
                    return
                match = re.fullmatch(r"/v1/notifications/([a-f0-9]{32})(/ack)?", self.path)
                if match and self.command == "GET" and match[2] is None:
                    self.respond(200, service.scheduler.notification(owner, match[1]))
                    return
                if match and self.command == "POST" and match[2] == "/ack":
                    if payload != {}:
                        raise ValueError("ack takes an empty JSON object")
                    self.respond(200, service.scheduler.notification(owner, match[1], acknowledge=True))
                    return
                match = re.fullmatch(r"/v1/messages/([a-f0-9]{32})/mcp-write(/approve)?", self.path)
                if match and self.command == "GET" and not match[2]:
                    self.respond(200, service.writes.view(owner, match[1]))
                    return
                if match and self.command == "POST" and match[2]:
                    self.respond(202, service.writes.approve(owner, match[1], payload))
                    return
                match = re.fullmatch(r"/v1/messages/([a-f0-9]{32})(/stop)?", self.path)
                if match and self.command == "POST" and match[2] == "/stop":
                    if payload != {}:
                        raise ValueError("stop takes an empty JSON object")
                    self.respond(200, service.stop(owner, match[1]))
                    return
                if match and self.command == "GET" and match[2] is None:
                    self.respond(200, service.status(owner, match[1]))
                    return
                match = re.fullmatch(r"/v1/conversations/([a-f0-9]{32})/(hide|unhide)", self.path)
                if match and self.command == "POST":
                    if payload != {}:
                        raise ValueError("hide takes an empty JSON object")
                    self.respond(200, service.hide_conversation(owner, match[1], match[2] == "hide"))
                    return
                match = re.fullmatch(r"/v1/conversations/([a-f0-9]{32})", self.path)
                if match and self.command == "GET":
                    self.respond(200, service.conversation(owner, match[1]))
                    return
                if self.command == "GET" and self.path == "/v1/status":
                    with service.connect() as db:
                        counts = {row["state"]: row["n"] for row in db.execute(
                            "SELECT state,COUNT(*) AS n FROM service_messages WHERE owner=? GROUP BY state", (owner,))}
                    self.respond(200, {"version": VERSION, "principal": owner, "accepting": not service.closing.is_set(),
                                       "queue": counts, "engine_sha256": service.engine_hash})
                    return
                raise NotFound("unknown route")
            except TooLarge:
                self.respond(413, {"error": "request body exceeds transport bounds"})
            except PermissionError as exc:
                self.respond(403, {"error": str(exc)})
            except NotFound as exc:
                self.respond(404, {"error": str(exc)})
            except Conflict as exc:
                self.respond(409, {"error": str(exc)})
            except Unsupported:
                self.respond(415, {"error": "application/json required"})
            except (ValueError, TypeError) as exc:
                self.respond(400, {"error": str(exc)[:300]})
            except TimeoutError:
                self.respond(408, {"error": "request timed out"})
            except Exception:
                self.respond(500, {"error": "internal error; inspect status before retrying with the same idempotency key"})

        def handle_request(self):
            try:
                self.dispatch()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass  # A lost acknowledgement does not cancel an accepted message.

        do_GET = handle_request
        do_POST = handle_request

    return Server()


def serve(path, binary, config, *, fixtures=None, review_fixtures=None, port=8795, queue_limit=32, web_ui=False):
    service = Service(path, binary, config, fixtures=fixtures, review_fixtures=review_fixtures, queue_limit=queue_limit)
    http = None
    previous = signal.getsignal(signal.SIGTERM)
    shutdown = threading.Event()
    try:
        http = server(service, port, web_ui=web_ui)
        def terminate(_signal, _frame):
            if not shutdown.is_set():
                shutdown.set()
                threading.Thread(target=http.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, terminate)
        service.start()
        print(encode({"url": f"http://127.0.0.1:{http.server_port}", "version": VERSION, "web_ui": web_ui}), flush=True)
        try:
            http.serve_forever(poll_interval=0.1)
        except KeyboardInterrupt:
            pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        if http:
            http.server_close()
        service.close()
