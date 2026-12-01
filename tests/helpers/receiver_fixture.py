"""Synthetic loopback receiver: durable ID deduplication, controllable reply loss.

Only for tests/examples. This is not an email or messenger integration.
"""
from contextlib import closing
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
import threading
import time


class Receiver:
    def __init__(self, path, token, modes=()):
        self.path, self.token, self.modes = path, token, list(modes)
        self.entered, self.release = threading.Event(), threading.Event()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS received(id TEXT PRIMARY KEY,payload TEXT NOT NULL,accepted REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS attempts(seq INTEGER PRIMARY KEY,id TEXT NOT NULL,duplicate INTEGER NOT NULL)")
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                self.connection.settimeout(4)
                if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + fixture.token):
                    self.send_error(403)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    self.send_error(413)
                    return
                raw = self.rfile.read(length)
                payload = json.loads(raw)
                identifier = payload["id"]
                if self.headers.get("Idempotency-Key") != identifier:
                    self.send_error(400)
                    return
                with closing(sqlite3.connect(fixture.path)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    previous = db.execute("SELECT payload FROM received WHERE id=?", (identifier,)).fetchone()
                    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
                    if previous and previous[0] != canonical:
                        self.send_error(409)
                        return
                    db.execute("INSERT OR IGNORE INTO received VALUES(?,?,?)", (identifier, canonical, time.time()))
                    db.execute("INSERT INTO attempts(id,duplicate) VALUES(?,?)", (identifier, int(previous is not None)))
                # Persistence precedes the response, including deliberate loss.
                mode = fixture.modes.pop(0) if fixture.modes else "accept"
                fixture.entered.set()
                if mode == "drop":
                    self.close_connection = True
                    return
                if mode == "block":
                    fixture.release.wait(5)
                body = json.dumps({"id": "wrong" if mode == "wrong" else identifier, "accepted": True}).encode()
                if mode == "large":
                    body = b"x" * 8193
                code = 302 if mode == "redirect" else 503 if mode == "error" else 200
                try:
                    self.send_response(code)
                    if mode == "redirect":
                        self.send_header("Location", fixture.url + "/redirected")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.http.block_on_close = False
        self.url = f"http://127.0.0.1:{self.http.server_port}/receive"
        self.thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.03})
        self.thread.start()

    def evidence(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {"accepted_ids": [r[0] for r in db.execute("SELECT id FROM received ORDER BY id")],
                    "attempts": [{"id": r[0], "duplicate": bool(r[1])} for r in db.execute("SELECT id,duplicate FROM attempts ORDER BY seq")]}

    def close(self):
        self.release.set()
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=3)
