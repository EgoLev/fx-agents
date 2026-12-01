"""A read-only page for the recorded runs: compare one question across strategies and
models, with route, memory lines shown, citations, model calls, cost and time.

    uv run python evaluation/dreamrag/explore.py        # http://127.0.0.1:8797/

Loopback only. Reads runs/*.json and the datasets; never calls a model or writes a file.
"""

import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

HERE = Path(__file__).resolve().parent
RUNS = HERE / "runs"
NAME = re.compile(r"^[A-Za-z0-9_.-]+\.json$")


def runs():
    out = []
    for path in sorted(RUNS.glob("*.json")):
        data = json.loads(path.read_text())
        out.append({"file": path.name, "size": data["dataset"]["size"], "config": data["config"],
                    "extractor": data.get("extractor"), "summary": data["summary"], "started": data["started"]})
    return out


def dataset(size):
    folder = HERE / "datasets" / size
    lines = [json.loads(x) for x in (folder / "conversation.jsonl").read_text().splitlines() if x]
    questions = [json.loads(x) for x in (folder / "questions.jsonl").read_text().splitlines() if x]
    return {"utterances": {u["uid"]: u for u in lines}, "questions": questions}


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path in ("/", "/index.html"):
            return self.send(200, (HERE / "web" / "explore.html").read_bytes(), "text/html")
        if path == "/api/runs":
            return self.send(200, runs())
        if path.startswith("/api/run/"):
            name = path.rsplit("/", 1)[-1]
            if NAME.match(name) and (RUNS / name).is_file():
                return self.send(200, json.loads((RUNS / name).read_text()))
        if path.startswith("/api/dataset/"):
            size = path.rsplit("/", 1)[-1]
            if size in ("S", "M", "L"):
                return self.send(200, dataset(size))
        self.send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8797)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"DreamRAG runs: http://127.0.0.1:{args.port}/")
    server.serve_forever()


if __name__ == "__main__":
    main()
