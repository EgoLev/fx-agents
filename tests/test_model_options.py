"""Model-call timeout and output-token override (--model-timeout, --model-output-tokens)."""
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_assistant as old
import test_responses as wire
from framex_agents import assistant, profiles, responses, runtime
from framex_agents.assistant import create_assistant
from framex_agents.providers import ModelConfig
from framex_agents.runtime import run

ROOT, BINARY, KEY = wire.ROOT, wire.BINARY, wire.KEY
CLEAN = {"PYTHONPATH": str(ROOT / "src")}


class OptionParsingTests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "framex_agents", *args, "tools"], capture_output=True,
                              text=True, env=CLEAN, timeout=60)

    def test_bounds_and_non_integers_exit_cleanly_with_one(self):
        for args in (["--model-timeout", "29"], ["--model-timeout", "601"], ["--model-timeout", "abc"],
                     ["--model-timeout", "1e3"], ["--model-output-tokens", "1023"],
                     ["--model-output-tokens", "32769"], ["--model-output-tokens", "4096.0"]):
            result = self.cli(*args)
            self.assertEqual(result.returncode, 1, (args, result.stderr))
            self.assertIn("FrameX-Agents model option:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
        for args in (["--model-timeout", "30"], ["--model-timeout", "600"],
                     ["--model-output-tokens", "1024"], ["--model-output-tokens", "32768"]):
            self.assertEqual(self.cli(*args).returncode, 0, args)

    def test_ask_refuses_a_task_timeout_shorter_than_the_effective_model_timeout_before_creating_a_task(self):
        import tempfile
        provider = CLEAN | {"FRAMEX_MODEL": "qwen3:8b"}
        # The flag, and a plain environment value without any flag, are both checked before the task exists.
        for flags, env in ((["--model-timeout", "300"], provider), ([], provider | {"PRAXIS_MODEL_TIMEOUT": "300"})):
            with tempfile.TemporaryDirectory() as directory:
                db = os.path.join(directory, "state.sqlite")
                result = subprocess.run([sys.executable, "-m", "framex_agents", "--db", db, "--binary", str(BINARY),
                                         *flags, "ask", "Say hello", "--workspace", directory],
                                        capture_output=True, text=True, env=env, timeout=60)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("needs --timeout of at least 310", result.stderr)
                with old.database(db) as handle:
                    self.assertEqual(handle.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_serve_refuses_model_options_and_a_raised_environment_timeout(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            config = os.path.join(directory, "missing.json")
            base = [sys.executable, "-m", "framex_agents", "--db", os.path.join(directory, "s.sqlite")]
            for flags, env in ((["--model-timeout", "300"], CLEAN), (["--model-output-tokens", "16384"], CLEAN),
                               ([], CLEAN | {"PRAXIS_MODEL_TIMEOUT": "300"})):
                result = subprocess.run([*base, *flags, "serve", "--config", config], capture_output=True,
                                        text=True, env=env, timeout=60)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("not supported with serve in this version; use ask/run", result.stderr)
                self.assertNotIn("300", result.stderr)
            # Without them serve proceeds as before (here to its own missing-config error).
            result = subprocess.run([*base, "serve", "--config", config], capture_output=True, text=True,
                                    env=CLEAN | {"PRAXIS_MODEL_TIMEOUT": "120"}, timeout=60)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("not supported with serve", result.stderr)

    def test_parse_returns_only_given_values(self):
        self.assertEqual(profiles.parse_overrides(None, None), {})
        self.assertEqual(profiles.parse_overrides("300", None), {"timeout_seconds": 300})
        self.assertEqual(profiles.parse_overrides(None, "16384"), {"max_output_tokens": 16384})
        for timeout, tokens in (("0", None), (" 300", None), ("+300", None), (None, "-1")):
            with self.assertRaises(ValueError):
                profiles.parse_overrides(timeout, tokens)


class ProfileOverrideTests(unittest.TestCase):
    def test_reference_profile_with_override_reaches_the_provider_configuration(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": KEY}, clear=True):
            profiles.activate("reference")
            profiles.apply_overrides({"timeout_seconds": 300})
            config = ModelConfig.environment()
            self.assertEqual((config.timeout_seconds, config.max_output_tokens), (300, 8192))
            profiles.apply_overrides({"max_output_tokens": 16384})
            self.assertEqual(ModelConfig.environment().max_output_tokens, 16384)

    def test_without_override_reference_and_plain_defaults_are_unchanged(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": KEY}, clear=True):
            profiles.activate("reference")
            profiles.apply_overrides({})
            config = ModelConfig.environment()
            self.assertEqual((config.timeout_seconds, config.max_output_tokens), (120, 8192))
        with patch.dict(os.environ, {"FRAMEX_MODEL": "qwen3:8b"}, clear=True):
            profiles.activate(None)
            profiles.apply_overrides({})
            config = ModelConfig.environment()
            self.assertEqual((config.provider, config.timeout_seconds, config.max_output_tokens), ("ollama", 60, 4096))

    def test_preset_environment_is_still_overwritten_by_the_profile(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": KEY, "PRAXIS_MODEL_TIMEOUT": "300",
                                     "PRAXIS_MODEL_OUTPUT_TOKENS": "16384"}, clear=True):
            profiles.activate("reference")
            config = ModelConfig.environment()
            self.assertEqual((config.timeout_seconds, config.max_output_tokens), (120, 8192))

    def test_provider_accepts_the_widened_bounds_only(self):
        base = {"provider": "openai", "model": "gpt-6-astra", "endpoint": "https://api.openai.com/v1/responses",
                "adapter_version": responses.ADAPTER, "effort": "medium", "timeout_seconds": 600, "max_output_tokens": 32768}
        ModelConfig(**base)
        for change in ({"timeout_seconds": 601}, {"max_output_tokens": 32769}):
            with self.assertRaises(ValueError):
                ModelConfig(**(base | change))


class RecordingAndResumeTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    serve = wire.ResponsesTests.serve

    def task(self, **kwargs):
        return create_assistant(self.db, "Read notes.txt and save out.json", BINARY, self.workspace,
                                provider_config=self.config, **kwargs)

    def config_of(self, task):
        return json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])

    def requests(self, task):
        return [json.loads(row[0])["provider"] for row in
                self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_request' ORDER BY seq", (task,))]

    def test_task_without_override_records_no_override_marker(self):
        self.serve([])
        config = self.config_of(self.task())
        self.assertNotIn("model_overrides", config)
        self.assertEqual((config["provider"]["timeout_seconds"], config["provider"]["max_output_tokens"]), (10, 512))

    def test_override_at_creation_is_recorded_and_used(self):
        received = self.serve([wire.contract(["notes.txt"], [])])[0]
        task = self.task(model_overrides={"timeout_seconds": 300, "max_output_tokens": 2048})
        config = self.config_of(task)
        self.assertEqual(config["model_overrides"], {"timeout_seconds": 300, "max_output_tokens": 2048})
        self.assertEqual((config["provider"]["timeout_seconds"], config["provider"]["max_output_tokens"]), (300, 2048))
        run(self.db, self.path, task, BINARY, max_actions=1, timeout=400)
        self.assertEqual(received[0]["max_output_tokens"], 2048)
        self.assertEqual(self.requests(task)[0]["max_output_tokens"], 2048)

    def test_resume_restores_recorded_values_and_a_resume_flag_wins_and_is_journalled(self):
        read = wire.envelope(wire.function("read_1", "read", path="notes.txt"))
        received = self.serve([wire.contract(["notes.txt"], ["out.json"]), read,
                               wire.envelope(wire.function("read_2", "read", path="notes.txt"))])[0]
        task = self.task(allow_write=True)
        run(self.db, self.path, task, BINARY, max_actions=1)
        first = len(received)
        self.assertEqual(received[0]["max_output_tokens"], 512)
        run(self.db, self.path, task, BINARY, max_actions=3, model_overrides={"max_output_tokens": 4096})
        self.assertGreater(len(received), first)
        self.assertEqual(received[first]["max_output_tokens"], 4096)
        events = [json.loads(row[0]) for row in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_overrides'", (task,))]
        self.assertEqual(events, [{"timeout_seconds": 10, "max_output_tokens": 4096}])
        self.assertEqual(self.requests(task)[-1]["max_output_tokens"], 4096)
        # A later resume without flags keeps the journalled values; the frozen configuration is untouched.
        before = len(received)
        run(self.db, self.path, task, BINARY, max_actions=6)
        self.assertGreater(len(received), before)
        self.assertEqual(received[before]["max_output_tokens"], 4096)
        self.assertNotIn("model_overrides", self.config_of(task))

    def test_host_timeout_follows_a_raised_model_timeout_and_refuses_a_short_task_timeout(self):
        self.serve([])
        task = self.task(model_overrides={"timeout_seconds": 300})
        with self.assertRaisesRegex(ValueError, "--timeout"):
            run(self.db, self.path, task, BINARY, timeout=180)
        seen = []
        with patch.object(runtime, "_run", lambda *args, **kw: seen.append(args[9]) or {"status": "seen"}):
            run(self.db, self.path, task, BINARY, timeout=400)
            plain = self.task()
            run(self.db, self.path, plain, BINARY, timeout=400)
        self.assertEqual(seen, [300 + runtime.MODEL_HOST_MARGIN, 120])

    def test_creation_refuses_a_short_run_timeout_for_the_effective_model_timeout(self):
        self.serve([])
        self.config = dict(self.config, timeout_seconds=300)
        with self.assertRaisesRegex(ValueError, "at least 310"):
            self.task(run_timeout=180)
        self.config = dict(self.config, timeout_seconds=10)
        with self.assertRaisesRegex(ValueError, "at least 310"):
            self.task(model_overrides={"timeout_seconds": 300}, run_timeout=180)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        self.task(model_overrides={"timeout_seconds": 300}, run_timeout=310)
        self.task(run_timeout=180)

    def test_a_refused_resume_leaves_no_override_event(self):
        self.serve([])
        task = self.task()
        with self.assertRaisesRegex(ValueError, "--timeout"):
            run(self.db, self.path, task, BINARY, timeout=180, model_overrides={"timeout_seconds": 300})
        with patch.object(runtime.sys, "executable", "/path with space/python"):
            with self.assertRaisesRegex(ValueError, "whitespace"):
                run(self.db, self.path, task, BINARY, timeout=400, model_overrides={"timeout_seconds": 300})
        self.assertIsNone(self.db.execute("SELECT 1 FROM events WHERE task=? AND kind='model_overrides'", (task,)).fetchone())
        self.assertEqual(json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?",
                                                    (task,)).fetchone()[0])["provider"]["timeout_seconds"], 10)

    def test_continuation_inherits_the_parent_override_unless_a_flag_is_given(self):
        self.serve([])
        parent = self.task(model_overrides={"timeout_seconds": 300})
        history = [{"role": "user", "text": "Earlier request"}]
        child = self.task(parent=parent, history=history)
        self.assertEqual(self.config_of(child)["model_overrides"], {"timeout_seconds": 300})
        self.assertEqual(self.config_of(child)["provider"]["timeout_seconds"], 300)
        other = self.task(parent=parent, history=history, model_overrides={"timeout_seconds": 200})
        self.assertEqual(self.config_of(other)["provider"]["timeout_seconds"], 200)
        # Per field: a child giving only the output cap keeps the parent's timeout.
        mixed = self.task(parent=parent, history=history, model_overrides={"max_output_tokens": 2048})
        self.assertEqual(self.config_of(mixed)["model_overrides"], {"timeout_seconds": 300, "max_output_tokens": 2048})
        self.assertEqual((self.config_of(mixed)["provider"]["timeout_seconds"],
                          self.config_of(mixed)["provider"]["max_output_tokens"]), (300, 2048))
        # A resume event of the parent is inherited too.
        resumed = self.task()
        with patch.object(runtime, "_run", lambda *args, **kw: runtime.event(self.db, resumed, "model_overrides",
                                                                             kw["model_overrides"]) or {}):
            run(self.db, self.path, resumed, BINARY, timeout=400, model_overrides={"timeout_seconds": 250})
        self.db.commit()
        child = self.task(parent=resumed, history=history, model_overrides={"max_output_tokens": 4096})
        self.assertEqual(self.config_of(child)["model_overrides"], {"timeout_seconds": 250, "max_output_tokens": 4096})
        plain = self.task()
        self.assertNotIn("model_overrides", self.config_of(self.task(parent=plain, history=history)))

    def test_overrides_need_a_model_provider_with_generation_options(self):
        self.serve([])
        with self.assertRaisesRegex(ValueError, "model override"):
            create_assistant(self.db, "Read my notes", BINARY, self.workspace, fixture=[{"kind": "answer", "text": "x"}],
                             model_overrides={"timeout_seconds": 300})
        fixture_task = create_assistant(self.db, "Read my notes", BINARY, self.workspace,
                                        fixture=[{"kind": "answer", "text": "x"}])
        with self.assertRaisesRegex(ValueError, "model override"):
            run(self.db, self.path, fixture_task, BINARY, model_overrides={"timeout_seconds": 300})
        legacy = {"provider": "openai", "model": "m", "endpoint": "https://api.openai.com/v1/chat/completions"}
        with self.assertRaisesRegex(ValueError, "model override"):
            assistant.check_overrides({"provider": legacy, "fixture": None}, {"timeout_seconds": 300})
        bound = {"provider": self.config, "fixture": None, "cost": {"max_output_tokens": 512}}
        assistant.check_overrides(bound, {"timeout_seconds": 300}, resume=True)
        assistant.check_overrides(bound, {"max_output_tokens": 512}, resume=True)
        with self.assertRaisesRegex(ValueError, "cost"):
            assistant.check_overrides(bound, {"max_output_tokens": 4096}, resume=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
