"""Operator rule files: a change is installed only when it parses and its tests pass."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE)]
from framex_agents import rule_editor  # noqa: E402
from framex_agents.service import Service  # noqa: E402

BINARY = str(ROOT / ".venv/bin/framex")
RULES = """world open.
policy[limit -> 5].      // the threshold
policy[accepted -> "a"].
policy[accepted -> "b"].
item[over -> true] <- item[value -> ?V] AND policy[limit -> ?L] AND ?V > ?L.
"""
TESTS = """world open.
item[value -> 100].
expect true: item[over -> true].
"""


class RuleEditorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "rules"
        (self.root / "demo").mkdir(parents=True)
        self.path = self.root / "demo" / "demo.fx"
        self.path.write_text(RULES)
        (self.root / "demo" / "demo-test.fx").write_text(TESTS)

    def test_listing_shows_parameters_and_hash(self):
        rules = rule_editor.listing(self.root)["rules"]
        self.assertEqual([r["name"] for r in rules], ["demo"])
        self.assertEqual([(p["name"], p["value"]) for p in rules[0]["params"]],
                         [("limit", "5"), ("accepted", '"a"'), ("accepted", '"b"')])
        self.assertEqual(rules[0]["sha256"], rule_editor.digest(RULES))

    def test_a_tested_parameter_change_is_installed_and_the_old_version_kept(self):
        report = rule_editor.change_param(self.path, "limit", "set", "7", BINARY, rule_editor.digest(RULES))
        self.assertTrue(report["installed"], report)
        self.assertIn("policy[limit -> 7].      // the threshold", self.path.read_text())
        self.assertEqual(len(list((self.root / "demo" / "versions").glob("demo-*.fx"))), 1)
        report = rule_editor.change_param(self.path, "accepted", "add", "c", BINARY)
        self.assertEqual(report["diff"], ['+policy[accepted -> "c"].'])

    def test_a_change_that_breaks_a_test_or_the_syntax_is_refused(self):
        report = rule_editor.change_param(self.path, "limit", "set", "1000", BINARY)
        self.assertFalse(report["installed"])
        self.assertEqual(report["reason"], "regression tests fail")
        self.assertEqual(report["broken_expectations"], [{"expectation": "item[over -> true]", "outcome": "expected true, got unknown"}])
        self.assertIn("1 of 1 test cases", report["message"])
        report = rule_editor.install(self.path, RULES + "broken rule <- .\n", BINARY)
        self.assertEqual(report["reason"], "the rules do not parse")
        self.assertEqual(self.path.read_text(), RULES)

    def test_stale_hash_and_unsafe_values_are_refused(self):
        self.assertEqual(rule_editor.install(self.path, RULES + "\n", BINARY, "0" * 64)["installed"], False)
        with self.assertRaises(ValueError):
            rule_editor.change_param(self.path, "accepted", "add", 'x"] <- evil', BINARY)
        with self.assertRaises(ValueError):
            rule_editor.change_param(self.path, "accepted", "set", "c", BINARY)

    def test_service_scope_and_workspace_separation(self):
        workspace = Path(self.temp.name) / "ws"
        workspace.mkdir()
        config = {"me": {"workspace": str(workspace), "allow_write": False,
                         "allow_memory_write": False, "memories": [], "skills": [], "rules": str(self.root)}}
        with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40,
                                     "PYTHONPATH": os.pathsep.join([str(HERE)])}):
            service = Service(Path(self.temp.name) / "state.sqlite", BINARY, config, fixtures={})
            try:
                self.assertEqual(service.rules("me")["rules"][0]["name"], "demo")
                report = service.rules_change("me", "demo", {"param": "limit", "op": "set", "value": "6",
                                                             "sha256": rule_editor.digest(RULES)})
                self.assertTrue(report["installed"])
                with self.assertRaises(ValueError):
                    service.rules_change("me", "demo", {"param": "limit", "op": "set", "value": "6"})
            finally:
                service.close()
        config["me"]["rules"] = str(workspace)
        with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40}):
            service = Service(Path(self.temp.name) / "state2.sqlite", BINARY, config, fixtures={})
            try:
                with self.assertRaises(PermissionError):
                    service.rules("me")
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()
