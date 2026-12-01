#!/usr/bin/env python3
"""Public CLI and model-profile contracts, with no live providers."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import profiles, runtime

BINARY = ROOT / ".venv/bin/framex"


class CLIProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "state.sqlite"

    def cli(self, *arguments):
        output = io.StringIO()
        argv = ["framex-agents", "--db", str(self.db), "--binary", str(BINARY), *arguments]
        connections = []
        database = runtime.database

        def tracked_database(*args, **kwargs):
            connection = database(*args, **kwargs)
            connections.append(connection)
            return connection

        try:
            with patch.object(sys, "argv", argv), patch.object(runtime, "database", tracked_database), \
                    redirect_stdout(output), redirect_stderr(io.StringIO()):
                runtime.main()
        finally:
            for connection in connections:
                connection.close()
        return json.loads(output.getvalue())

    def test_memory_profiles_never_implicitly_load_a_provider_key(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(profiles, "load_key", side_effect=AssertionError("unexpected credential read")):
            for profile in ("personal", "reference", "work-profile"):
                initialized = self.cli("memory", "init", profile, "--key", "style=single")
                self.assertEqual(initialized["profile"], profile)
                shown = self.cli("memory", "show", profile)
                self.assertEqual(shown["memory"]["states"], {"style": "unknown"})
                self.assertNotIn("OPENAI_API_KEY", os.environ)

    def test_explicit_model_profile_stays_separate_from_memory_profile(self):
        with patch.object(profiles, "activate") as activate:
            result = self.cli("--profile", "reference", "--env-file", "selected.env", "memory", "init", "personal", "--key", "style=single")
        activate.assert_called_once_with("reference", "selected.env")
        self.assertEqual(result["profile"], "personal")

    def test_env_file_still_requires_explicit_model_profile(self):
        with patch.object(profiles, "load_key", side_effect=AssertionError("unexpected credential read")):
            with self.assertRaises(SystemExit) as raised:
                self.cli("--env-file", "selected.env", "memory", "init", "personal", "--key", "style=single")
        self.assertEqual(raised.exception.code, 1)
        self.assertFalse(self.db.exists())



if __name__ == "__main__":
    unittest.main()
