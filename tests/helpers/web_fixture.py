"""Synthetic selected web sources for tests and local demonstrations only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading


class SourceServer:
    def __init__(self, routes, *, tls=None):
        self.routes, self.requests = routes, []
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                owner.requests.append({"path": self.path, "headers": dict(self.headers)})
                entry = owner.routes.get(self.path, owner.routes.get(self.path.partition("?")[0], {"status": 404, "body": b"Missing"}))
                if callable(entry):
                    entry = entry()
                body = entry.get("body", b"Fixture text")
                try:
                    self.send_response(entry.get("status", 200))
                    self.send_header("Content-Type", entry.get("content_type", "text/plain; charset=utf-8"))
                    self.send_header("Content-Length", str(entry.get("length", len(body))))
                    for key, value in entry.get("headers", {}).items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.block_on_close = False
        if tls:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.base = f"{'https' if tls else 'http'}://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.03})
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
