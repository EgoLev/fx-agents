"""Native integration and durable-host failure contracts; no live providers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents.runtime import create, database, handle, run, stop_task

BINARY = ROOT / ".venv/bin/framex"


class PraxisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "state.sqlite"
        self.db = database(self.path)
        self.addCleanup(self.db.close)
        self.source = (ROOT / "tests/fixtures/research.fx").read_text()
        (self.root / "notes.txt").write_text("Independent input")
        self.task = create(self.db, "Summarize", self.source, BINARY, self.root,
                           ["_praxis_read", "_praxis_fixture", "_praxis_write"])
        self.env = patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join([
            str(ROOT / "src")])})
        self.env.start()
        self.addCleanup(self.env.stop)

    def request(self, tool="_praxis_read", parameters=None):
        return {"id": 1, "call": "readNotes", "tool": tool,
                "parameters": parameters or {"path": "notes.txt"}}

    def test_native_workflow_and_restart_do_not_repeat_write(self):
        result = run(self.db, self.path, self.task, BINARY)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn('"workflow":"completed"', result["stdout"].replace(" ", ""))
        written = (self.root / "summary.txt").stat().st_mtime_ns
        (self.root / "notes.txt").unlink()
        replay = run(self.db, self.path, self.task, BINARY)
        self.assertEqual(replay["exit_code"], 0, replay)
        self.assertEqual(written, (self.root / "summary.txt").stat().st_mtime_ns)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='intent'").fetchone()[0], 3)

    def test_response_persisted_before_ack_and_identity_checked(self):
        answer = handle(self.db, self.task, self.request())
        (self.root / "notes.txt").unlink()
        self.assertEqual(answer["output"], handle(self.db, self.task, dict(self.request(), id=77))["output"])
        with self.assertRaisesRegex(ValueError, "different parameters"):
            handle(self.db, self.task, self.request(parameters={"path": "other.txt"}))

    def test_crash_after_effect_blocks_retry_and_requires_resolution(self):
        def crash(*args):
            (self.root / "effect").write_text("done")
            raise RuntimeError("simulated lost acknowledgement")
        with patch("framex_agents.runtime.execute", crash):
            with self.assertRaises(RuntimeError):
                handle(self.db, self.task, self.request())
        with self.assertRaisesRegex(ValueError, "uncertain"):
            run(self.db, self.path, self.task, BINARY)
        with patch("framex_agents.runtime.execute") as execute:
            with self.assertRaisesRegex(ValueError, "uncertain"):
                handle(self.db, self.task, self.request())
            execute.assert_not_called()
        reply = self.root / "reply.json"
        reply.write_text(json.dumps({"ok": True, "output": {"text": "reconciled"}}))
        completed = subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path),
            "resolve", self.task, "readNotes", "--reply", str(reply), "--reason", "Checked the effect"],
            capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(handle(self.db, self.task, self.request())["output"]["text"], "reconciled")

    def test_denied_capability_cannot_execute(self):
        with patch("framex_agents.runtime.execute") as execute:
            reply = handle(self.db, self.task, self.request(tool="_llm"))
            execute.assert_not_called()
        self.assertFalse(reply["ok"])

    def test_escape_and_symlink_refused(self):
        for relative in ("../outside", "escape/data"):
            if relative.startswith("escape"):
                (self.root / "escape").symlink_to(self.root.parent, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "escapes"):
                from framex_agents.runtime import file_path
                file_path(self.root, relative)

    def test_engine_change_refused(self):
        other = self.root / "engine"
        other.write_bytes(b"different engine")
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            run(self.db, self.path, self.task, other)

    def test_rule_failure_and_action_budget(self):
        limited = run(self.db, self.path, self.task, BINARY, max_actions=1)
        self.assertNotEqual(limited["exit_code"], 0)
        self.assertFalse((self.root / "summary.txt").exists())
        self.assertEqual(run(self.db, self.path, self.task, BINARY)["exit_code"], 0)

    def test_stop_blocks_new_intents_but_retains_confirmed_receipts(self):
        reply = handle(self.db, self.task, self.request())
        with self.db:
            stop_task(self.db, self.task, "Explicit stop")
        self.assertEqual(handle(self.db, self.task, self.request())["output"], reply["output"])
        with self.assertRaisesRegex(ValueError, "stopped"):
            handle(self.db, self.task, self.request() | {"call": "newRead"})
        with self.assertRaisesRegex(ValueError, "stopped"):
            run(self.db, self.path, self.task, BINARY)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)

    def test_supervisor_lifeline_eof_blocks_admission(self):
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.close(write_fd)
        try:
            with patch.dict(os.environ, {"PRAXIS_LIFELINE_FD": str(read_fd)}):
                with self.assertRaisesRegex(ValueError, "stopped"):
                    handle(self.db, self.task, self.request())
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)
        finally:
            os.close(read_fd)

    def test_cleanup_failure_does_not_erase_execution_or_native_receipts(self):
        real_cleanup = tempfile.TemporaryDirectory.cleanup
        def failing_cleanup(directory):
            real_cleanup(directory)
            raise OSError("simulated cleanup failure")
        with patch("tempfile.TemporaryDirectory.cleanup", failing_cleanup):
            with self.assertRaisesRegex(OSError, "cleanup failure"):
                run(self.db, self.path, self.task, BINARY)
        self.assertTrue((self.root / "summary.txt").exists())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM calls WHERE reply IS NOT NULL").fetchone()[0], 3)
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='execution'").fetchone())
        receipt = self.db.execute("SELECT payload FROM events WHERE kind='native_receipts'").fetchone()
        self.assertIn("tool#completed", json.loads(receipt[0])["source"])


class RenameCompatibility(unittest.TestCase):
    def test_public_variable_names(self):
        code = ("import os, framex_agents.service;"
                "print(os.environ['PRAXIS_MODEL_TIMEOUT'], os.environ['PRAXIS_MODEL_THINK'])")
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"),
                   FRAMEX_AGENTS_MODEL_TIMEOUT="77", FRAMEX_AGENTS_MODEL_THINK="true", PRAXIS_MODEL_THINK="false")
        done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
        # The old explicit name wins over the new spelling; a new name fills a missing old one.
        self.assertEqual(done.stdout.split(), ["77", "false"])
        usage = subprocess.run([sys.executable, "-m", "framex_agents", "--help"], env=env, capture_output=True, text=True)
        self.assertEqual(usage.returncode, 0)
        self.assertIn("create,run,ask", usage.stdout)


if __name__ == "__main__":
    unittest.main()
