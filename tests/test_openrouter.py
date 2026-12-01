"""OpenRouter wire contract against a local HTTP model and the real native loop."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import openrouter
from framex_agents.assistant import create_assistant
from framex_agents.providers import ModelConfig, JsonProvider

KEY = "synthetic-openrouter-test-key"
BINARY = ROOT / ".venv/bin/framex"


def envelope(value=None, *, calls=None, finish=None, usage=True, **extra):
    message = {"role": "assistant", "content": json.dumps(value) if calls is None else None}
    if calls is not None:
        message["tool_calls"] = calls
    message.update(extra)
    return {"id": "gen-fixture", "choices": [{"index": 0, "finish_reason": finish or ("stop" if calls is None else "tool_calls"),
                                              "message": message}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "cost": 0} if usage else None}


def call(identity, name, **args):
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class OpenRouterTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def test_native_diagnostics_are_in_the_actual_openrouter_wire_context(self):
        received, prepared = self.serve([
            envelope({"inputs": ["notes.txt"], "outputs": ["out.json"]}),
            envelope(calls=[call("read", "read", path="notes.txt")]),
            envelope(calls=[call("ask", "respond_question", question="May I create out.json?")])])
        task = self.task(diagnostics=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertTrue(all(prepared))
        context = json.loads(received[-1]["messages"][-1]["content"])
        checks = context["policy"]["diagnostics"]["checks"]
        self.assertIn("creation_permission", {check["code"] for check in checks})
        self.assertNotIn("inputs", {check["code"] for check in checks})
        self.assertFalse(self.calls(task, "_praxis_write"))

    def serve(self, replies, *, http_status=200):
        received, prepared = [], []
        path = self.path

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                assert self.headers["Authorization"] == "Bearer " + KEY
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                index = len(received)
                received.append(body)
                with closing(sqlite3.connect(path)) as db:
                    saved = [json.loads(row[0]) for row in db.execute("SELECT payload FROM events WHERE kind='model_request'")]
                prepared.append(any(row.get("wire_payload") == body for row in saved))
                reply = replies[index] if index < len(replies) else envelope(calls=[call("end", "respond_blocker", blocker="Fixture exhausted.")])
                data = json.dumps(reply).encode()
                self.send_response(http_status[index] if isinstance(http_status, list) and index < len(http_status)
                                   else http_status if isinstance(http_status, int) else 200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))
        env = patch.dict(os.environ, {"OPENROUTER_TEST_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        self.config = ModelConfig("openai", "fixture/model", f"http://127.0.0.1:{server.server_port}/api/v1/chat/completions",
                                  key_env="OPENROUTER_TEST_KEY", adapter_version=openrouter.ADAPTER,
                                  timeout_seconds=10, max_output_tokens=512).snapshot()
        return received, prepared

    def task(self, **kwargs):
        return create_assistant(self.db, "Read notes.txt and save out.json", BINARY, self.workspace,
                                provider_config=self.config, **kwargs)

    def test_native_execution_pinned_wire_reasoning_and_historical_receipts(self):
        reason = [{"type": "reasoning.encrypted", "data": "opaque-fixture", "id": "reason-1"}]
        received, prepared = self.serve([
            envelope({"inputs": ["notes.txt"], "outputs": ["out.json"]}),
            envelope(calls=[call("read1", "read", path="notes.txt")], reasoning_details=reason),
            envelope(calls=[call("write2", "write_json", path="out.json", value={"unknown": None})]),
            envelope(calls=[call("answer3", "respond_answer", answer="Saved out.json.")])])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertTrue(all(prepared))
        self.assertEqual(len(received), 4)
        self.assertNotIn("parallel_tool_calls", received[1])
        self.assertEqual(received[1]["tool_choice"], "required")
        self.assertEqual(received[2]["messages"][2]["reasoning_details"], reason)
        output = next(m for m in received[2]["messages"] if m["role"] == "tool")
        self.assertEqual(output["tool_call_id"], "read1")
        self.assertIn("Original research notes", output["content"])
        self.assertEqual(json.loads((self.workspace / "out.json").read_text()), {"unknown": None})
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1)
        self.assertNotIn(KEY, str(self.calls(task)))
        self.run_task(task)
        self.assertEqual(len(received), 4)

    def test_multiple_calls_never_dispatch_and_have_error_receipts(self):
        received, _ = self.serve([envelope({"inputs": [], "outputs": []}), envelope(calls=[
            call("one", "read", path="notes.txt"), call("two", "write_json", path="out.json", value={})]),
            envelope(calls=[call("three", "respond_question", question="Which output?")])])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertFalse(self.calls(task, "_praxis_read"))
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertEqual([m["tool_call_id"] for m in received[2]["messages"] if m["role"] == "tool"], ["one", "two"])

    def test_incomplete_or_reused_call_has_no_effect(self):
        self.serve([envelope({"inputs": [], "outputs": []}), envelope(calls=[call("same", "read", path="notes.txt")]),
            envelope(calls=[call("same", "write_json", path="out.json", value={})]),
            envelope(calls=[call("length", "write_json", path="out.json", value={})], finish="length"),
            envelope(calls=[call("stop", "respond_blocker", blocker="Cannot continue.")])])
        task = self.task(allow_write=True)
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_unknown_usage_stops_before_effect(self):
        self.serve([envelope({"inputs": [], "outputs": []}), envelope(calls=[call("write", "write_json", path="out.json", value={})], usage=False)])
        task = self.task(allow_write=True, token_limit=100)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_permission_is_native_and_not_a_provider_grant(self):
        (self.workspace / "out.json").write_text("prior")
        received, _ = self.serve([envelope({"inputs": ["notes.txt"], "outputs": ["out.json"]})])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertEqual(len(received), 1)
        self.assertEqual((self.workspace / "out.json").read_text(), "prior")

    def test_credential_echo_is_withheld(self):
        self.serve([envelope({"secret": KEY})])
        result = JsonProvider(self.config).complete("Return JSON", "{}")
        self.assertEqual(result.response_status, "credential_echo")
        self.assertNotIn(KEY, str(result))

    def test_ambiguous_arguments_and_plain_text_are_rejected(self):
        bad = call("bad", "read", path="notes.txt")
        bad["function"]["arguments"] = '{"path":"notes.txt","path":"secret"}'
        self.assertIsNotNone(openrouter.decode(envelope(calls=[bad]), native=True)[1])
        self.assertIsNotNone(openrouter.decode(envelope("Finished!"), native=True)[1])

    def test_received_http_failure_stops_without_fencing_or_claiming_zero_usage(self):
        self.serve([{"error": "do not persist an HTTP error body or a credential: " + KEY}], http_status=404)
        task = self.task(allow_write=True, token_limit=1000)
        result = self.run_task(task)
        self.assertEqual(result["status"], "usage_unknown", result)
        calls = self.calls(task, "_praxis_plan")
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(calls[0]["reply"])
        reply = json.loads(calls[0]["reply"])
        self.assertEqual(reply["evidence"]["response"]["http_error"]["status"], 404)
        self.assertIsNone(reply["evidence"]["usage_tokens"])
        self.assertNotIn(KEY, calls[0]["reply"])
        self.assertFalse(self.calls(task, "_praxis_write"))

    def journal(self, task):
        return " ".join(row[0] for row in self.db.execute("SELECT payload FROM events WHERE task=?", (task,)))

    def assert_account_stop(self, task, result, received, text):
        self.assertEqual(result["status"], "execution_failed", result)
        self.assertEqual(len(received), 1)
        plans = self.calls(task, "_praxis_plan")
        self.assertEqual(len(plans), 1)
        self.assertIsNotNone(plans[0]["reply"])
        reply = json.loads(plans[0]["reply"])
        self.assertFalse(reply["ok"])
        self.assertIn(text, reply["error"])
        self.assertIsNone(reply["evidence"]["usage_tokens"])
        self.assertEqual(reply["evidence"]["response_status"], "account_error")
        self.assertIn(text, result["stderr"])
        self.assertFalse(self.calls(task, "_praxis_feedback"))
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertNotIn(KEY, str(self.calls(task)) + self.journal(task) + result["stderr"])
        return reply["evidence"]["account_error"]

    def test_payment_required_ends_the_task_after_one_call(self):
        received, _ = self.serve([{"error": {"code": 402, "message": "Insufficient credits for " + KEY}}], http_status=402)
        task = self.task(allow_write=True)
        result = self.run_task(task)
        error = self.assert_account_stop(task, result, received, "provider request failed: HTTP 402 payment_required")
        self.assertEqual(error, {"status": 402, "category": "payment_required"})
        # The failed receipt is definite, not an uncertain intention: a rerun replays it without a new call.
        self.assertEqual(self.run_task(task)["status"], "execution_failed")
        self.assertEqual(len(received), 1)

    def test_authentication_failure_ends_the_task_after_one_call(self):
        received, _ = self.serve([{"error": {"type": "invalid_request_error", "code": "invalid_api_key", "message": KEY}}],
                                 http_status=401)
        task = self.task(allow_write=True, token_limit=1000)
        result = self.run_task(task)
        error = self.assert_account_stop(task, result, received, "HTTP 401 authentication_required")
        self.assertEqual(error, {"status": 401, "category": "authentication_required",
                                 "type": "invalid_request_error", "code": "invalid_api_key"})
        self.assertIn("(type invalid_request_error, code invalid_api_key)", result["stderr"])

    def test_plain_rate_limit_keeps_todays_feedback_path(self):
        received, _ = self.serve([{"error": {"type": "rate_limit_exceeded", "message": KEY}}], http_status=429)
        task = self.task(allow_write=True, token_limit=1000)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")
        self.assertEqual(len(received), 1)
        reply = json.loads(self.calls(task, "_praxis_plan")[0]["reply"])
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["evidence"]["response"]["http_error"], {"status": 429, "category": "rate_limited"})
        # Without a token limit the received failure is fed back and the model is asked again.
        received.clear()
        task = self.task(allow_write=True, steps=3)
        self.run_task(task)
        self.assertGreater(len(received), 1)
        self.assertTrue(self.calls(task, "_praxis_feedback"))

    def test_account_error_in_the_middle_of_a_task_ends_it_at_once(self):
        received, _ = self.serve([envelope({"inputs": ["notes.txt"], "outputs": ["out.json"]}),
                                  envelope(calls=[call("read1", "read", path="notes.txt")]),
                                  {"error": {"code": 402, "message": "Insufficient credits"}}], http_status=[200, 200, 402])
        task = self.task(allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "execution_failed", result)
        self.assertEqual(len(received), 3)
        plans = [json.loads(c["reply"]) for c in self.calls(task, "_praxis_plan")]
        self.assertEqual([p["ok"] for p in plans], [True, True, False])
        self.assertEqual(plans[-1]["evidence"]["account_error"], {"status": 402, "category": "payment_required"})
        read = self.calls(task, "_praxis_read")
        self.assertEqual(len(read), 1)
        self.assertTrue(json.loads(read[0]["reply"])["ok"])
        self.assertFalse(self.calls(task, "_praxis_feedback"))
        self.assertFalse(self.db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone())
        self.assertIn("HTTP 402 payment_required", result["stderr"])

    def test_account_error_in_a_delegated_review_is_definite_and_ends_the_task(self):
        received, _ = self.serve([envelope({"inputs": ["notes.txt"], "outputs": []}),
                                  envelope(calls=[call("read1", "read", path="notes.txt")]),
                                  envelope(calls=[call("rev2", "delegate", path="notes.txt", question="What is missing?")]),
                                  {"error": {"code": "insufficient_quota", "type": KEY + "x", "message": KEY}}],
                                 http_status=[200, 200, 200, 429])
        task = self.task(allow_delegation=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "execution_failed", result)
        self.assertEqual(len(received), 4)
        self.assertFalse(self.db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone())
        delegated = self.calls(task, "_praxis_delegate")
        self.assertEqual(len(delegated), 1)
        reply = json.loads(delegated[0]["reply"])
        self.assertFalse(reply["ok"])
        error = {"status": 429, "category": "insufficient_quota", "code": "insufficient_quota"}
        self.assertEqual(reply["evidence"]["account_error"], error)
        self.assertIsNone(reply["evidence"]["usage_tokens"])
        # The next plan is refused from the recorded receipt, without a model call.
        last = json.loads(self.calls(task, "_praxis_plan")[-1]["reply"])
        self.assertFalse(last["ok"])
        self.assertEqual(last["evidence"]["account_error"], error)
        child = self.db.execute("SELECT state, response FROM delegation_children WHERE task=?", (task,)).fetchone()
        self.assertEqual(child[0], "invalid")
        self.assertEqual(json.loads(child[1]), {"account_error": error})
        self.assertIn("provider request failed: HTTP 429 insufficient_quota (code insufficient_quota)", result["stderr"])
        self.assertNotIn(KEY, str(self.calls(task)) + self.journal(task) + result["stderr"])
        # A rerun replays the definite receipts without a network call.
        self.assertEqual(self.run_task(task)["status"], "execution_failed")
        self.assertEqual(len(received), 4)

    def test_cli_says_why_an_account_error_ended_the_task(self):
        received, _ = self.serve([{"error": {"code": 402, "message": "Insufficient credits"}}], http_status=402)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FRAMEX_MODEL", "PRAXIS_MODEL"))}
        env.update(FRAMEX_MODEL_PROVIDER="openai", FRAMEX_MODEL="fixture/model", FRAMEX_MODEL_ENDPOINT=self.config["endpoint"],
                   FRAMEX_MODEL_KEY_ENV="OPENROUTER_TEST_KEY", PRAXIS_MODEL_ADAPTER=openrouter.ADAPTER,
                   PRAXIS_MODEL_TIMEOUT="10", PRAXIS_MODEL_OUTPUT_TOKENS="512",
                   PYTHONPATH=str(ROOT / "src"))
        done = subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY),
                               "ask", "Read notes.txt", "--workspace", str(self.workspace)],
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("execution_failed", done.stdout)
        self.assertIn("provider request failed: HTTP 402 payment_required", done.stderr)
        self.assertNotIn(KEY, done.stdout + done.stderr)
        self.assertEqual(len(received), 1)


if __name__ == "__main__":
    unittest.main()
