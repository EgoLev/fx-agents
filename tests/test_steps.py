"""Rule figures in the readable run summary (framex_agents.steps)."""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent)]
from framex_agents.steps import command_model_call, rule_decision, summarise


class RuleFigures(unittest.TestCase):
    def test_decision_from_command_output(self):
        out = {"decision": "refuse", "problems": ["overlaps an existing request"], "mode": "preview",
               "decided_by": "FrameX leave rules (leave.fx); the model supplies only kind"}
        got = rule_decision({"output": {"stdout": json.dumps(out)}})
        self.assertEqual(got, [{"by": "FrameX leave rules (leave.fx)", "decision": "refuse",
                                "problems": ["overlaps an existing request"], "mode": "preview", "usd": None}])
        self.assertEqual(rule_decision({"output": {"stdout": json.dumps({"decision": "x"})}}), [])  # no decided_by
        self.assertEqual(rule_decision({"output": {"stdout": "not json"}}), [])

    def test_model_call_inside_a_command(self):
        reply = {"output": {"stdout": json.dumps({"model": "openai/gpt-6-luna", "usd": 0.0018, "tokens": 29634})}}
        self.assertEqual(command_model_call(reply), {"label": "im Befehl: Modell schreibt den Text",
                                                     "detail": "openai/gpt-6-luna · 29'634 Tokens", "usd": 0.0018})
        self.assertIsNone(command_model_call({"output": {"stdout": json.dumps({"usd": 0.1})}}))

    def test_admitted_steps_and_times(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, task TEXT, kind TEXT, payload TEXT, created REAL)")
        rows = [("intent", {"call": "`propose(step1)`", "request": {"tool": "_praxis_plan"}}, 0.0),
                ("result", {"call": "`propose(step1)`", "reply": {"evidence": {}}}, 4.0),
                ("intent", {"call": "`runCommand(step1)`", "request": {"tool": "_praxis_run", "parameters": {"command": "c"}}}, 4.5),
                ("result", {"call": "`runCommand(step1)`", "reply": {"ok": True, "output": {"stdout": json.dumps(
                    {"decision": "submit", "decided_by": "rules"})}}}, 5.5)]
        for kind, payload, created in rows:
            db.execute("INSERT INTO events (task,kind,payload,created) VALUES ('t',?,?,?)", (kind, json.dumps(payload), created))
        rules = summarise(db, "t")["rules"]
        self.assertEqual(rules["admitted"], 2)
        self.assertEqual(rules["seconds"], {"total": 5.5, "model": 4.0, "tools": 1.0, "framex": 0.5})
        self.assertEqual([d["decision"] for d in rules["decisions"]], ["submit"])


if __name__ == "__main__":
    unittest.main()
