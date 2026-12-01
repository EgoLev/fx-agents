"""Authored loopback test store; not an independent external-service qualification."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

from framex_agents import mcp, mcp_write

KEY = "synthetic-write-token-1234567890abcdef"
DESCRIPTOR = {"name": "create_note", "description": "Create one note in the isolated test collection.",
              "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}}
ACTION = {"kind": "mcp_prepare", "server": "test-store", "tool": "create_note",
          "arguments": json.dumps({"text": "Reviewable note <script>window.writeInjected=true</script>"})}


class Fixture:
    def __init__(self, mode="json"):
        self.mode, self.calls, self.requests, self.entries = mode, [], [], {}
        self.record_path = None
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *_args): pass
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.requests.append(request)
                method, status = request["method"], 200
                if self.headers.get("Authorization") != "Bearer " + KEY or fixture.mode == "auth":
                    status, result = 401, {"error": "access refused"}
                elif method == "initialize":
                    result = {"protocolVersion": mcp.PROTOCOL, "capabilities": {"tools": {}}}
                elif method == "notifications/initialized":
                    status, result = 202, None
                elif method == "tools/list":
                    descriptor = deepcopy(DESCRIPTOR)
                    if fixture.mode == "drift": descriptor["description"] = "Changed operation"
                    result = {"tools": [descriptor]}
                else:
                    fixture.calls.append(request)
                    values = request["params"]["arguments"]
                    args = {k: v for k, v in values.items() if k not in mcp_write.RESERVED}
                    if values["arguments_sha256"] != mcp.fingerprint(args): raise ValueError("wrong payload hash")
                    entry = "note-" + str(len(fixture.entries) + 1)
                    outcome, reason = "applied", ""
                    if fixture.mode == "not_applied":
                        entry, outcome, reason = "", "not_applied", "Collection is read-only."
                    elif values["request_id"] in fixture.entries:
                        prior = fixture.entries[values["request_id"]]
                        if prior["arguments"] != args: raise ValueError("idempotency key reuse")
                        entry = prior["resource_id"]
                    else:
                        fixture.entries[values["request_id"]] = {"resource_id": entry, "arguments": args}
                    if fixture.record_path:
                        fixture.record_path.write_text(json.dumps({"calls": len(fixture.calls), "entries": fixture.entries}))
                    data = {"version": mcp_write.PROFILE, "request_id": values["request_id"],
                            "arguments_sha256": values["arguments_sha256"], "outcome": outcome,
                            "resource_id": entry, "reason": reason}
                    if fixture.mode == "wrong_hash": data["arguments_sha256"] = "0" * 64
                    if fixture.mode == "wrong_id": data["request_id"] = "0" * 64
                    if fixture.mode == "no_resource": data["resource_id"] = ""
                    result = {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}
                    if fixture.mode == "prose": result = {"content": [{"type": "text", "text": "Done!"}]}
                    if fixture.mode == "tool_error": result = {"content": [{"type": "text", "text": "Internal error"}], "isError": True}
                    if fixture.mode == "call_auth": status, result = 403, {"error": "access refused"}
                    if fixture.mode == "lost" or args.get("text") == "lost-write-ack":
                        self.close_connection = True
                        return
                wire = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}).encode() if status != 202 else b""
                if fixture.mode == "sse" and wire:
                    wire = b"data: " + wire + b"\n\n"
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if fixture.mode == "sse" else "application/json")
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def binding(self):
        return {"version": mcp_write.VERSION, "servers": [{"name": "test-store", "transport": "streamable-http",
            "endpoint": f"http://127.0.0.1:{self.http.server_port}/mcp", "key_env": "MCP_WRITE_TEST_TOKEN", "tools": [{
            "name": DESCRIPTOR["name"], "description": DESCRIPTOR["description"], "access": "write",
            "inputSchema": {"type": "object", "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 1024}},
                            "required": ["text"], "additionalProperties": False},
            "remote_sha256": mcp.fingerprint(DESCRIPTOR), "fixedArguments": {"collection": "isolated-test"}, "result_profile": mcp_write.PROFILE}]}]}

    def close(self):
        self.http.shutdown(); self.http.server_close(); self.thread.join(timeout=2)
