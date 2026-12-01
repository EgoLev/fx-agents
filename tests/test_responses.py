"""Responses transport against a real local HTTP fixture and the native engine."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "evaluation")]
import test_assistant as old
from framex_agents import catalog, cooperation, dialogue, profiles, responses, tool_dialogue
from framex_agents.assistant import create_assistant
from framex_agents.providers import JsonProvider, ModelConfig
from framex_agents.runtime import run
from worker import model_only

BINARY = ROOT / ".venv/bin/framex"
KEY = "synthetic-responses-fixture-credential"


def function(call_id, name, **arguments):
    return {"type": "function_call", "id": "fc_" + call_id, "call_id": call_id,
            "name": name, "arguments": json.dumps(arguments), "status": "completed"}


def text(value):
    return {"type": "message", "id": "msg_fixture", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": json.dumps(value), "annotations": []}]}


def envelope(*items, **extra):
    return {"id": "resp_fixture", "status": "completed", "output": list(items),
            "usage": {"input_tokens": 7, "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 2}}, **extra}


def contract(inputs=(), outputs=()):
    return envelope(text({"inputs": list(inputs), "outputs": list(outputs)}))


class ResponsesTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def serve(self, replies, *, delay_at=None, http_error=None):
        received, prepared, authorized = [], [], []
        db_path = self.path

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                index = len(received)
                received.append(body)
                authorized.append(self.headers.get("Authorization") == "Bearer " + KEY)
                with closing(sqlite3.connect(db_path)) as db:
                    saved = [json.loads(row[0]) for row in db.execute("SELECT payload FROM events WHERE kind='model_request'")]
                prepared.append(any(row.get("wire_payload") == body for row in saved))
                if (body.get("text", {}).get("format", {}).get("type") == "json_object"
                        and not any("json" in str(item.get("content", "")).lower() for item in body["input"])):
                    self.send_response(400)
                    self.end_headers()
                    return
                if index == delay_at:
                    time.sleep(1.5)
                response = replies[index] if index < len(replies) else envelope(function(
                    "exhausted_" + str(index), "respond_blocker", blocker="Fixture exhausted."))
                data = json.dumps(response).encode()
                self.send_response(http_error or 200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the worker ended at its deadline (delay_at) before the late reply

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.addCleanup(close)
        env = patch.dict(os.environ, {"PRAXIS_RESPONSES_TEST_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        self.config = ModelConfig("openai", "authored-responses-fixture", f"http://127.0.0.1:{server.server_port}/v1/responses",
            key_env="PRAXIS_RESPONSES_TEST_KEY", effort="medium", adapter_version=responses.ADAPTER,
            timeout_seconds=1 if delay_at is not None else 10, max_output_tokens=512).snapshot()
        return received, prepared, authorized

    def task(self, **kwargs):
        return create_assistant(self.db, "Read notes.txt and save out.json", BINARY, self.workspace,
                                provider_config=self.config, **kwargs)

    def test_native_reads_writes_audits_and_replays_real_call_ids_and_reasoning(self):
        reason = {"type": "reasoning", "id": "rs_fixture", "summary": [], "encrypted_content": "opaque-fixture"}
        read = function("read_1", "read", path="notes.txt")
        received, prepared, auth = self.serve([contract(["notes.txt"], ["out.json"]), envelope(reason, read),
            envelope(function("write_2", "write_json", path="out.json", value={"read": True, "unknown": None})),
            envelope(function("answer_3", "respond_answer", answer="Saved out.json."))])
        task = self.task(allow_write=True)
        # Stop after real read completion; reconstruct the next wire request from SQLite.
        run(self.db, self.path, task, BINARY, max_actions=4)
        self.assertEqual(len(received), 2)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(all(prepared) and all(auth))
        self.assertEqual(len(received), 4)
        self.assertEqual(received[0]["text"]["format"]["type"], "json_object")
        self.assertNotIn("tools", received[0])
        self.assertEqual(received[1]["tool_choice"], "required")
        self.assertFalse(received[1]["parallel_tool_calls"])
        self.assertNotIn("write_json", [tool["name"] for tool in received[1]["tools"]])
        self.assertIn("write_json", [tool["name"] for tool in received[2]["tools"]])
        self.assertIn(reason, received[2]["input"])
        self.assertIn(read, received[2]["input"])
        reply = next(item for item in received[2]["input"] if item.get("type") == "function_call_output")
        self.assertEqual(reply["call_id"], "read_1")
        self.assertIn("Original research notes", reply["output"])
        self.assertNotIn("_praxis_outputs", reply["output"])
        self.assertIn("_praxis_verify", json.dumps(received[-1]))
        self.assertEqual(json.loads((self.workspace / "out.json").read_text()), {"read": True, "unknown": None})
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1)
        self.assertNotIn(KEY, "".join(row[0] for row in self.db.execute("SELECT payload FROM events")))
        self.assertNotIn(KEY, str(self.calls(task)))
        before = self.calls(task)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.calls(task), before)
        self.assertEqual(len(received), 4)

    def test_permission_question_needs_only_contract_model_call(self):
        (self.workspace / "out.json").write_text('{"prior":1}')
        received, _, _ = self.serve([contract(["notes.txt"], ["out.json"])])
        task = self.task(allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("out.json", result["answer"])
        self.assertEqual(len(received), 1)
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertEqual((self.workspace / "out.json").read_text(), '{"prior":1}')

    def test_answer_only_contract_meets_json_mode_input_requirement(self):
        received, prepared, _ = self.serve([contract(["notes.txt"]),
            envelope(function("read", "read", path="notes.txt")),
            envelope(function("answer", "respond_answer", answer="The file contains original research notes."))])
        task = create_assistant(self.db, "Read notes.txt and summarize its content in your answer.",
            BINARY, self.workspace, provider_config=self.config)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(received[0]["input"][0], {"role": "developer", "content": "Return one JSON object."})
        self.assertTrue(all(prepared))
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_multiple_calls_rejected_with_corresponding_results_and_no_effect(self):
        received, _, _ = self.serve([contract(), envelope(function("a", "read", path="notes.txt"),
            function("b", "write_json", path="out.json", value={})),
            envelope(function("c", "respond_question", question="Which output should I prepare?"))])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertFalse(self.calls(task, "_praxis_read"))
        self.assertFalse(self.calls(task, "_praxis_write"))
        outputs = [item for item in received[-1]["input"] if item.get("type") == "function_call_output"]
        self.assertEqual([item["call_id"] for item in outputs], ["a", "b"])
        self.assertTrue(all("exactly one" in item["output"] for item in outputs))

    def test_unread_inputs_and_missing_write_permission_still_gate_model_calls(self):
        received, _, _ = self.serve([contract(["notes.txt"], ["out.json"]),
            envelope(function("a", "write_json", path="out.json", value={})),
            envelope(function("b", "read", path="notes.txt")),
            envelope(function("c", "write_json", path="out.json", value={})),
            envelope(function("d", "respond_blocker", blocker="Writing requires permission."))])
        task = self.task()
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(len(self.calls(task, "_praxis_read")), 1)
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 2)
        self.assertTrue(all("write_json" not in [tool["name"] for tool in req.get("tools", [])] for req in received))

    def test_unknown_usage_stops_before_effect(self):
        self.serve([contract(), envelope(function("a", "write_json", path="out.json", value={}), usage=None)])
        task = self.task(allow_write=True, token_limit=100)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_incomplete_call_is_not_executed(self):
        self.serve([contract(), envelope(function("a", "write_json", path="out.json", value={}),
            status="incomplete", incomplete_details={"reason": "max_output_tokens"}),
            envelope(function("b", "respond_blocker", blocker="Output budget exhausted."))])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_reused_call_id_is_not_executed(self):
        self.serve([contract(), envelope(function("same", "read", path="notes.txt")),
            envelope(function("same", "write_json", path="out.json", value={})),
            envelope(function("last", "respond_question", question="Should I stop?"))])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_timeout_preserves_uncertain_intent_without_retry(self):
        received, _, _ = self.serve([contract()], delay_at=0)
        task = self.task()
        self.run_task(task)
        pending = [c for c in self.calls(task) if c["reply"] is None]
        self.assertEqual(len(pending), 1)
        self.assertEqual(len(received), 1)
        with self.assertRaisesRegex(ValueError, "uncertain action"):
            self.run_task(task)
        self.assertEqual(len(received), 1)
        self.assertEqual([c for c in self.calls(task) if c["reply"] is None], pending)

    def journal(self, task):
        return " ".join(row[0] for row in self.db.execute("SELECT payload FROM events WHERE task=?", (task,)))

    def account_stop(self, task, received, text):
        result = self.run_task(task)
        self.assertEqual(result["status"], "execution_failed", result)
        self.assertEqual(len(received), 1)
        plans = self.calls(task, "_praxis_plan")
        self.assertEqual(len(plans), 1)
        self.assertIsNotNone(plans[0]["reply"])
        reply = json.loads(plans[0]["reply"])
        self.assertFalse(reply["ok"])
        self.assertIn(text, reply["error"])
        self.assertIn(text, result["stderr"])
        self.assertIsNone(reply["evidence"]["usage_tokens"])
        self.assertFalse(any(c["reply"] is None for c in self.calls(task)))
        self.assertNotIn(KEY, str(self.calls(task)) + self.journal(task) + result["stderr"])
        return reply["evidence"]["account_error"]

    def test_authentication_failure_ends_the_task_and_does_not_echo_provider_error_body(self):
        received, _, _ = self.serve([{"message": KEY}], http_error=401)
        error = self.account_stop(self.task(), received, "provider request failed: HTTP 401 authentication_required")
        self.assertEqual(error, {"status": 401, "category": "authentication_required"})

    def test_insufficient_quota_ends_the_task_after_one_call(self):
        received, _, _ = self.serve([{"error": {"code": "insufficient_quota", "type": "insufficient_quota",
                                                "message": "You exceeded your current quota " + KEY}}], http_error=429)
        error = self.account_stop(self.task(token_limit=1000), received,
                                  "provider request failed: HTTP 429 insufficient_quota (type insufficient_quota, code insufficient_quota)")
        self.assertEqual(error, {"status": 429, "category": "insufficient_quota",
                                 "type": "insufficient_quota", "code": "insufficient_quota"})

    def test_plain_rate_limit_and_server_errors_keep_todays_uncertain_stop(self):
        for status, category in ((429, "rate_limited"), (503, "server_error")):
            with self.subTest(status=status):
                received, _, _ = self.serve([{"error": {"type": "rate_limit_exceeded", "message": KEY}}], http_error=status)
                task = self.task()
                result = self.run_task(task)
                self.assertEqual(result["status"], "execution_failed")
                self.assertEqual(len(received), 1)
                self.assertTrue(any(c["reply"] is None for c in self.calls(task, "_praxis_plan")))
                self.assertIn(f"host stopped: provider request failed: HTTP {status} {category}", result["stderr"])
                self.assertNotIn("account", result["stderr"])
                self.assertNotIn(KEY, str(self.calls(task)) + self.journal(task) + result["stderr"])

    def test_credential_echo_withholds_whole_envelope(self):
        self.serve([envelope(text({"inputs": [], "outputs": [], "echo": KEY}))])
        task = self.task(token_limit=100)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")
        self.assertNotIn(KEY, str(self.calls(task)))
        self.assertIn("withheld", str(self.calls(task)))

    def test_baseline_uses_same_transport_and_real_receipts_without_native_audit(self):
        received, _, _ = self.serve([contract(["notes.txt"], ["out.json"]),
            envelope(function("a", "read", path="notes.txt")),
            envelope(function("b", "write_json", path="out.json", value={"seen": True})),
            envelope(function("c", "respond_answer", answer="Saved out.json."))])
        directory = self.root / "baseline"
        directory.mkdir()
        result = model_only({"workspace": str(self.workspace), "request": "Read notes.txt and save out.json",
            "allow_write": True, "steps": 8, "token_limit": 1000, "provider": self.config}, directory)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["usage"]["reported_tokens"], 40)
        self.assertIn("Original research notes", json.dumps(received[2]))
        self.assertNotIn("_praxis_audit", json.dumps(received))
        self.assertEqual(json.loads((self.workspace / "out.json").read_text()), {"seen": True})


class ContractTests(unittest.TestCase):
    def test_escaped_credential_echo_is_withheld_after_decoding(self):
        config = ModelConfig("openai", "fixture", "https://api.openai.com/v1/responses", effort="medium",
            adapter_version=responses.ADAPTER, timeout_seconds=10, max_output_tokens=512)
        for response in (envelope(text({"echo": KEY})), [KEY], KEY):
            raw = json.dumps(response).replace(KEY, "".join("\\u%04x" % ord(c) for c in KEY)).encode()
            with patch.dict(os.environ, {"OPENAI_API_KEY": KEY}), patch("framex.provider._exchange", return_value=raw):
                result = JsonProvider(config.snapshot()).complete("Return JSON", "fixture")
            self.assertEqual(result.response_status, "credential_echo")
            self.assertIsNone(result.tokens)
            self.assertNotIn(KEY, str(result))

    def test_request_limit_stops_before_network_dispatch(self):
        config = ModelConfig("openai", "fixture", "https://api.openai.com/v1/responses", effort="medium",
            adapter_version=responses.ADAPTER, timeout_seconds=10, max_output_tokens=512)
        with patch("framex.provider._exchange") as network:
            with self.assertRaisesRegex(ValueError, "request bound"):
                JsonProvider(config.snapshot()).complete("Return JSON", "x" * 524288)
            network.assert_not_called()

    def test_bad_argument_shapes_plain_prose_and_foreign_tool_types_do_not_become_actions(self):
        cases = [envelope(text("Finished")), envelope({"type": "web_search_call"}),
                 envelope(function("a", "read", kind="write", path="notes.txt"))]
        for arguments in ('{"path":"a","path":"b"}', '{"x":NaN}', '{"x":1e999}', '[]', 'null'):
            item = function("a", "read")
            item["arguments"] = arguments
            cases.append(envelope(item))
        for response in cases:
            with self.subTest(response=response):
                proposal, problem = responses.decode(response, native=True)
                self.assertIsNone(proposal)
                self.assertTrue(problem)

    def test_refusal_invalid_text_and_contract_tool_call_are_explicit_errors(self):
        for response in (envelope(function("a", "read", path="notes.txt")),
            envelope({"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "No"}]}),
            envelope({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "not JSON"}]})):
            self.assertTrue(responses.decode(response, native=False)[1])

    def test_uncertain_effects_and_preflight_are_never_replayed_as_results(self):
        for tool in ("_praxis_read", "_praxis_outputs"):
            calls = [{"name": "plan1", "request": json.dumps({"tool": "_praxis_plan", "parameters": {"number": 1}}),
                "reply": json.dumps({"output": {}, "evidence": {"wire_phase": "action", "response": envelope(function("a", "read", path="a"))}})},
                {"name": "pending", "request": json.dumps({"tool": tool, "parameters": {}}), "reply": None}]
            with self.assertRaisesRegex(ValueError, "uncertain"):
                responses.history(calls, {"observations": []})

    def test_adapter_pairing_endpoint_and_reasoning_options(self):
        base = {"provider": "openai", "model": "gpt-6-astra", "endpoint": "https://api.openai.com/v1/responses",
                "adapter_version": responses.ADAPTER, "effort": "medium", "timeout_seconds": 120, "max_output_tokens": 8192}
        self.assertEqual(dialogue.version(ModelConfig(**base).snapshot()), responses.VERSION)
        for changes in ({"provider": "ollama"}, {"endpoint": "http://example.com/v1/responses"},
                        {"endpoint": "https://api.openai.com/v1/chat/completions"}, {"effort": "none"},
                        {"thinking": False}, {"temperature": 0}, {"timeout_seconds": 601}):
            with self.assertRaises(ValueError):
                ModelConfig(**(base | changes))
        self.assertEqual(dialogue.version({"adapter_version": cooperation.ADAPTER}), cooperation.VERSION)
        self.assertEqual(dialogue.version({"adapter_version": "praxis-json-1"}), dialogue.LEGACY)

    def test_literal_key_loading_never_evaluates_or_loads_unrelated_values(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "keys.env"
            path.write_text("export OPENAI_API_KEY='literal-fixture-key' # comment\nUNRELATED=secret\n")
            profiles.activate("reference", path)
            self.assertEqual(os.environ["OPENAI_API_KEY"], "literal-fixture-key")
            self.assertNotIn("UNRELATED", os.environ)
            self.assertNotIn("literal-fixture-key", str(ModelConfig.environment().snapshot()))
            for content in ("OPENAI_API_KEY=$(touch marker)\n", "OPENAI_API_KEY=x\nOPENAI_API_KEY=y\n", "OPENAI_API_KEY='broken\n"):
                path.write_text(content)
                with self.assertRaises(ValueError):
                    profiles.load_key(path, "OPENAI_API_KEY")
            self.assertFalse((Path(directory) / "marker").exists())

    def test_profile_is_explicit_and_does_not_silently_select_paid_models(self):
        with patch.dict(os.environ, {"FRAMEX_MODEL_PROVIDER": "ollama", "FRAMEX_MODEL": "qwen3:8b"}, clear=True):
            profiles.activate(None)
            self.assertEqual(ModelConfig.environment().provider, "ollama")
            with self.assertRaises(ValueError):
                profiles.activate(None, "/unread/file")
            os.environ["OPENAI_API_KEY"] = KEY
            profiles.activate("reference")
            self.assertEqual(ModelConfig.environment().model, "gpt-6-astra")


if __name__ == "__main__":
    unittest.main(verbosity=2)
