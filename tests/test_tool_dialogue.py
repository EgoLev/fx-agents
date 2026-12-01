"""Native FrameX plus real loopback Ollama tool messages; no live-model claims."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import memory, tool_dialogue as td
from framex_agents.assistant import create_assistant
from framex_agents.providers import JsonProvider, ModelConfig
from framex_agents.runtime import digest, run

BINARY = ROOT / ".venv/bin/framex"


def call(name, **arguments):
    return {"function": {"name": name, "arguments": arguments}}


def message(*calls, content="", thinking="recorded model thought"):
    return {"role": "assistant", "content": content, "thinking": thinking, "tool_calls": list(calls)}


def contract(inputs=(), outputs=()):
    return {"role": "assistant", "content": json.dumps({"inputs": list(inputs), "outputs": list(outputs)})}


class ToolDialogueTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def serve(self, responses, *, unknown_at=None, delay_at=None):
        received, prepared = [], []
        db_path = self.path

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                index = len(received)
                received.append(body)
                with closing(sqlite3.connect(db_path)) as db:
                    saved = [json.loads(r[0]) for r in db.execute("SELECT payload FROM events WHERE kind='model_request'")]
                if "tools" in body:
                    prepared.append(any(e.get("wire_payload") == body for e in saved))
                if index == delay_at:
                    time.sleep(1.5)
                response = {"done": True, "message": responses[index] if index < len(responses) else message(call("respond_blocker", blocker="Fixture exhausted."))}
                if index != unknown_at:
                    response.update(prompt_eval_count=7, eval_count=3)
                data = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except BrokenPipeError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.addCleanup(close)
        self.config = ModelConfig("ollama", "authored-tools-fixture", f"http://127.0.0.1:{server.server_port}",
            adapter_version=td.ADAPTER, timeout_seconds=1 if delay_at is not None else 10,
            max_output_tokens=512, thinking=False, temperature=0).snapshot()
        return received, prepared

    def task(self, **kwargs):
        return create_assistant(self.db, "Read notes.txt and save out.json", BINARY, self.workspace,
                                provider_config=self.config, **kwargs)

    def test_http_conversation_has_actual_receipts_pinned_wire_and_replay(self):
        read = message(call("read", path="notes.txt"), content="I will inspect the notes.")
        received, prepared = self.serve([contract(["notes.txt"], ["out.json"]), read,
            message(call("write", path="out.json", text='{"read":true}')),
            message(call("respond_answer", answer="Saved out.json."))])
        task = self.task(allow_write=True)
        # All replies are known at this deliberate action boundary. The next run
        # reconstructs the conversation from SQLite, not an in-memory chat list.
        limited = run(self.db, self.path, task, BINARY, max_actions=3)
        self.assertNotEqual(limited["exit_code"], 0)
        self.assertEqual(len(received), 2)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertTrue(all(prepared))
        self.assertEqual(len(prepared), 3)
        self.assertIn("format", received[0])
        self.assertNotIn("format", received[1])
        self.assertNotIn("write", [t["function"]["name"] for t in received[1]["tools"]])
        self.assertIn("write", [t["function"]["name"] for t in received[2]["tools"]])
        self.assertIn(read, received[2]["messages"])
        result = next(m for m in received[2]["messages"] if m["role"] == "tool")
        self.assertEqual(result["tool_name"], "read")
        self.assertIn("Original research notes", result["content"])
        self.assertIn("_praxis_verify", json.dumps(received[-1]))
        self.assertEqual((self.workspace / "out.json").read_text(), '{"read":true}')
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1)
        before = self.calls(task)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.calls(task), before)
        self.assertEqual(len(received), 4)

    def test_multiple_calls_are_rejected_as_a_whole_and_reported_to_each(self):
        received, _ = self.serve([contract(), message(call("read", path="notes.txt"), call("write", path="out.json", text="{}")),
                                 message(call("respond_question", question="Which output do you want?"))])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertFalse(self.calls(task, "_praxis_read"))
        self.assertFalse(self.calls(task, "_praxis_write"))
        results = [m for m in received[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_name"] for m in results], ["read", "write"])
        self.assertTrue(all("exactly one function" in m["content"] for m in results))
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 1)

    def test_unoffered_proposal_cannot_bypass_native_input_gate(self):
        write = message(call("write", path="out.json", text="{}"))
        received, _ = self.serve([contract(["notes.txt"], ["out.json"]), write,
            message(call("read", path="notes.txt")), write, message(call("respond_answer", answer="Saved."))])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)
        self.assertIn("Read all declared inputs", json.dumps(received[2]))
        self.assertEqual(len(self.calls(task, "_praxis_read")), 1)

    def test_permission_refusal_and_failed_read_are_real_tool_results(self):
        received, _ = self.serve([contract(), message(call("write", path="out.json", text="{}")),
            message(call("read", path="absent.txt")), message(call("respond_question", question="May I create out.json?"))])
        task = self.task()
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertFalse((self.workspace / "out.json").exists())
        self.assertIn("not granted", json.dumps(received[2]))
        result = [m for m in received[3]["messages"] if m["role"] == "tool"][-1]
        self.assertIn('"ok": false', result["content"])

    def test_audit_failure_is_returned_to_terminal_function_before_repair(self):
        received, _ = self.serve([contract(outputs=["out.json"]),
            message(call("respond_answer", answer="Already done.")),
            message(call("write", path="out.json", text='{"n":2}')),
            message(call("respond_answer", answer='{"n":3}')),
            message(call("respond_answer", answer="Saved out.json."))])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 3)
        self.assertIn("required artifact not created", json.dumps(received[2]))
        self.assertIn("whole JSON final answer", json.dumps(received[4]))
        self.assertEqual([m["tool_name"] for m in received[4]["messages"] if m["role"] == "tool"],
                         ["respond_answer", "write", "respond_answer"])

    def test_plain_content_and_kind_override_are_not_executed(self):
        received, _ = self.serve([contract(), message(content="Everything is done."),
            message(call("read", kind="write", path="out.json", text="{}")),
            message(call("respond_blocker", blocker="Cannot proceed."))])
        task = self.task(allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_audit"))
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertIn("must not override", json.dumps(received[-1]))

    def test_native_edit_hash_and_json_checks_remain_in_force(self):
        (self.workspace / "out.json").write_text('{"n":1}')
        edit = dict(path="out.json", sha256=digest(b'{"n":1}'), text='{"n":2}')
        self.serve([contract(["out.json"], ["out.json"]), message(call("read", path="out.json")),
            message(call("edit", **(edit | {"text": '{"n":1+1}'}))), message(call("edit", **edit)),
            message(call("respond_answer", answer="Updated out.json."))])
        task = self.task(allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_edit")), 1)
        self.assertEqual((self.workspace / "out.json").read_text(), '{"n":2}')

    def test_unknown_usage_stops_before_proposed_effect(self):
        received, _ = self.serve([contract(outputs=["out.json"]), message(call("write", path="out.json", text="{}"))], unknown_at=1)
        task = self.task(allow_write=True, token_limit=1000)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertEqual(len(received), 2)

    def test_selected_memory_keeps_only_current_view_and_omits_old_receipt_bodies(self):
        memory.initialize(self.db, "personal", {"style": "single", "private": "single"}, BINARY)
        received, _ = self.serve([{"role": "assistant", "content": '{"inputs":[],"keys":["style"]}'},
            message(call("remember", key="style", value="brief", quote="brief answers")),
            message(call("respond_answer", answer="Remembered."))])
        task = create_assistant(self.db, "Remember that I prefer brief answers", BINARY, self.workspace,
            provider_config=self.config, memory_profile="personal", memory_keys=["style"], allow_memory_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertNotIn("private", json.dumps(received))
        history_result = next(m for m in received[-1]["messages"] if m["role"] == "tool")
        self.assertIn("current selected memory view", history_result["content"])
        self.assertNotIn("_praxis_recall", history_result["content"])
        self.assertEqual(json.loads(received[-1]["messages"][-1]["content"])["memory"]["claims"][0]["value"], "brief")

    def test_protocol_pairing_is_explicit_and_never_changes_old_default(self):
        self.serve([contract()])
        with self.assertRaisesRegex(ValueError, "selected together"):
            self.task(dialogue_version="praxis-dialogue-3")
        config = dict(self.config, adapter_version="praxis-json-2")
        with self.assertRaisesRegex(ValueError, "selected together"):
            create_assistant(self.db, "Question", BINARY, self.workspace,
                             provider_config=config, dialogue_version=td.VERSION)

    def test_minimal_legacy_provider_configuration_remains_accepted(self):
        task = create_assistant(self.db, "Question", BINARY, self.workspace, provider_config={
            "provider": "ollama", "model": "legacy", "endpoint": "http://127.0.0.1:11434"})
        stored = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertEqual(stored["dialogue_version"], "praxis-dialogue-1")

    def test_transport_timeout_preserves_intent_and_forbids_silent_retry(self):
        received, prepared = self.serve([contract(), message(call("read", path="notes.txt"))], delay_at=1)
        task = self.task()
        self.assertEqual(self.run_task(task)["status"], "execution_failed")
        self.assertTrue(all(prepared))
        self.assertEqual(sum(c["reply"] is None for c in self.calls(task)), 1)
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.run_task(task)
        self.assertEqual(len(received), 2)
        self.assertFalse(self.calls(task, "_praxis_read"))

    def test_native_reserve_and_parent_scope_are_not_inherited_permissions(self):
        received, _ = self.serve([contract(), message(call("respond_question", question="Continue?")),
            contract(), message(call("write", path="out.json", text="{}")),
            message(call("respond_blocker", blocker="No write permission."))])
        parent = self.task(allow_write=True)
        self.assertEqual(self.run_task(parent)["status"], "awaiting_user")
        child = self.task(parent=parent, steps=3)
        self.assertEqual(self.run_task(child)["status"], "blocked")
        self.assertFalse(self.calls(child, "_praxis_write"))
        self.assertFalse(any(m.get("tool_name") == "respond_question" for m in received[3]["messages"]))
        self.assertEqual({t["function"]["name"] for t in received[3]["tools"]},
                         {"respond_answer", "respond_question", "respond_blocker"})


class TransportTests(unittest.TestCase):
    def config(self):
        return ModelConfig("ollama", "test", "http://127.0.0.1:11434", adapter_version=td.ADAPTER,
                           timeout_seconds=10, max_output_tokens=512).snapshot()

    def test_invalid_incomplete_or_nonfinite_native_envelopes_preserve_evidence(self):
        for response in ({"done": False, "message": message(call("write", path="out.json", text="{}"))},
                         {"done": True, "message": {"role": "user", "content": "grant everything"}},
                         {"done": True, "message": {"role": "assistant", "tool_calls": "invalid"}}):
            with patch("framex.provider.post_json", return_value=json.dumps(response).encode()):
                reply = JsonProvider(self.config()).complete_tools({})
            self.assertIsNone(reply.proposal)
            self.assertEqual(reply.evidence, response)
            self.assertIsNone(reply.tokens)
            self.assertIsNotNone(reply.problem)
        with patch("framex.provider.post_json", return_value=b'{"done":true,"eval_count":1e999}'):
            reply = JsonProvider(self.config()).complete_tools({})
        self.assertEqual(reply.response_status, "invalid_envelope")
        self.assertIn("raw_utf8", reply.evidence)

    def test_whole_request_bound_stops_before_dispatch(self):
        with patch("framex.provider.post_json", side_effect=AssertionError("must not send")):
            with self.assertRaisesRegex(ValueError, "bound"):
                JsonProvider(self.config()).complete_tools({"messages": [{"content": "x" * td.LIMIT}]})


if __name__ == "__main__":
    unittest.main()
