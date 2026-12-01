"""Isolated browser acceptance service; all model and source data are synthetic."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys
import threading

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests" / "helpers")]
from framex_agents.service import Service
from framex_agents.service_http import server
from web_fixture import SourceServer

PAGE = "The fictional workshop opens at 09:00 on Tuesday."
ARTIFACT = '\ufeff<script>window.fileInjected=true</script>\r\n' + "\n".join(f"File evidence line {n:04d}" for n in range(1, 901)) + "\nFINAL FILE LINE"


def first(action, paths=()):
    return {"contract": {"mode": "files" if paths else "answer", "paths": list(paths)}, "action": action}


def proposals(request):
    finish = lambda text: {"kind": "finish", "text": text}
    if request == "Help me choose a file.":
        return [first({"kind": "ask", "text": "Which file should I read?"})]
    if request == "Use notes.txt and create summary.txt.":
        return [first({"kind": "read", "path": "notes.txt"}, ["summary.txt"]),
                {"kind": "write", "path": "summary.txt", "text": "A synthetic workshop summary."},
                finish("Created summary.txt from the selected notes.")]
    if request == "Create another file.":
        return [first({"kind": "write", "path": "another.txt", "text": "Not authorized"}, ["another.txt"]),
                {"kind": "blocked", "text": "Creating files was not granted for this request."}]
    if request == "Create a file for inspection.":
        return [first({"kind": "write", "path": "report.html", "text": ARTIFACT}, ["report.html"]),
                finish("Created report.html for inspection.")]
    if request == "Read the reference with evidence.":
        return [first({"kind": "fetch", "source": "reference"}),
                {"kind": "cite", "source": "reference", "text_sha256": hashlib.sha256(PAGE.encode()).hexdigest(),
                 "claim": PAGE, "quote": PAGE},
                finish(PAGE + ' [cite:1]\nLiteral source text: <img src=x onerror="window.injected=true">')]
    if request == "Show the complete long answer.":
        return [first(finish("\n".join(f"Recorded line {n:04d}" for n in range(1, 751)) + "\nFINAL LINE"))]
    return [first(finish("Recorded: " + request))]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    directory = args.directory.resolve(strict=True)
    closed = threading.Event()
    source = SourceServer({"/reference": {"body": PAGE.encode()}})
    lock = threading.Lock()

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            context = json.loads(payload["messages"][-1]["content"])
            with lock, (directory / "model-inputs.jsonl").open("a") as stream:
                stream.write(json.dumps(context) + "\n")
            request = context["request"]
            if request == "Keep working until I stop.":
                (directory / "slow-started").write_text("Synthetic provider admitted")
                closed.wait(120)
            script = proposals(request)
            if context.get("phase"):
                script = [script[0]["contract"], script[0]["action"], *script[1:]]
            if context.get("context_version") == "praxis-context-10":
                inputs = [script[1]["path"]] if script[1].get("kind") == "read" else []
                script[0] = {"inputs": inputs, "outputs": script[0]["paths"]}
                fields = {"finish": "answer", "ask": "question", "blocked": "blocker"}
                script = [{"kind": "respond", fields[p["kind"]]: p["text"]} if p.get("kind") in fields else p for p in script]
            index = context["step"] - 1
            value = script[index] if index < len(script) else {"kind": "blocked", "text": "Unexpected extra model call"}
            body = json.dumps({"done": True, "message": {"content": json.dumps(value)},
                               "prompt_eval_count": 1, "eval_count": 1}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    model.daemon_threads = True
    model.block_on_close = False
    model_thread = threading.Thread(target=model.serve_forever, kwargs={"poll_interval": 0.02})
    model_thread.start()
    os.environ.update(FRAMEX_MODEL_PROVIDER="ollama", FRAMEX_MODEL="synthetic-browser-fixture",
                      PRAXIS_MODEL_ADAPTER="praxis-json-2",
                      FRAMEX_MODEL_ENDPOINT=f"http://127.0.0.1:{model.server_port}",
                      PYTHONPATH=os.pathsep.join([str(ROOT / "src")]))
    # The one local user; the page connects without sign-in.
    workspace = directory / "alice"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("Synthetic workshop notes.")
    config = {"alice": {"workspace": str(workspace), "allow_write": True, "allow_edit": True, "allow_delegation": False,
                        "allow_memory_write": False, "memories": [], "skills": [],
                        "web_sources": {"reference": source.base + "/reference"}}}
    service = Service(directory / "state.sqlite", ROOT / ".venv/bin/framex", config)
    http = server(service, web_ui=True)
    def stop(_signal, _frame):
        threading.Thread(target=http.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        service.start()
        print(json.dumps({"url": f"http://127.0.0.1:{http.server_port}", "mode": "synthetic local fixtures"}), flush=True)
        http.serve_forever(poll_interval=0.02)
    finally:
        try:
            service.close()
        finally:
            closed.set()
            http.server_close()
            model.shutdown()
            model.server_close()
            model_thread.join(timeout=3)
            (directory / "source-requests.json").write_text(json.dumps(source.requests, indent=2))
            source.close()


if __name__ == "__main__":
    main()
