"""Input obligations, typed replies and structural artifact consistency."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import catalog, grounding, memory
from framex_agents.assistant import create_assistant
from framex_agents.runtime import digest

BINARY = ROOT / ".venv/bin/framex"


def contract(inputs=(), outputs=()):
    return {"inputs": list(inputs), "outputs": list(outputs)}


def answer(text="Saved the requested file."):
    return {"kind": "respond", "answer": text}


class GroundingTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    serve = old.HybridTests.serve

    def task(self, fixture, **kwargs):
        return create_assistant(self.db, "Read the selected inputs and prepare the requested result", BINARY,
                                self.workspace, fixture=fixture, dialogue_version=grounding.VERSION, **kwargs)

    def contexts(self, task):
        return [json.loads(row[0])["content"] for row in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]

    def test_unread_inputs_gate_changes_and_finish_without_retroactive_dispatch(self):
        (self.workspace / "facts.md").write_text("Independent facts")
        task = self.task([contract(["notes.txt", "facts.md"], ["result.json"]),
            {"kind": "write", "path": "result.json", "text": '{"premature":true}'},
            {"kind": "read", "path": "notes.txt"}, answer("Premature answer"),
            {"kind": "read", "path": "facts.md"},
            {"kind": "write", "path": "result.json", "text": '{"reviewed":true}'}, answer()], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1)
        self.assertEqual((self.workspace / "result.json").read_text(), '{"reviewed":true}')
        contexts = self.contexts(task)
        self.assertEqual(contexts[1]["policy"]["work_state"]["files_to_read"], ["facts.md", "notes.txt"])
        self.assertNotIn("write", contexts[1]["tools"])
        self.assertNotIn("respond.answer", contexts[3]["tools"])
        self.assertEqual(contexts[5]["policy"]["work_state"]["files_to_read"], [])
        self.assertIn("write", contexts[5]["tools"])
        self.assertEqual(contexts[-1]["recorded_artifacts"][0]["text"], '{"reviewed":true}')
        self.assertEqual(contexts[1]["contract"]["outputs"], ["result.json"])
        before = self.calls(task)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.calls(task), before)

    def test_failed_read_cannot_satisfy_declared_input_and_question_waits(self):
        # A missing input is refused at contract time (ruling R17), so the file exists when the contract is
        # frozen and the host subprocess removes it before step 2, as a file can vanish during a task.
        (self.workspace / "missing.txt").write_text("soon gone")
        patcher = patch.dict(os.environ, {"PYTHONPATH": str(old.vanish_hook(self.root, self.workspace, "missing.txt"))
                                          + os.pathsep + os.environ["PYTHONPATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)
        task = self.task([contract(["missing.txt"]), {"kind": "read", "path": "missing.txt"},
                          answer("Unsupported claim"), {"kind": "respond", "question": "Where is missing.txt?"}])
        result = self.run_task(task)
        self.assertFalse(json.loads(self.calls(task, "_praxis_read")[0]["reply"])["ok"])
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertEqual(result["answer"], "Where is missing.txt?")
        self.assertFalse(self.calls(task, "_praxis_audit"))

    def test_premature_question_cannot_bypass_available_input_evidence(self):
        task = self.task([contract(["notes.txt"]), {"kind": "respond", "question": "Please paste notes.txt?"},
                          {"kind": "read", "path": "notes.txt"}, answer("Read the recorded notes.")])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 1)
        self.assertNotIn("respond.question", self.contexts(task)[1]["tools"])
        self.assertNotIn("policy", self.contexts(task)[0])
        self.assertEqual(len(self.calls(task, "_praxis_read")), 1)

    def test_scoped_memory_and_typed_answer_keep_native_acceptance(self):
        memory.initialize(self.db, "personal", {"style": "single", "private": "single"}, BINARY)
        task = create_assistant(self.db, "Remember that I prefer brief answers", BINARY, self.workspace,
            fixture=[{"inputs": [], "keys": ["style"]},
                     {"kind": "remember", "key": "style", "value": "brief", "quote": "brief answers"}, answer("Remembered.")],
            dialogue_version=grounding.VERSION, memory_profile="personal", memory_keys=["style"], allow_memory_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        schema = grounding.schema(self.contexts(task)[0], catalog.manifest())
        self.assertIn('"enum": ["style"]', json.dumps(schema))
        self.assertNotIn("private", json.dumps(schema))

    def test_json_format_failures_are_native_feedback_before_effect(self):
        bad = ['{"n":2 + 3}', '{"n":1,"n":2}', '{"n":NaN}', '{"n":1e400}', '```json\n{}\n```']
        task = self.task([contract(outputs=["result.json"]),
                          *({"kind": "write", "path": "result.json", "text": text} for text in bad),
                          {"kind": "write", "path": "result.json", "text": '{"n":5}'}, answer()], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), len(bad))
        self.assertTrue(all("strict JSON" in c["reply"] for c in self.calls(task, "_praxis_feedback")))

    def test_json_answer_disagreement_returns_audit_evidence_for_repair(self):
        task = self.task([contract(outputs=["result.json"]),
            {"kind": "write", "path": "result.json", "text": '{"confirmed":true,"count":3}'},
            answer('{"confirmed":1,"count":3}'), answer('{"count":3.0,"confirmed":true}')], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        audits = [json.loads(c["reply"]) for c in self.calls(task, "_praxis_audit")]
        self.assertEqual([a["output"]["verified"] for a in audits], [False, True])
        self.assertIn("whole JSON final answer", json.dumps(self.contexts(task)[-1]))

    def test_repeated_answer_disagreement_stops_without_repeating_file_effect(self):
        task = self.task([contract(outputs=["result.json"]),
            {"kind": "write", "path": "result.json", "text": '{"owner":"Sam"}'},
            answer('{"owner":null}'), answer('{"owner":null}')], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "repair_stalled")
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)

    def test_wrong_prose_is_not_misrepresented_as_semantically_checked(self):
        task = self.task([contract(outputs=["result.json"]),
            {"kind": "write", "path": "result.json", "text": '{"owner":"Sam"}'},
            answer("The owner is Alex.")], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertIn("not semantic correctness", self.calls(task, "_praxis_audit")[0]["reply"])

    def test_input_output_overlap_keeps_legitimate_edit_and_permission_questions(self):
        task = self.task([contract(["notes.txt"], ["notes.txt"]),
            {"kind": "read", "path": "notes.txt"},
            {"kind": "respond", "question": "May I replace notes.txt?"}], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Original research notes")

    def test_edit_keeps_read_hash_prerequisite_and_json_validation(self):
        (self.workspace / "state.json").write_text('{"n":1}')
        edit = {"kind": "edit", "path": "state.json", "sha256": digest(b'{"n":1}'), "text": '{"n":2}'}
        task = self.task([contract(["state.json"], ["state.json"]), edit,
            {"kind": "read", "path": "state.json"}, edit | {"text": '{"n":1+1}'}, edit, answer()], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_edit")), 1)
        self.assertEqual((self.workspace / "state.json").read_text(), '{"n":2}')

    def test_contract_repairs_and_responses_are_bounded_and_schema_exact(self):
        task = self.task([contract(["../outside"]), contract(),
                          {"kind": "respond", "answer": "Done", "question": "Continue?"},
                          {"kind": "respond", "blocker": "Unable to proceed."}])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        contexts = self.contexts(task)
        self.assertEqual([c["phase"] for c in contexts[:3]], ["contract", "contract", "action"])
        schema = grounding.schema(contexts[2], catalog.manifest())
        self.assertNotIn('"const": "finish"', json.dumps(schema))
        self.assertIn('"question"', json.dumps(schema))

    def test_native_reserve_withdraws_work_with_files_to_read(self):
        task = self.task([contract(["notes.txt"]), {"kind": "read", "path": "notes.txt"},
                          {"kind": "respond", "blocker": "More steps are needed."}], steps=3)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_read"))
        self.assertEqual(set(self.contexts(task)[1]["tools"]), {"respond.question", "respond.blocker"})

    def test_overlapping_failures_produce_one_feedback_per_step(self):
        bad = {"kind": "write", "path": "result.json", "text": '{"n":2+3}'}
        task = self.task([contract(["notes.txt"], ["result.json"]), bad,
                          {"kind": "read", "path": "notes.txt"}, bad,
                          {"kind": "respond", "blocker": "No work budget remains."}], steps=5, allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_write"))
        feedback = self.calls(task, "_praxis_feedback")
        self.assertEqual(len(feedback), 2)
        self.assertIn("Read all declared inputs", feedback[0]["reply"])
        self.assertIn("Completion reserve", feedback[1]["reply"])

    def test_json_consistency_preserves_decimal_precision_and_boolean_types(self):
        self.assertTrue(grounding.json_documents_equal('{"n":3.0}', '{"n":3}'))
        self.assertFalse(grounding.json_documents_equal('{"n":true}', '{"n":1}'))
        self.assertFalse(grounding.json_documents_equal('{"n":1.0000000000000000001}', '{"n":1.0000000000000000002}'))

    def test_real_http_v3_default_and_request_evidence(self):
        received = self.serve([contract(["notes.txt"]), {"kind": "read", "path": "notes.txt"},
                               answer("Read the supplied notes.")], adapter="praxis-json-2")
        task = create_assistant(self.db, "Read notes.txt", BINARY, self.workspace)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.contexts(task)[0]["context_version"], grounding.CONTEXT)
        self.assertEqual(len(received), 3)
        self.assertIn('"inputs"', json.dumps(received[0]["format"]))
        self.assertIn('"question"', json.dumps(received[-1]["format"]))


if __name__ == "__main__":
    unittest.main()
