"""V5 cooperation contracts, using the real native engine and bounded HTTP stub."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
import test_tool_dialogue as wire
from framex_agents import catalog, cooperation as cp, grounding, memory, tool_dialogue
from framex_agents.assistant import create_assistant
from framex_agents.runtime import digest, run

BINARY = ROOT / ".venv/bin/framex"


class CooperationTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def task(self, fixture, **kwargs):
        return create_assistant(self.db, "Read selected inputs and prepare the requested outputs", BINARY,
            self.workspace, fixture=fixture, dialogue_version=cp.VERSION, **kwargs)

    def test_existing_outputs_derive_one_question_without_an_action_model_call(self):
        (self.workspace / "one.json").write_text('{"prior":1}')
        (self.workspace / "two.json").write_text('{"prior":2}')
        task = self.task([{"inputs": ["notes.txt"], "outputs": ["one.json", "two.json"]}], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn('"one.json", "two.json"?', result["answer"])
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 1)
        self.assertFalse(self.calls(task, "_praxis_read"))
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertEqual((self.workspace / "one.json").read_text(), '{"prior":1}')
        count = len(self.calls(task))
        replay = self.run_task(task)
        self.assertEqual((replay["status"], replay["answer"]), (result["status"], result["answer"]))
        self.assertEqual(len(self.calls(task)), count)

    def test_structured_json_still_needs_input_evidence_and_completion_audit(self):
        task = self.task([{"inputs": ["notes.txt"], "outputs": ["out.json"]},
            {"kind": "write_json", "path": "out.json", "value": {"premature": True}},
            {"kind": "read", "path": "notes.txt"},
            {"kind": "write_json", "path": "out.json", "value": {"read": True, "unknown": None}},
            {"kind": "respond", "answer": "Saved out.json."}], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)
        self.assertEqual(json.loads((self.workspace / "out.json").read_text()), {"read": True, "unknown": None})
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1)
        snapshots = self.calls(task, "_praxis_outputs")
        self.assertTrue(json.loads(snapshots[-1]["reply"])["output"]["rows"][0]["recorded"])

    def test_repair_diagnostic_then_changed_json_can_complete(self):
        task = self.task([{"inputs": [], "outputs": ["out.json"]},
            {"kind": "write", "path": "out.json", "text": r'{\n"total": 12 + 3}'},
            {"kind": "write_json", "path": "out.json", "value": {"total": 15}},
            {"kind": "respond", "answer": "Saved out.json."}], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        feedback = json.loads(self.calls(task, "_praxis_feedback")[0]["reply"])["output"]["text"]
        self.assertIn("line 1, column 2", feedback)
        self.assertIn("literal backslash", feedback)
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)

    def test_identical_invalid_json_stops_before_effect_and_more_model_calls(self):
        bad = {"kind": "write", "path": "out.json", "text": '{"total": 12 + 3}'}
        task = self.task([{"inputs": [], "outputs": ["out.json"]}, bad, bad,
                          {"kind": "respond", "answer": "Wrong"}], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "repair_stalled", result)
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 3)
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertFalse((self.workspace / "out.json").exists())

    def test_existing_output_with_edit_grant_uses_read_hash_and_checkpoint(self):
        path = self.workspace / "out.json"
        path.write_text('{"old":true}')
        hashed = digest(path.read_bytes())
        task = self.task([{"inputs": ["out.json"], "outputs": ["out.json"]},
            {"kind": "read", "path": "out.json"},
            {"kind": "edit_json", "path": "out.json", "sha256": hashed, "value": {"new": True}},
            {"kind": "respond", "answer": "Updated out.json."}], allow_edit=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(self.calls(task, "_praxis_edit")), 1)
        self.assertEqual(json.loads(path.read_text()), {"new": True})
        # The model must not be told that edit permission is missing when it is granted.
        observed = [json.loads(call["reply"])["output"] for call in self.calls(task, "_praxis_outputs")]
        self.assertTrue(observed)
        for output in observed:
            self.assertNotIn("question", output)
            self.assertNotIn("requires explicit edit permission", json.dumps(output))
        self.assertIn("Edit permission is granted", observed[0]["note"])

    def test_observation_is_refreshed_when_output_appears_between_steps(self):
        task = self.task([{"inputs": ["notes.txt"], "outputs": ["out.json"]},
            {"kind": "read", "path": "notes.txt"},
            {"kind": "write_json", "path": "out.json", "value": {"new": True}}], allow_write=True)
        # Contract, output snapshot, read proposal, read receipt: every intention settled.
        run(self.db, self.path, task, BINARY, max_actions=4)
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 2)
        (self.workspace / "out.json").write_text('{"arrived":true}')
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 2)
        self.assertEqual((self.workspace / "out.json").read_text(), '{"arrived":true}')

    def test_paths_outside_workspace_and_directories_do_not_become_permission_questions(self):
        (self.workspace / "outside.json").symlink_to(self.root / "private.json")
        (self.root / "private.json").write_text("private")
        (self.workspace / "folder.json").mkdir()
        task = self.task([{"inputs": [], "outputs": ["outside.json", "folder.json"]},
            {"kind": "respond", "blocker": "Paths are unsuitable."}], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        rows = json.loads(self.calls(task, "_praxis_outputs")[0]["reply"])["output"]["rows"]
        self.assertEqual([row["state"] for row in rows], ["unknown", "directory"])
        self.assertEqual((self.root / "private.json").read_text(), "private")

    def test_structured_values_cannot_grant_write_or_bypass_reserve(self):
        for kwargs in ({}, {"allow_write": True, "steps": 3}):
            task = self.task([{"inputs": [], "outputs": ["out.json"]},
                {"kind": "write_json", "path": "out.json", "value": {}},
                {"kind": "respond", "blocker": "No allowed work."}], **kwargs)
            self.assertEqual(self.run_task(task)["status"], "blocked")
            self.assertFalse(self.calls(task, "_praxis_write"))

    def test_real_wire_preserves_direct_value_actual_effect_and_snapshot_scope(self):
        received, prepared = wire.ToolDialogueTests.serve(self, [wire.contract(["notes.txt"], ["out.json"]),
            wire.message(wire.call("read", path="notes.txt")),
            wire.message(wire.call("write_json", path="out.json", value={"quote": 'line\n"next"', "unknown": None})),
            wire.message(wire.call("respond_answer", answer="Saved out.json."))])
        self.config["adapter_version"] = cp.ADAPTER
        task = create_assistant(self.db, "Read notes.txt and create out.json", BINARY, self.workspace,
                                provider_config=self.config, allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(all(prepared))
        self.assertNotIn("write_json", [t["function"]["name"] for t in received[1]["tools"]])
        self.assertIn("write_json", [t["function"]["name"] for t in received[2]["tools"]])
        current = json.loads(received[-1]["messages"][-1]["content"])
        self.assertEqual(current["context_version"], cp.CONTEXT)
        tool_results = [m for m in received[-1]["messages"] if m["role"] == "tool"]
        self.assertNotIn("_praxis_outputs", json.dumps(tool_results))
        self.assertIn("_praxis_outputs", json.dumps(current["observations"]))
        self.assertEqual(json.loads((self.workspace / "out.json").read_text())["quote"], 'line\n"next"')

    def test_legacy_task_keeps_v4_no_snapshot_and_old_normalizer(self):
        task = create_assistant(self.db, "Create result", BINARY, self.workspace,
            fixture=[{"inputs": [], "outputs": ["out.json"]},
                     {"kind": "write_json", "path": "out.json", "value": {}},
                     {"kind": "respond", "blocker": "Unsupported"}],
            dialogue_version="praxis-dialogue-4", allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_outputs"))
        self.assertFalse(self.calls(task, "_praxis_write"))

    def test_confirmed_output_aliases_do_not_request_an_unneeded_edit_grant(self):
        (self.workspace / "alias.json").symlink_to("linked.json")
        for target, written in (("out.json", "./out.json"), ("linked.json", "alias.json")):
            task = self.task([{"inputs": [], "outputs": [target]},
                {"kind": "write_json", "path": written, "value": {"saved": True}},
                {"kind": "respond", "answer": "Saved " + target}], allow_write=True)
            result = self.run_task(task)
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(len(self.calls(task, "_praxis_write")), 1)
            self.assertTrue(json.loads(self.calls(task, "_praxis_outputs")[-1]["reply"])["output"]["rows"][0]["recorded"])

    def test_memory_contract_keeps_current_selected_evidence_with_empty_output_snapshots(self):
        memory.initialize(self.db, "personal", {"style": "single"}, BINARY)
        task = create_assistant(self.db, "Remember that I prefer concise answers", BINARY, self.workspace,
            fixture=[{"inputs": [], "keys": ["style"]},
                {"kind": "remember", "key": "style", "value": "concise", "quote": "concise answers"},
                {"kind": "respond", "answer": "Remembered."}], dialogue_version=cp.VERSION,
            memory_profile="personal", memory_keys=["style"], allow_memory_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(all(json.loads(c["reply"])["output"]["rows"] == [] for c in self.calls(task, "_praxis_outputs")))
        contexts = [json.loads(r[0])["content"] for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]
        self.assertEqual(contexts[-1]["memory"]["claims"][0]["value"], "concise")

    def test_unknown_contract_usage_stops_before_automatic_permission_question(self):
        (self.workspace / "out.json").write_text("{}")
        received, _ = wire.ToolDialogueTests.serve(self, [wire.contract([], ["out.json"])], unknown_at=0)
        self.config["adapter_version"] = cp.ADAPTER
        task = create_assistant(self.db, "Create out.json", BINARY, self.workspace,
            provider_config=self.config, allow_write=True, token_limit=100)
        result = self.run_task(task)
        self.assertEqual(result["status"], "usage_unknown", result)
        self.assertEqual(len(received), 1)
        self.assertFalse(self.calls(task, "_praxis_outputs"))
        self.assertEqual((self.workspace / "out.json").read_text(), "{}")


class FormatTests(unittest.TestCase):
    def test_uncertain_preflight_cannot_be_silently_omitted_from_a_conversation(self):
        with self.assertRaisesRegex(ValueError, "uncertain output observation"):
            tool_dialogue.history([{"name": "observeOutputs(step2)",
                "request": json.dumps({"tool": "_praxis_outputs", "parameters": {"number": 2}}), "reply": None}],
                {"observations": []})

    def test_direct_values_keep_json_types_and_reject_bad_shapes(self):
        for value in ({"nested": [None, True, 2.5]}, [1, 2], None, False, 3, "literal"):
            result = cp.normalize({"kind": "write_json", "path": "out.json", "value": value}, "action", catalog.manifest(), {})
            self.assertEqual(json.loads(result["text"]), value)
        for proposal in ({"kind": "write_json", "path": "out.txt", "value": {}},
                         {"kind": "write_json", "path": "../out.json", "value": {}},
                         {"kind": "write_json", "path": "out.json", "text": "{}", "value": {}},
                         {"kind": "edit_json", "path": "out.json", "value": {}},
                         {"kind": "write_json", "path": "out.json", "value": float("nan")},
                         {"kind": "write_json", "path": "out.json", "value": "a" * 262144}):
            self.assertEqual(cp.normalize(proposal, "action", catalog.manifest(), {})["kind"], "invalid")

    def test_precise_diagnostics_preserve_raw_text_without_evaluation(self):
        for text, phrase in (('{"a":1,"a":2}', "duplicate"), ('{"a": NaN}', "non-finite"),
                             ('{"a": 1e999}', "compliant"), ('{"a": 2 * 3}', "line 1")):
            proposal = {"kind": "write", "path": "out.json", "text": text}
            result = cp.normalize(proposal, "action", catalog.manifest(), {})
            self.assertFalse(result["contentValid"])
            self.assertIn(phrase, result["contentError"])
            self.assertEqual(result["text"], text)
            self.assertEqual(result["contentFingerprint"], digest(text.encode()))
            self.assertNotIn("contentFingerprint", grounding.normalize(proposal, "action", catalog.manifest(), {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
