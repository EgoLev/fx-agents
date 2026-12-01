"""Native phase control and bounded provider-v2 contracts, independent of model skill."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import catalog, dialogue, memory
from framex_agents.assistant import create_assistant
from framex_agents.providers import JsonProvider, ModelConfig
from framex_agents.runtime import digest

BINARY = ROOT / ".venv/bin/framex"
ANSWER = {"mode": "answer", "paths": []}
FILES = {"mode": "files", "paths": ["out.txt"]}
FINISH = {"kind": "finish", "text": "Done"}
WRITE = {"kind": "write", "path": "out.txt", "text": "Recorded result"}


class DialogueTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    serve = old.HybridTests.serve

    def task(self, fixture, **kwargs):
        return create_assistant(self.db, "Read notes.txt and create out.txt", BINARY, self.workspace,
                                fixture=fixture, dialogue_version=dialogue.VERSION, **kwargs)

    def contexts(self, task):
        return [json.loads(row[0])["content"] for row in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]

    def test_native_contract_phase_then_read_write_verify_and_replay(self):
        task = self.task([FILES, {"kind": "read", "path": "notes.txt"}, WRITE, FINISH], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        contexts = self.contexts(task)
        self.assertEqual([c["phase"] for c in contexts], ["contract", "action", "action", "action"])
        self.assertEqual(contexts[0]["policy"]["available_action_kinds"], [])
        self.assertEqual(contexts[0]["tools"], {})
        self.assertNotIn("memory", contexts[0])
        self.assertNotIn("search", contexts[0])
        self.assertLess(len(json.dumps(contexts[0])), 2500)
        self.assertIn("Original research notes", json.dumps(contexts[2]))
        self.assertEqual(contexts[2]["policy"]["work_state"]["captured_files"], ["notes.txt"])
        self.assertEqual(contexts[2]["policy"]["work_state"]["paths_without_exact_receipts"], ["out.txt"])
        self.assertNotIn("finish", contexts[2]["tools"])
        self.assertEqual(contexts[3]["policy"]["work_state"]["paths_without_exact_receipts"], [])
        self.assertIn("finish", contexts[3]["tools"])
        self.assertEqual((self.workspace / "out.txt").read_text(), WRITE["text"])
        self.assertEqual(len(self.calls(task, "_praxis_verify")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1)
        before = self.calls(task)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.calls(task), before)

    def test_contract_retry_and_action_errors_are_precise_and_bounded(self):
        task = self.task([WRITE, FILES, {"kind": "read", "paths": ["notes.txt"]},
                          {"kind": "read", "path": "../escape"}, WRITE, FINISH], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        contexts = self.contexts(task)
        self.assertEqual([c["phase"] for c in contexts[:3]], ["contract", "contract", "action"])
        feedback = "\n".join(call["reply"] for call in self.calls(task, "_praxis_feedback"))
        self.assertIn("no action in the contract phase", feedback)
        self.assertIn("requires exactly these fields: kind, path", feedback)
        self.assertIn("relative workspace entry", feedback)
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)

    def test_contract_is_frozen_and_finish_requires_actual_artifact(self):
        task = self.task([FILES, ANSWER, FINISH, WRITE, FINISH], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(all(c["contract"] == FILES for c in self.contexts(task)[1:]))
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 2)
        repair_context = self.contexts(task)[3]
        self.assertIn("required artifact not created", json.dumps(repair_context))

    def test_contract_uses_budget_and_reserve_withdraws_work(self):
        task = self.task([FILES, WRITE, {"kind": "ask", "text": "May we continue with more steps?"}],
                         steps=3, allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        contexts = self.contexts(task)
        self.assertEqual(set(contexts[1]["policy"]["available_action_kinds"]), {"ask", "blocked"})
        self.assertNotIn("write", contexts[1]["tools"])
        self.assertFalse((self.workspace / "out.txt").exists())

    def test_all_invalid_contracts_end_at_frozen_step_limit(self):
        task = self.task([WRITE] * 3, steps=3, allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "budget_exhausted")
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 3)
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_native_edit_prerequisite_and_routine_verification(self):
        edit = {"kind": "edit", "path": "notes.txt", "sha256": digest(b"Original research notes"), "text": "Updated"}
        task = self.task([{"mode": "files", "paths": ["notes.txt"]}, edit,
                          {"kind": "read", "path": "notes.txt"}, edit, FINISH], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_edit")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_verify")), 1)
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Updated")

    def test_active_memory_schema_scope_and_native_acceptance_survive_projection(self):
        memory.initialize(self.db, "personal", {"style": "single", "private": "single"}, BINARY)
        task = create_assistant(self.db, "Remember that I prefer brief answers", BINARY, self.workspace,
            fixture=[{"mode": "memory", "keys": ["style"]},
                     {"kind": "remember", "key": "style", "value": "brief", "quote": "brief answers"}, FINISH],
            dialogue_version=dialogue.VERSION, memory_profile="personal", memory_keys=["style"], allow_memory_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        context = self.contexts(task)[0]
        schema = dialogue.schema(context, catalog.manifest())
        self.assertIn('"enum": ["style"]', json.dumps(schema))
        self.assertNotIn("private", json.dumps(context))
        self.assertEqual(self.contexts(task)[-1]["memory"]["claims"][0]["value"], "brief")

    def test_http_v2_preserves_payload_evidence_usage_and_frozen_options(self):
        received = self.serve([FILES, WRITE, FINISH], adapter="praxis-json-2")
        with patch.dict(os.environ, {"PRAXIS_MODEL_THINK": "false", "PRAXIS_MODEL_OUTPUT_TOKENS": "512", "PRAXIS_MODEL_TEMPERATURE": "0"}):
            task = create_assistant(self.db, "Create out.txt", BINARY, self.workspace, allow_write=True, token_limit=100,
                                    dialogue_version=dialogue.VERSION)
        with patch.dict(os.environ, {"PRAXIS_MODEL_THINK": "true", "PRAXIS_MODEL_OUTPUT_TOKENS": "1000"}):
            self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(received), 3)
        self.assertTrue(all(p["think"] is False and p["options"] == {"num_predict": 512, "temperature": 0.0} for p in received))
        self.assertTrue(all(isinstance(p["format"], dict) for p in received))
        self.assertEqual(len(self.db.execute("SELECT 1 FROM events WHERE task=? AND kind='model_request'", (task,)).fetchall()), 3)
        reply = json.loads(self.calls(task, "_praxis_plan")[-1]["reply"])
        self.assertEqual(reply["output"]["tokensUsed"], 30)
        self.assertEqual(reply["evidence"]["response_status"], "complete")
        self.assertGreater(reply["evidence"]["elapsed_seconds"], 0)

    def test_contract_response_with_unknown_usage_stops_before_action(self):
        received = self.serve([FILES, WRITE], usage=False, adapter="praxis-json-2")
        task = self.task(None, allow_write=True, token_limit=100)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")
        self.assertEqual(len(received), 1)
        self.assertFalse((self.workspace / "out.txt").exists())


class ProviderV2Tests(unittest.TestCase):
    def config(self, **kwargs):
        return ModelConfig("ollama", "test", "http://127.0.0.1:11434", adapter_version="praxis-json-2",
                           timeout_seconds=60, max_output_tokens=512, **kwargs).snapshot()

    def test_received_invalid_or_incomplete_response_keeps_usage_and_raw_evidence(self):
        for content, done, status in (("broken", True, "invalid_json"), ('{"kind":"finish"}', False, "incomplete")):
            evidence = {"message": {"content": content}, "done": done, "prompt_eval_count": 11, "eval_count": 7}
            with patch("framex.provider.post_json", return_value=json.dumps(evidence).encode()) as send:
                reply = JsonProvider(self.config()).complete("prompt", "{}", schema={"type": "object"})
            self.assertEqual(reply.evidence, evidence)
            self.assertEqual(reply.tokens, 18)
            self.assertEqual(reply.response_status, status)
            self.assertIsNone(reply.proposal)
            self.assertEqual(send.call_count, 1)

    def test_transport_failure_is_not_retried(self):
        with patch("framex.provider.post_json", side_effect=TimeoutError("uncertain")) as send:
            with self.assertRaises(TimeoutError):
                JsonProvider(self.config()).complete("prompt", "{}")
        self.assertEqual(send.call_count, 1)

    def test_invalid_envelope_retains_observation_without_zero_usage(self):
        with patch("framex.provider.post_json", return_value=b"not a provider envelope"):
            reply = JsonProvider(self.config()).complete("prompt", "{}")
        self.assertIsNone(reply.tokens)
        self.assertEqual(reply.evidence["raw_utf8"], "not a provider envelope")
        self.assertEqual(reply.response_status, "invalid_envelope")

    def test_options_and_old_adapter_reject_unsupported_combinations(self):
        config = self.config()
        for change in ({"thinking": "false"}, {"timeout_seconds": 0}, {"max_output_tokens": -1},
                       {"temperature": float("nan")}, {"adapter_version": "praxis-json-1"}, {"provider": "openai"}):
            with self.assertRaises(ValueError):
                ModelConfig(**(config | change))

    def test_nonfinite_provider_values_cannot_erase_received_evidence(self):
        for raw in (b'{"done": true, "eval_count": NaN}',
                    b'{"done": true, "message": {"content": "NaN"}, "prompt_eval_count": 3, "eval_count": 1}'):
            with patch("framex.provider.post_json", return_value=raw):
                reply = JsonProvider(self.config()).complete("prompt", "{}")
            self.assertIsNone(reply.proposal)
            self.assertIsNotNone(reply.problem)
            json.dumps(reply.evidence, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
