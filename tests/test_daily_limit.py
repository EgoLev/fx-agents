"""An optional daily cost limit: checked
before a request is accepted and again before a task starts; accounts without a limit are unaffected."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE)]
from framex_agents import service as service_module  # noqa: E402
from framex_agents.service import Service, load_principals  # noqa: E402

BINARY = str(ROOT / ".venv/bin/framex")


class DailyLimit(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "s").mkdir()
        self.scope = {"workspace": str(root / "s"), "allow_write": False, "allow_memory_write": False, "memories": [], "skills": []}
        self.config = {"me": {**self.scope, "daily_cost_limit_usd": "10"}}
        self.service = Service(root / "s.sqlite", BINARY, self.config, fixtures={"Hello": [{"kind": "finish", "text": "Hi"}]})
        self.addCleanup(self.service.close)

    def message(self, owner, key):
        return self.service.submit(owner, {"idempotency_key": key, "request": "Hello"})

    def started(self, message, task):
        """Record that a task of this message started now, as the dispatcher does."""
        with self.service.connect() as db:
            db.execute("UPDATE service_messages SET task=? WHERE id=?", (task, message))
            db.execute("INSERT INTO service_attempts VALUES(?,?,?,?,NULL,NULL,NULL)", ("a" + task, message, task, time.time()))
            db.commit()

    def test_the_limit_stops_new_requests_once_spent(self):
        first = self.message("me", "one")["message"]
        self.started(first, "task1")
        spend = {"task1": {"usd": 9.5}}
        with patch.object(service_module, "usage", lambda db, task: spend.get(task)):
            with self.service.connect() as db:
                self.assertAlmostEqual(self.service.spent_today(db, "me"), 9.5)
            self.message("me", "two")  # 9.50 of 10: still admitted
            spend["task1"]["usd"] = 10.2
            with self.assertRaises(PermissionError) as caught:
                self.message("me", "three")
            self.assertIn("daily cost limit reached: 10.20 of 10 USD", str(caught.exception))
        self.assertEqual(self.service.ui_session("me")["daily_cost_limit_usd"], "10")

    def test_without_a_limit_nothing_is_reported(self):
        self.assertNotIn("daily_cost_limit_usd", load_principals({"me": self.scope})["me"])

    def test_yesterdays_spending_does_not_count(self):
        first = self.message("me", "one")["message"]
        self.started(first, "old")
        with self.service.connect() as db:
            db.execute("UPDATE service_attempts SET started=? WHERE task='old'", (time.time() - 2 * 86400,))
            db.commit()
        with patch.object(service_module, "usage", lambda db, task: {"usd": 50.0}):
            self.message("me", "two")

    def test_the_limit_is_a_decimal_string(self):
        bad = dict(self.config, student=dict(self.config["me"], daily_cost_limit_usd=10))
        with self.assertRaises(ValueError):
            load_principals(bad)


if __name__ == "__main__":
    unittest.main()
