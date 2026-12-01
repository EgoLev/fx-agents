"""Native diagnostics as model context and a read-only Workspace explanation."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex import Client
import test_assistant as old
from framex_agents import diagnostics, openrouter
from framex_agents.assistant import create_assistant

BINARY = ROOT / ".venv/bin/framex"


class DiagnosticTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def contexts(self, task):
        return [json.loads(row[0])["content"] for row in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]

    def test_legacy_contexts_remain_unchanged_unless_opted_in(self):
        fixture = [{"contract": {"mode": "answer", "paths": []}, "action": {"kind": "finish", "text": "Answer."}}]
        task = create_assistant(self.db, "Answer", BINARY, self.workspace, fixture=fixture)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertNotIn("diagnostics", self.contexts(task)[0]["policy"])
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertNotIn("diagnostics", config)

    def test_native_permission_and_unread_input_reports_reach_actual_model_context(self):
        task = create_assistant(self.db, "Read notes.txt and create out.txt", BINARY, self.workspace,
            diagnostics=True, dialogue_version=openrouter.VERSION,
            fixture=[{"inputs": ["notes.txt"], "outputs": ["out.txt"]},
                     {"kind": "read", "path": "notes.txt"},
                     {"kind": "respond", "question": "May I create out.txt?"}])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        contexts = self.contexts(task)
        first = contexts[1]["policy"]["diagnostics"]
        self.assertTrue(first["supported"])
        self.assertEqual({c["code"] for c in first["checks"]}, {"inputs", "creation_permission", "output"})
        last = contexts[-1]["policy"]["diagnostics"]
        self.assertNotIn("inputs", {c["code"] for c in last["checks"]})
        create = next(c for c in last["checks"] if c["code"] == "creation_permission")
        self.assertEqual(create["report"]["version"], 1)
        rules = [rule for node in create["report"]["nodes"] for rule in node["rules"]]
        self.assertTrue(any(rule.get("authored_location", {}).get("file", "").endswith("diagnostics.fx") for rule in rules))
        blockers = [b for rule in rules for b in rule["blockers"]]
        self.assertEqual(create["report"]["nodes"][0]["status"], "unknown")
        self.assertTrue(all(b.get("status") in {"unknown", "false", None} for b in blockers))
        self.assertFalse(self.calls(task, "_praxis_write"))
        child = create_assistant(self.db, "Yes, create out.txt", BINARY, self.workspace, parent=task,
            allow_write=True, diagnostics=True, dialogue_version=openrouter.VERSION,
            fixture=[{"inputs": ["notes.txt"], "outputs": ["out.txt"]},
                     {"kind": "read", "path": "notes.txt"}, {"kind": "write", "path": "out.txt", "text": "Checked output."},
                     {"kind": "respond", "answer": "Created out.txt."}])
        self.assertEqual(self.run_task(child)["status"], "completed")
        self.assertFalse(any(c["code"] == "creation_permission" for context in self.contexts(child)[1:]
                             for c in context["policy"]["diagnostics"]["checks"]))

    def test_unknown_false_and_satisfied_are_preserved_from_native_report(self):
        for world, expected in (("open", "unknown"), ("closed", "false")):
            with self.subTest(world=world), Client(BINARY) as client:
                source = f'world {world}.\ndiagnostics#inputs[diagnostics#needed -> true].\ndiagnostics#inputs[diagnostics#ready -> true] <- evidence:Present.\n'
                client.load(source)
                config = diagnostics.binding()
                config["base_policy_lines"] = 0
                report = diagnostics.inspect(client, config, source_hash="test", program_hash=hashlib.sha256(source.encode()).hexdigest(), first_line=1000)
                self.assertEqual(report["checks"][0]["report"]["nodes"][0]["status"], expected)
                client.add(source="evidence:Present.")
                satisfied = diagnostics.inspect(client, config, source_hash="test", program_hash="changed", first_line=1000)
                self.assertEqual(satisfied["checks"], [])


if __name__ == "__main__":
    unittest.main()
