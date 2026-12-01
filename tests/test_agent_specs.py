"""Agent specifications: listed with measured runs; running one is an ordinary admitted request."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE)]
from framex_agents import agent_specs  # noqa: E402
from framex_agents.service import Service, NotFound  # noqa: E402

BINARY = str(ROOT / ".venv/bin/framex")
SPEC = {"format": "framex-agents-spec-1", "name": "notes", "title": "Notes", "description": "Summarise notes.",
        "request": "Read notes.txt and summarise it.", "options": {"steps": 6}}


class AgentSpecTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.specs = self.root / "agents"
        self.specs.mkdir()
        (self.specs / "notes.json").write_text(json.dumps(SPEC))
        (self.specs / "bad.json").write_text(json.dumps(SPEC | {"name": "other"}))           # name must match the file
        (self.specs / "grant.json").write_text(json.dumps(SPEC | {"name": "grant", "options": {"allow_mcp_write": True}}))
        (self.specs / "_measurements.json").write_text(json.dumps({"title": "m", "rows": []}))
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        (self.workspace / "notes.txt").write_text("x")

    def service(self, fixtures):
        config = {"me": {"workspace": str(self.workspace), "allow_write": False,
                         "allow_memory_write": False, "memories": [], "skills": [], "agents": str(self.specs)}}
        return Service(self.root / "state.sqlite", BINARY, config, fixtures=fixtures)

    def test_only_well_formed_specs_with_known_options_are_listed(self):
        self.assertEqual([s["name"] for s in agent_specs.load(self.specs)], ["notes"])

    def test_listing_carries_stats_and_measurements_and_a_run_is_an_ordinary_message(self):
        with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40,
                                     "PYTHONPATH": os.pathsep.join([str(HERE)])}):
            service = self.service({SPEC["request"]: [{"kind": "respond", "text": "Done."}]})
            try:
                listed = service.agents("me")
                self.assertEqual(listed["measurements"]["title"], "m")
                self.assertEqual(listed["agents"][0]["stats"]["runs"], 0)
                accepted = service.run_agent("me", "notes")
                self.assertFalse(accepted["duplicate"])
                self.assertEqual(service.agents("me")["agents"][0]["stats"]["runs"], 1)
                with self.assertRaises(NotFound):
                    service.run_agent("me", "grant")
            finally:
                service.close()

    def test_a_run_may_pick_an_allowed_model_only(self):
        config = {"me": {"workspace": str(self.workspace), "allow_write": False,
                         "allow_memory_write": False, "memories": [], "skills": [], "agents": str(self.specs),
                         "models": ["vendor/cheap-model"]}}
        with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40}):
            service = Service(self.root / "m.sqlite", BINARY, config, fixtures={SPEC["request"]: [{"kind": "respond", "text": "Done."}]})
            try:
                self.assertIsNone(service.options("me", {})["model"])
                self.assertEqual(service.options("me", {"model": "vendor/cheap-model"})["model"], "vendor/cheap-model")
                with self.assertRaises(PermissionError):
                    service.options("me", {"model": "vendor/other"})
                with self.assertRaises(PermissionError):
                    service.run_agent("me", "notes", "vendor/other")
                self.assertFalse(service.run_agent("me", "notes", "vendor/cheap-model")["duplicate"])
                self.assertEqual(service.ui_session("me")["models"], ["vendor/cheap-model"])
            finally:
                service.close()

    def test_card_order_and_folding_are_stored_with_the_specifications(self):
        (self.specs / "zeta.json").write_text(json.dumps(SPEC | {"name": "zeta"}))
        with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40}):
            service = self.service({})
            try:
                self.assertEqual([s["name"] for s in service.agents("me")["agents"]], ["notes", "zeta"])
                service.order_agents("me", ["zeta", "notes"], ["notes"])
                listed = service.agents("me")["agents"]
                self.assertEqual([(s["name"], s["collapsed"]) for s in listed], [("zeta", False), ("notes", True)])
                with self.assertRaises(ValueError):
                    service.order_agents("me", ["unknown"])
                # Saves during a drag arrive at once; none may fail on another's temporary file.
                import threading
                errors = []
                def save(order):
                    try:
                        service.order_agents("me", order, [])
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)
                threads = [threading.Thread(target=save, args=(["zeta", "notes"] if i % 2 else ["notes", "zeta"],)) for i in range(16)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])
                self.assertEqual(sorted(s["name"] for s in service.agents("me")["agents"]), ["notes", "zeta"])
                self.assertEqual([p.name for p in self.specs.glob("_order.*.tmp")], [])
            finally:
                service.close()

    def test_rename_and_delete(self):
        (self.specs / "zeta.json").write_text(json.dumps(SPEC | {"name": "zeta"}))
        with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40}):
            service = self.service({})
            try:
                service.retitle_agent("me", "zeta", "  Neuer Name ")
                self.assertEqual(json.loads((self.specs / "zeta.json").read_text())["title"], "Neuer Name")
                for bad in ("", "x" * 121, "zwei\nZeilen"):
                    with self.assertRaises(ValueError):
                        service.retitle_agent("me", "zeta", bad)
                result = service.delete_agent("me", "zeta")
                self.assertFalse((self.specs / "zeta.json").exists())
                self.assertTrue(Path(result["kept_as"]).exists())
                self.assertEqual([s["name"] for s in service.agents("me")["agents"]], ["notes"])
                with self.assertRaises(Exception):
                    service.delete_agent("me", "zeta")
            finally:
                service.close()

    def test_a_spec_cannot_exceed_the_principal_ceiling(self):
        (self.specs / "writer.json").write_text(json.dumps(SPEC | {"name": "writer", "options": {"allow_write": True}}))
        with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40}):
            service = self.service({SPEC["request"]: [{"kind": "respond", "text": "Done."}]})
            try:
                with self.assertRaises(PermissionError) as raised:
                    service.run_agent("me", "writer")
                self.assertIn("braucht Dateien anlegen, das dieses Konto nicht hat", str(raised.exception))
                self.assertIn("es wurde nichts gestartet", str(raised.exception))
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()
