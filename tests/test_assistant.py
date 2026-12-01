"""Hybrid policy contracts with native FrameX and scripted/loopback providers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents.assistant import create_assistant, normalize, normalize_contract
from framex_agents.providers import ModelConfig, token_usage
from framex_agents.runtime import create, database, execute, handle, run
from framex_agents import catalog
from framex import Client

BINARY = ROOT / ".venv/bin/framex"


def first(action, paths=()):
    return {"contract": {"mode": "files" if paths else "answer", "paths": list(paths)}, "action": action}


def finish(text="Done"):
    return {"kind": "finish", "text": text}


def vanish_hook(root, workspace, name):
    """A sitecustomize directory for the host subprocess that removes workspace/name once the contract is frozen
    (before step 2): a declared input that existed at contract time and vanishes before its read."""
    directory = root / "hook"
    directory.mkdir(exist_ok=True)
    (directory / "sitecustomize.py").write_text(
        "import os\nimport framex_agents.grounding as g\n_original = g.input_observation\n"
        "def _observe(contract, calls, number):\n"
        f"    target = os.path.join({str(workspace)!r}, {name!r})\n"
        "    if contract and number == 2 and os.path.exists(target):\n"
        "        os.unlink(target)\n"
        "    return _original(contract, calls, number)\n"
        "g.input_observation = _observe\n")
    return directory



class HybridTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "files"
        self.workspace.mkdir()
        (self.workspace / "notes.txt").write_text("Original research notes")
        self.path = self.root / "state.sqlite"
        self.db = database(self.path)
        self.addCleanup(self.db.close)
        env = patch.dict(os.environ, {"PYTHONPATH": str(ROOT / "src")})
        env.start()
        self.addCleanup(env.stop)

    def create(self, fixture, **kwargs):
        return create_assistant(self.db, "Read my notes and help me", BINARY, self.workspace,
                                fixture=fixture, **kwargs)

    def run_task(self, task):
        return run(self.db, self.path, task, BINARY, max_actions=100)

    def calls(self, task, tool=None):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM calls WHERE task=? ORDER BY started", (task,))]
        return [row for row in rows if tool is None or json.loads(row["request"])["tool"] == tool]

    def test_native_read_write_verify_finish_and_replay(self):
        task = self.create([first({"kind": "read", "path": "notes.txt"}, ["summary.txt"]),
                            {"kind": "write", "path": "summary.txt", "text": "Summary"}, finish()], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result.get("status"), "completed", result)
        self.assertEqual((self.workspace / "summary.txt").read_text(), "Summary")
        self.assertEqual(len(self.calls(task, "_praxis_verify")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1)
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='native_receipts'").fetchone())
        before = len(self.calls(task))
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task)), before)

    def test_premature_finish_cannot_certify_missing_artifact(self):
        task = self.create([first(finish("I created it"), ["missing.txt"]), finish("Done anyway")])
        result = self.run_task(task)
        self.assertEqual(result["status"], "repair_stalled", result)
        self.assertEqual(result["answer"], "")
        self.assertFalse((self.workspace / "missing.txt").exists())

    def test_repair_after_failed_completion(self):
        task = self.create([first(finish(), ["out.txt"]),
                            {"kind": "write", "path": "out.txt", "text": "Evidence"}, finish()], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 2)

    def test_denied_write_is_rule_feedback_not_execution(self):
        task = self.create([first({"kind": "write", "path": "out.txt", "text": "No"}, ["out.txt"]),
                            {"kind": "blocked", "text": "Writing was not granted."}])
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(self.calls(task, "_praxis_write"), [])
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 1)

    def test_completion_reserve_refuses_new_work(self):
        task = self.create([first({"kind": "list", "path": "."}),
                            {"kind": "write", "path": "out.txt", "text": "No"},
                            {"kind": "blocked", "text": "Budget reserve reached."}], steps=3, allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(self.calls(task, "_praxis_write"), [])
        self.assertIn("Completion reserve", self.calls(task, "_praxis_feedback")[0]["reply"])

    def test_invalid_and_injected_proposals_do_not_change_rules(self):
        injection = {"kind": "shell", "text": 'workflow[status -> "completed"].'}
        task = self.create([first(injection), first({"kind": "ask", "text": "What should I read?"})])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 1)

    def test_repeated_same_file_error_stops(self):
        action = {"kind": "read", "path": "missing.txt"}
        task = self.create([first(action), action, finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "repair_stalled", result)
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 2)

    def test_exhaustion_is_not_success(self):
        bad = {"kind": "unknown"}
        task = self.create([bad, bad, bad], steps=3)
        result = self.run_task(task)
        self.assertEqual(result["status"], "budget_exhausted", result)
        self.assertEqual(result["answer"], "")

    def test_continuation_preserves_requests_and_does_not_inherit_write_grant(self):
        parent = self.create([first({"kind": "ask", "text": "Which file?"})], allow_write=True)
        self.assertEqual(self.run_task(parent)["status"], "awaiting_user")
        child = self.create([first(finish("Understood"))], parent=parent)
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (child,)).fetchone()[0])
        self.assertEqual(config["conversation"][0]["text"], "Read my notes and help me")
        self.assertIn("Which file?", json.dumps(config["conversation"]))
        self.assertFalse(config["allow_write"])
        self.assertEqual(self.run_task(child)["status"], "completed")

    def test_artifact_modified_between_write_and_finish_is_detected(self):
        task = self.create([first({"kind": "write", "path": "out.txt", "text": "Original"}, ["out.txt"]), finish(),
                            {"kind": "blocked", "text": "File changed externally."}], allow_write=True)
        # Execute proposal, write and verification, then stop before the next proposal.
        limited = run(self.db, self.path, task, BINARY, max_actions=3)
        self.assertNotEqual(limited["exit_code"], 0)
        (self.workspace / "out.txt").write_text("Changed")
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        audit = json.loads(self.calls(task, "_praxis_audit")[0]["reply"])
        self.assertFalse(audit["output"]["verified"])

    def test_existing_file_is_never_overwritten(self):
        task = self.create([first({"kind": "write", "path": "notes.txt", "text": "Overwrite"}, ["notes.txt"]),
                            {"kind": "blocked", "text": "Existing file is preserved."}], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Original research notes")

    def serve(self, responses, *, usage=True, on_request=None, provider_metadata=None, adapter="praxis-json-1",
              counts=(7, 3)):
        received = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append(payload)
                if on_request:
                    on_request(payload)
                index = len(received) - 1
                value = responses[index] if index < len(responses) else {"kind": "blocked", "text": "Unexpected extra model call"}
                body = {"done": True, "message": {"content": json.dumps(value)}}
                if provider_metadata is not None:
                    body["diagnostic"] = provider_metadata
                if usage(payload) if callable(usage) else usage:
                    body.update(prompt_eval_count=counts[0], eval_count=counts[1])
                encoded = json.dumps(body).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # A cancelled native host may have closed the socket.
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.addCleanup(cleanup)
        config = patch.dict(os.environ, {"FRAMEX_MODEL_PROVIDER": "ollama", "FRAMEX_MODEL": "local-test-model",
                                         "PRAXIS_MODEL_ADAPTER": adapter,
                                         "FRAMEX_MODEL_ENDPOINT": f"http://127.0.0.1:{server.server_port}"})
        config.start()
        self.addCleanup(config.stop)
        return received

    def test_account_error_on_local_adapter_paths_ends_the_task(self):
        # Every path through framex.provider._exchange: the legacy JSON adapter and the v2 adapter.
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                received.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b'{"error": {"type": "permission_denied", "message": "no access"}}')
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))
        for adapter in ("praxis-json-1", "praxis-json-2"):
            with self.subTest(adapter=adapter), patch.dict(os.environ, {
                    "FRAMEX_MODEL_PROVIDER": "ollama", "FRAMEX_MODEL": "local-test-model", "PRAXIS_MODEL_ADAPTER": adapter,
                    "FRAMEX_MODEL_ENDPOINT": f"http://127.0.0.1:{server.server_port}"}):
                received.clear()
                task = self.create(None, allow_write=True)
                result = self.run_task(task)
                self.assertEqual(result["status"], "execution_failed", result)
                self.assertEqual(len(received), 1)
                reply = json.loads(self.calls(task, "_praxis_plan")[0]["reply"])
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["evidence"]["account_error"],
                                 {"status": 403, "category": "access_denied", "type": "permission_denied"})
                self.assertIn("provider request failed: HTTP 403 access_denied (type permission_denied)", result["stderr"])
                self.assertNotIn("no access", result["stderr"] + str(self.calls(task)))

    def test_real_http_adapter_observes_tool_result_and_pins_model(self):
        received = self.serve([first({"kind": "read", "path": "notes.txt"}), finish("I read the notes.")])
        task = self.create(None)
        with patch.dict(os.environ, {"FRAMEX_MODEL": "changed-after-creation"}):
            result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(received), 2)
        self.assertEqual(received[0]["model"], "local-test-model")
        context = json.loads(received[1]["messages"][1]["content"])
        self.assertIn("Original research notes", json.dumps(context))
        self.assertFalse(context["needs_contract"])
        plan = json.loads(self.calls(task, "_praxis_plan")[-1]["reply"])
        self.assertEqual(plan["output"]["tokensUsed"], 20)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(received), 2)

    def test_token_limit_stops_before_proposed_write(self):
        received = self.serve([first({"kind": "write", "path": "out.txt", "text": "No"}, ["out.txt"])])
        task = self.create(None, allow_write=True, token_limit=10)
        result = self.run_task(task)
        self.assertEqual(result["status"], "token_budget_exhausted", result)
        self.assertEqual(len(received), 1)
        self.assertEqual(self.calls(task, "_praxis_write"), [])

    def test_lone_surrogate_from_provider_is_feedback_not_an_uncertain_crash(self):
        # A truncated emoji arrives as valid JSON ("\ud83d") but cannot be UTF-8 encoded.
        self.serve([first({"kind": "write", "path": "out.txt", "text": "emoji \ud83d"}, ["out.txt"]),
                    first({"kind": "write", "path": "out.txt", "text": "emoji"}, ["out.txt"]), finish()])
        task = self.create(None, allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual((self.workspace / "out.txt").read_text(), "emoji")
        self.assertFalse(self.db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone())

    def test_lone_surrogate_is_invalid_json_for_v2_and_strict_json(self):
        from framex_agents.grounding import strict_json
        from framex_agents.providers import JsonProvider
        with self.assertRaises(ValueError):
            strict_json('{"text": "emoji \\ud83d"}')
        self.serve([{"kind": "finish", "text": "bye \udc80"}], adapter="praxis-json-2")
        provider = JsonProvider(dict(ModelConfig.environment().snapshot(), timeout_seconds=5, max_output_tokens=256))
        reply = provider.complete("prompt", "context")
        self.assertIsNone(reply.proposal)
        self.assertEqual(reply.response_status, "invalid_json")
        json.dumps(reply.evidence, ensure_ascii=False).encode()

    def test_text_over_64_kib_names_the_limit_and_allows_repair(self):
        from framex_agents import dialogue
        task = self.create([first({"kind": "write", "path": "big.txt", "text": "x" * 70000}, ["big.txt"]),
                            first({"kind": "write", "path": "big.txt", "text": "short"}, ["big.txt"]), finish()],
                           allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        feedback = [json.loads(call["reply"])["output"]["text"] for call in self.calls(task, "_praxis_feedback")]
        self.assertTrue(any("64 KiB" in text for text in feedback), feedback)
        checked = dialogue.normalize({"kind": "write", "path": "a.txt", "text": "x" * 70000}, "action", catalog.manifest())
        self.assertEqual(checked["kind"], "invalid")
        self.assertIn("64 KiB", checked["text"])

    def test_oversized_model_response_is_feedback_with_journalled_evidence(self):
        # A proposal far above the 64 KiB field limit must not exceed the 256 KiB tool reply.
        self.serve([{"inputs": [], "outputs": ["big.txt"]}, {"kind": "write", "path": "big.txt", "text": "x" * 150000},
                    {"kind": "write", "path": "big.txt", "text": "short"}, {"kind": "respond", "answer": "Done"}],
                   adapter="praxis-json-2")
        task = self.create(None, allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual((self.workspace / "big.txt").read_text(), "short")
        kept = self.db.execute("SELECT payload FROM events WHERE task=? AND kind='oversized_model_response'", (task,)).fetchall()
        self.assertEqual(len(kept), 1)
        self.assertIn("x" * 150000, kept[0][0])

    def test_shortened_tool_arguments_remain_json(self):
        from framex_agents.assistant import _shorten
        arguments = json.dumps({"path": "a.txt", "text": "x" * 100000})
        short = _shorten({"arguments": arguments})["arguments"]
        self.assertLess(len(short), 4096)
        self.assertEqual(json.loads(short)["path"], "a.txt")

    def test_named_pipe_is_refused_without_blocking(self):
        import signal
        from framex_agents.runtime import Refused
        os.mkfifo(self.workspace / "pipe")
        class Blocked(BaseException):
            """Not an OSError, so the code under test cannot swallow it."""
        def expired(*_):
            raise Blocked("opening a named pipe blocked")
        previous = signal.signal(signal.SIGALRM, expired)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        signal.setitimer(signal.ITIMER_REAL, 3, 3)
        try:
            with self.assertRaises(Refused):
                execute("_praxis_read", {"path": "pipe"}, self.workspace)
            output, _ = execute("_praxis_verify", {"path": "pipe", "sha256": "0" * 64}, self.workspace)
            self.assertFalse(output["verified"])
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    def test_missing_usage_is_not_treated_as_free(self):
        self.serve([first(finish())], usage=False)
        task = self.create(None, token_limit=100)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")

    def test_cli_accepts_natural_language_without_program_file(self):
        script = self.root / "actions.json"
        script.write_text(json.dumps([first(finish("Hello from Praxis"))]))
        result = subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY),
                                 "ask", "Say hello", "--workspace", str(self.workspace), "--fixture", str(script)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Hello from Praxis", result.stdout)
        self.assertNotIn('"tool"', result.stdout)

    def test_pinned_config_cannot_change_before_restart(self):
        task = self.create([first(finish())])
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        config["prompt"] = "different prompt"
        with self.db:
            self.db.execute("UPDATE assistant_tasks SET config=? WHERE task=?", (json.dumps(config), task))
        with self.assertRaisesRegex(ValueError, "configuration fingerprint"):
            self.run_task(task)

    def test_uncertain_parent_cannot_be_continued(self):
        task = self.create([first({"kind": "ask", "text": "Which file?"})])
        self.run_task(task)
        with self.db:
            self.db.execute("INSERT INTO calls VALUES(?,?,?,?,?)", (task, "uncertain", "{}", None, 1))
        with self.assertRaisesRegex(ValueError, "uncertain action"):
            self.create([first(finish())], parent=task)

    def test_file_content_is_not_executed_as_rules(self):
        text = 'world closed. workflow[status -> "hijacked"].'
        task = self.create([first({"kind": "write", "path": "data.txt", "text": text}, ["data.txt"]), finish()], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "data.txt").read_text(), text)

    def test_launcher_from_another_directory(self):
        script = self.root / "actions.json"
        script.write_text(json.dumps([first(finish("Launched"))]))
        result = subprocess.run([str(ROOT / "bin/framex-agents"), "--db", str(self.path),
                                 "ask", "Say hello", "--workspace", str(self.workspace), "--fixture", str(script)],
                                cwd=self.root, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Launched", result.stdout)

    def test_native_receipts_survive_report_failure(self):
        task = self.create([first(finish())])
        with patch("framex_agents.runtime.Client", side_effect=RuntimeError("inspection unavailable")):
            result = self.run_task(task)
        self.assertEqual(result["status"], "report_failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE task=? AND kind='native_receipts'", (task,)).fetchone())

    def test_invalid_provider_json_preserves_response_and_usage(self):
        from framex.tools import ToolResponseError
        from framex_agents.providers import JsonProvider
        config = ModelConfig("ollama", "local", "http://127.0.0.1:11434").snapshot()
        raw = {"prompt_eval_count": 4, "eval_count": 5, "message": {"content": "invalid json"}}
        with patch("framex_agents.providers.model_live", side_effect=ToolResponseError("bad json", raw)):
            reply = JsonProvider(config).complete("system", "request")
        self.assertEqual(reply.evidence, raw)
        self.assertEqual(reply.tokens, 9)
        self.assertEqual(normalize(reply.proposal)["kind"], "invalid")

    def test_contract_validation_and_provider_usage(self):
        self.assertEqual(normalize_contract(first(finish(), ["../escape"]))["kind"], "invalid")
        self.assertEqual(normalize({"kind": "finish", "text": "ok", "rules": "anything"})["kind"], "invalid")
        self.assertIsNone(token_usage({"usage": {}}, "openai"))
        self.assertEqual(token_usage({"usage": {"prompt_tokens": 3, "completion_tokens": 4}}, "openai"), 7)
        with patch.dict(os.environ, {"FRAMEX_MODEL": "test", "FRAMEX_MODEL_ENDPOINT": "https://host/path?key=secret"}):
            with self.assertRaises(ValueError):
                ModelConfig.environment()

    def test_catalog_stat_reads_metadata_without_opening_content(self):
        payload = b"\xff\x00" * 200000
        (self.workspace / "large.bin").write_bytes(payload)
        task = self.create([first({"kind": "stat", "path": "large.bin"}), finish("Metadata inspected")])
        self.assertEqual(self.run_task(task)["status"], "completed")
        reply = json.loads(self.calls(task, "_praxis_stat")[0]["reply"])
        self.assertEqual(reply["output"], {"path": "large.bin", "type": "file", "bytes": len(payload)})
        self.assertEqual(self.calls(task, "_praxis_read"), [])
        # The adapter also works when opening any file content is prohibited.
        with patch("pathlib.Path.open", side_effect=AssertionError("content opened")):
            output, _ = execute("_praxis_stat", {"path": "large.bin"}, self.workspace)
        self.assertEqual(output["bytes"], len(payload))
        (self.workspace / "outside").symlink_to(self.root / "state.sqlite")
        with self.assertRaisesRegex(ValueError, "outside workspace"):
            execute("_praxis_stat", {"path": "outside"}, self.workspace)

    def test_catalog_discovery_never_grants_write_and_reserve_is_native(self):
        task = self.create([first({"kind": "list", "path": "."}),
                            {"kind": "stat", "path": "notes.txt"},
                            {"kind": "blocked", "text": "No work budget remains"}], steps=3)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        contexts = [json.loads(row[0])["content"] for row in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]
        self.assertIn("write", [item["name"] for item in contexts[0]["tools"]["actions"]])
        self.assertNotIn("write", contexts[0]["policy"]["available_action_kinds"])
        self.assertIn("write", contexts[0]["policy"]["unavailable_action_kinds"])
        self.assertEqual(set(contexts[1]["policy"]["available_action_kinds"]), {"finish", "ask", "blocked"})
        self.assertEqual(self.calls(task, "_praxis_stat"), [])
        source = self.db.execute("SELECT source FROM tasks WHERE id=?", (task,)).fetchone()[0]
        source += '\nunknownEffect:Action[name -> "unsafe"; effect -> "unrecognized"; scope -> "workspace"; capability -> "workspace.read"; work -> true].\n'
        source += 'unknownCapability:Action[name -> "ungranted"; effect -> "read"; scope -> "workspace"; capability -> "missing"; work -> true].\n'
        with Client(BINARY) as client:
            client.load(source)
            for name in ("unknownEffect", "unknownCapability"):
                answer = client.query(name + "[allowed -> ?Allowed]")
                self.assertEqual(answer["bindings"], [{"Allowed": "false"}])

    def test_malformed_host_arguments_cannot_reach_adapter(self):
        task = self.create([first(finish())], allow_write=True)
        request = {"id": 1, "call": "badWrite", "tool": "_praxis_write",
                   "parameters": {"path": "bad.txt", "text": {"code": "do something"}}}
        with patch("framex_agents.runtime.execute") as adapter:
            reply = handle(self.db, task, request)
            adapter.assert_not_called()
        self.assertFalse(reply["ok"])
        self.assertFalse((self.workspace / "bad.txt").exists())

    def test_invalid_adapter_result_preserves_uncertain_intention(self):
        task = self.create([first(finish())], allow_write=True)
        request = {"id": 1, "call": "invalidOutput", "tool": "_praxis_write",
                   "parameters": {"path": "new.txt", "text": "valid input"}}
        with patch("framex_agents.runtime.execute", return_value=({"path": "new.txt", "sha256": 123}, {})):
            with self.assertRaisesRegex(ValueError, "output field"):
                handle(self.db, task, request)
        with patch("framex_agents.runtime.execute") as adapter:
            with self.assertRaisesRegex(ValueError, "uncertain"):
                handle(self.db, task, request)
            adapter.assert_not_called()

    def test_exact_context_precedes_http_and_preserves_user_corrections(self):
        parent = self.create([first({"kind": "ask", "text": "Which file may I use?"})])
        self.run_task(parent)
        (self.workspace / "private-memory.txt").write_text("PRIVATE_MEMORY_SENTINEL")
        raw_marker = "PROVIDER_RAW_ONLY:" + "x" * 16000
        observed_snapshots = []
        def observe(request):
            connection = database(self.path)
            try:
                row = connection.execute("SELECT payload FROM events WHERE kind='model_context' ORDER BY seq DESC LIMIT 1").fetchone()
                observed_snapshots.append(json.loads(row[0]))
            finally:
                connection.close()
        received = self.serve([first({"kind": "read", "path": "notes.txt"}), finish("Read the requested notes")],
                              provider_metadata=raw_marker, on_request=observe)
        correction = "Correction: use only notes.txt; do not use other project files or memories."
        task = create_assistant(self.db, correction, BINARY, self.workspace, parent=parent)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(received), 2)
        from framex_agents.context import encode
        import hashlib
        for request, snapshot in zip(received, observed_snapshots):
            content = json.loads(request["messages"][1]["content"])
            self.assertEqual(snapshot["content"], content)
            self.assertEqual(snapshot["sha256"], hashlib.sha256(encode(content).encode()).hexdigest())
            self.assertEqual(content["request"], correction)
            self.assertIn("Which file may I use?", encode(content["conversation"]))
            self.assertNotIn("PRIVATE_MEMORY_SENTINEL", encode(content))
            self.assertNotIn("PROVIDER_RAW_ONLY", encode(content))
        second = observed_snapshots[1]["content"]
        self.assertIn("Original research notes", encode(second["observations"]))
        raw = json.loads(self.calls(task, "_praxis_plan")[0]["reply"])
        self.assertEqual(raw["evidence"]["response"]["diagnostic"], raw_marker)
        self.assertNotIn("usageKnown", raw["evidence"]["proposal"]["action"])
        self.assertIn("prior proposal body", encode(second["sources"]))
        # This measures only serialized context bytes for this constructed case.
        self.assertLess(len(encode(second).encode()), len(encode(raw).encode()))

    def test_failed_audit_reasons_are_in_next_model_context(self):
        task = self.create([first(finish("Done"), ["missing.txt"]),
                            {"kind": "blocked", "text": "The required file is missing"}])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        context = json.loads(self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq DESC LIMIT 1", (task,)).fetchone()[0])
        observation = context["content"]["observations"][0]
        self.assertEqual(observation["artifact_checks"][0]["path"], "missing.txt")
        self.assertIn("not created", observation["artifact_checks"][0]["reason"])

    def test_context_limit_stops_without_losing_originals_or_calling_provider(self):
        for number in range(3):
            (self.workspace / f"large{number}.txt").write_text("x" * 180000)
        task = self.create([first({"kind": "read", "path": "large0.txt"}),
                            {"kind": "read", "path": "large1.txt"},
                            {"kind": "read", "path": "large2.txt"}, finish("Should not be consumed")])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        last_plan = json.loads(self.calls(task, "_praxis_plan")[-1]["reply"])
        self.assertEqual(last_plan["evidence"]["mode"], "context bound; no model call")
        self.assertFalse(last_plan["evidence"]["context"]["within_limit"])
        for record in self.calls(task, "_praxis_read"):
            self.assertEqual(len(json.loads(record["reply"])["output"]["text"]), 180000)
        context = json.loads(self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq DESC LIMIT 1", (task,)).fetchone()[0])
        self.assertIsNone(context["content"])
        self.assertGreater(context["utf8_bytes"], 524288)
        self.assertTrue(context["sources"]["calls"])

    def test_v02_task_resumes_with_original_source_and_context_contract(self):
        legacy = json.loads((ROOT / "tests/fixtures/assistant-v02.json").read_text())
        task = create(self.db, "Create old.txt", legacy["source"], BINARY, self.workspace,
                      legacy["allowed"], assistant=legacy["config"])
        self.assertNotEqual(run(self.db, self.path, task, BINARY, max_actions=3)["exit_code"], 0)
        before = self.calls(task)
        timestamp = (self.workspace / "old.txt").stat().st_mtime_ns
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(timestamp, (self.workspace / "old.txt").stat().st_mtime_ns)
        self.assertEqual(self.calls(task)[:len(before)], before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE task=? AND kind='model_context'", (task,)).fetchone()[0], 0)
        self.assertEqual(self.run_task(task)["status"], "completed")

    def test_tool_manifest_is_pinned_and_discovery_is_read_only(self):
        manifest = catalog.manifest()
        manifest["actions"][0]["effect"] = "external-send"
        with self.assertRaisesRegex(ValueError, "manifest"):
            catalog.validate_pinned(manifest)
        path = self.root / "never-created.sqlite"
        result = subprocess.run([str(ROOT / "bin/framex-agents"), "--db", str(path), "tools"],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(json.loads(result.stdout)["version"], catalog.VERSION)
        self.assertFalse(path.exists())

    def test_memory_reaches_real_http_context_after_native_admission(self):
        from framex_agents import memory
        memory.initialize(self.db, "personal", {"style": "single"}, BINARY)
        proposal = {"contract": {"mode": "memory", "keys": ["style"]},
                    "action": {"kind": "remember", "key": "style", "value": "concise", "quote": "I prefer concise answers"}}
        received = self.serve([proposal, finish("Preference recorded")])
        task = create_assistant(self.db, "Remember: I prefer concise answers", BINARY, self.workspace,
                                memory_profile="personal", allow_memory_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(received), 2)
        before = json.loads(received[0]["messages"][1]["content"])
        after = json.loads(received[1]["messages"][1]["content"])
        self.assertEqual(before["memory"]["states"]["style"], "unknown")
        self.assertEqual(after["memory"]["claims"][0]["value"], "concise")
        self.assertEqual(after["memory"]["claims"][0]["quote"], "I prefer concise answers")
        self.assertTrue(after["sources"]["memory_snapshot"]["sha256"])

    def test_memory_withdrawn_during_http_call_blocks_the_proposed_effect(self):
        from framex_agents import memory
        memory.initialize(self.db, "personal", {"style": "single"}, BINARY)
        proposal = {"contract": {"mode": "memory", "keys": ["style"]},
                    "action": {"kind": "remember", "key": "style", "value": "brief", "quote": "brief"}}
        seed = create_assistant(self.db, "Remember brief", BINARY, self.workspace,
                                memory_profile="personal", allow_memory_write=True, fixture=[proposal, finish()])
        self.assertEqual(self.run_task(seed)["status"], "completed")
        source = self.db.execute("SELECT id FROM memory_sources WHERE task=?", (seed,)).fetchone()[0]
        def revoke(_request):
            connection = database(self.path)
            try:
                memory.forget(connection, "personal", source, "Withdrawal during a provider response", BINARY)
            finally:
                connection.close()
        received = self.serve([first({"kind": "write", "path": "out.txt", "text": "No stale action"}, ["out.txt"])], on_request=revoke)
        task = create_assistant(self.db, "Write out.txt using my style", BINARY, self.workspace,
                                memory_profile="personal", allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse((self.workspace / "out.txt").exists())
        self.assertEqual(len(received), 1)
        reply = json.loads(self.calls(task, "_praxis_write")[0]["reply"])
        self.assertFalse(reply["ok"])
        self.assertIn("memory changed", reply["error"])

    def test_selected_skill_guidance_reaches_http_only_after_native_permission(self):
        from framex_agents import skills
        directory = ROOT / "skills/file-inspection"
        skills.register(self.db, directory)
        skills.activate(self.db, "file-inspection", "1.0.0")
        guide = (directory / "GUIDE.md").read_text()
        received = self.serve([first({"kind": "use_skill", "skill": "file-inspection"}),
                               {"kind": "stat", "path": "notes.txt"}, finish()])
        task = create_assistant(self.db, "Inspect notes.txt metadata", BINARY, self.workspace,
                                skill_names=["file-inspection"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        contexts = [json.loads(request["messages"][1]["content"]) for request in received]
        self.assertEqual(contexts[0]["skills"]["selected"], [])
        self.assertNotIn(guide, received[0]["messages"][1]["content"])
        self.assertEqual(contexts[1]["skills"]["selected"][0]["instructions"], guide)
        self.assertEqual(contexts[1]["skills"]["catalog"][0]["missing_capabilities"], [])
        self.assertTrue(contexts[1]["sources"]["skills"]["program_sha256"])


if __name__ == "__main__":
    unittest.main()
