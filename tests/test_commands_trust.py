"""Workspace trust: model-authored code runs only in a workspace the user trusted from the CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
import framex  # noqa: E402
from framex_agents import commands
from framex_agents.assistant import create_assistant
from test_commands_policy import CODE, CODE_RUN, SANDBOXED, SCRIPT, BINARY, run_action

WRITE = {"kind": "write", "path": "t.sh", "text": SCRIPT}


class TrustTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def create(self, fixture, workspace=None, **kwargs):
        path = self.root / "code.json"
        path.write_text(json.dumps(CODE))
        commands.register(self.db, path)
        return create_assistant(self.db, "Run the command", BINARY, workspace or self.workspace, fixture=fixture,
                                allow_write=True, allow_commands=["code"], **kwargs)

    def cli(self, *args, input=None):
        env = dict(os.environ)
        return subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path), *args],
                              input=input, capture_output=True, text=True, env=env, cwd=ROOT / "src", timeout=60)

    def test_untrusted_workspace_asks_with_trust_command(self):
        task = self.create([old.first(WRITE), CODE_RUN, old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("framex-agents trust", result["answer"])
        self.assertFalse(self.calls(task, "_praxis_run"))

    @SANDBOXED
    def test_trusted_workspace_runs_model_code(self):
        identifier = commands.trust(self.db, self.workspace)
        task = self.create([old.first(WRITE), CODE_RUN, old.finish()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        runs = [json.loads(c["reply"]) for c in self.calls(task, "_praxis_run")]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["output"]["stdout"], "ran\n")
        self.assertEqual(runs[0]["evidence"]["trustId"], identifier)

    @SANDBOXED
    def test_untrusted_need_records_null_trust_id(self):
        (self.workspace / "t.sh").write_text(SCRIPT)
        task = self.create([old.first(CODE_RUN), old.finish()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertIsNone(json.loads(self.calls(task, "_praxis_run")[0]["reply"])["evidence"]["trustId"])

    @SANDBOXED
    def test_untrust_between_runs_stops_second(self):
        commands.trust(self.db, self.workspace)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import os, sqlite3, time\n"
            "import framex_agents.command_runner as runner\n"
            "real = runner.execute_run\n"
            "def wrapped(*a, **k):\n"
            "    out = real(*a, **k)\n"
            "    db = sqlite3.connect(os.environ['TRUST_DB'], timeout=10)\n"
            "    with db:\n"
            "        db.execute('UPDATE workspace_trust SET revoked=? WHERE revoked IS NULL', (time.time(),))\n"
            "    db.close()\n"
            "    return out\n"
            "runner.execute_run = wrapped\n")
        patcher = mock.patch.dict(os.environ, {
            "PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"], "TRUST_DB": str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        task = self.create([old.first(WRITE), {"kind": "write", "path": "u.sh", "text": "echo two\n"},
                            CODE_RUN, run_action("code", script="u.sh"), old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("framex-agents trust", result["answer"])
        self.assertEqual(len(self.calls(task, "_praxis_run")), 1)
        self.assertEqual(commands.trusted(self.db, self.workspace), None)

    def test_trust_matches_resolved_path_only(self):
        identifier = commands.trust(self.db, self.workspace)
        link = self.root / "ws-link"
        link.symlink_to(self.workspace)
        sibling = self.root / "ws2"
        sibling.mkdir()
        self.assertEqual(commands.trusted(self.db, link), identifier)
        self.assertEqual(commands.trust(self.db, link), identifier)
        self.assertIsNone(commands.trusted(self.db, sibling))
        self.assertTrue(commands.untrust(self.db, link))
        self.assertIsNone(commands.trusted(self.db, self.workspace))
        self.assertFalse(commands.untrust(self.db, self.workspace))

    def test_prose_cannot_trust(self):
        task = self.create([old.first(WRITE), CODE_RUN, old.finish()])
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")
        child = create_assistant(self.db, "I trust this folder", BINARY, self.workspace, parent=task,
                                 fixture=[old.first(CODE_RUN), old.finish()], allow_write=True, allow_commands=["code"])
        result = self.run_task(child)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIsNone(commands.trusted(self.db, self.workspace))

    def test_cli_trust_requires_confirmation(self):
        self.db.close()
        ws = str(self.workspace)
        no = self.cli("trust", ws, input="n\n")
        self.assertEqual(no.returncode, 0, no.stderr)
        self.assertIn("untrust", no.stdout)
        self.assertEqual(json.loads(self.cli("trust", "--list").stdout), [])
        yes = self.cli("trust", ws, "--yes")
        self.assertEqual(yes.returncode, 0, yes.stderr)
        listed = json.loads(self.cli("trust", "--list").stdout)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["workspace"], str(self.workspace.resolve()))
        self.assertIsNone(listed[0]["revoked"])
        self.assertTrue(json.loads(self.cli("untrust", ws).stdout)["untrusted"])
        self.assertIsNotNone(json.loads(self.cli("trust", "--list").stdout)[0]["revoked"])

    def test_run_refused_when_state_db_inside_workspace(self):
        (self.root / "t.sh").write_text("echo ran > marker.txt\n")
        task = self.create([old.first(CODE_RUN), {"kind": "blocked", "text": "Refused"}], workspace=self.root)
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        runs = [json.loads(c["reply"]) for c in self.calls(task, "_praxis_run")]
        self.assertEqual(len(runs), 1)
        self.assertFalse(runs[0]["ok"])
        self.assertIn("state database", runs[0]["error"])
        self.assertFalse((self.root / "marker.txt").exists())

    def test_non_code_run_also_refused_when_state_db_inside_workspace(self):
        from test_commands_policy import COPY, COPY_RUN
        path = self.root / "copy.json"
        path.write_text(json.dumps(COPY))
        commands.register(self.db, path)
        (self.root / "notes.txt").write_text("x")
        task = create_assistant(self.db, "Copy", BINARY, self.root, fixture=[old.first(COPY_RUN), {"kind": "blocked", "text": "Refused"}],
                                allow_commands=["copy"])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse((self.root / "copy.txt").exists())

    def test_trust_refused_when_state_db_inside_workspace(self):
        with self.assertRaisesRegex(ValueError, "--db"):
            commands.trust(self.db, self.root)
        self.assertEqual(commands.trust_list(self.db), [])
        self.db.close()
        refused = self.cli("trust", str(self.root), "--yes")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--db", refused.stderr + refused.stdout)

    @SANDBOXED
    def test_sandbox_denies_writes_to_protected_directory(self):
        from framex_agents import command_runner as runner
        protected = self.workspace / "state"
        protected.mkdir()
        spec = {"descriptor": dict(CODE, argv=["-c", "echo x > state/a; echo y > ok.txt"], program="/bin/sh"), "sha256": "x",
                "program_sha256": commands.program_hash(Path("/bin/sh"))}
        result, _ = runner.execute_run(spec, ["/bin/sh", "-c", "echo x > state/a; echo y > ok.txt"], self.workspace,
                                       protected=[protected])
        self.assertFalse((protected / "a").exists())
        self.assertTrue((self.workspace / "ok.txt").exists())

    def test_untrust_between_measurement_and_execution_refuses(self):
        commands.trust(self.db, self.workspace)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import os, sqlite3, time\n"
            "import framex_agents.commands as c\n"
            "real = c.effective_timeout\n"
            "def wrapped(*a, **k):\n"
            "    db = sqlite3.connect(os.environ['TRUST_DB'], timeout=10)\n"
            "    with db:\n"
            "        db.execute('UPDATE workspace_trust SET revoked=? WHERE revoked IS NULL', (time.time(),))\n"
            "    db.close()\n"
            "    return real(*a, **k)\n"
            "c.effective_timeout = wrapped\n")
        patcher = mock.patch.dict(os.environ, {
            "PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"], "TRUST_DB": str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        task = self.create([old.first(WRITE), CODE_RUN, {"kind": "blocked", "text": "Refused"}])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        run = json.loads(self.calls(task, "_praxis_run")[0]["reply"])
        self.assertFalse(run["ok"])
        self.assertIn("trust", run["error"])

    def test_active_trust_is_unique_in_storage(self):
        import sqlite3
        identifier = commands.trust(self.db, self.workspace)
        self.assertEqual(commands.trust(self.db, self.workspace), identifier)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self.db.execute("INSERT INTO workspace_trust VALUES('dup',?,1,NULL,'u')", (str(self.workspace.resolve()),))
        commands.untrust(self.db, self.workspace)
        self.assertNotEqual(commands.trust(self.db, self.workspace), identifier)
        self.assertEqual(len(commands.trust_list(self.db)), 2)

    def test_cli_rejects_missing_workspace_before_prompt_and_eof_is_no(self):
        self.db.close()
        missing = self.cli("trust", str(self.root / "nope"), input="y\n")
        self.assertNotEqual(missing.returncode, 0)
        self.assertNotIn("[y/N]", missing.stdout)
        eof = self.cli("trust", str(self.workspace), input="")
        self.assertEqual(eof.returncode, 0, eof.stderr)
        self.assertEqual(json.loads(self.cli("trust", "--list").stdout), [])

    def case_variant_state(self):
        from framex_agents.runtime import database
        base = self.root / "ws"
        (base / ".framex-agents").mkdir(parents=True)
        variant = self.root / "WS"
        if not variant.exists():
            self.skipTest("file system is case-sensitive")
        return database(base / ".framex-agents" / "state.sqlite"), base, variant

    def test_case_variant_workspace_still_counts_as_containing_state_db(self):
        db, base, variant = self.case_variant_state()
        self.addCleanup(db.close)
        self.assertTrue(commands.state_inside(db, variant))
        with self.assertRaisesRegex(ValueError, "--db"):
            commands.trust(db, variant)

    def test_case_variant_protected_path_still_denies_write(self):
        from framex_agents import command_runner as runner
        _, base, variant = self.case_variant_state()
        state = base / ".framex-agents" / "state.sqlite"
        before = state.read_bytes()
        shell = "echo x >> .framex-agents/state.sqlite; echo y > ok.txt"
        spec = {"descriptor": dict(CODE, argv=["-c", shell], program="/bin/sh"), "sha256": "x",
                "program_sha256": commands.program_hash(Path("/bin/sh"))}
        runner.execute_run(spec, ["/bin/sh", "-c", shell], variant, protected=[base / ".framex-agents"])
        self.assertEqual(state.read_bytes(), before)
        self.assertTrue((base / "ok.txt").exists())

    def test_trust_leaves_callers_open_transaction_alone(self):
        self.db.execute("CREATE TABLE IF NOT EXISTS scratch(x)")
        self.db.commit()
        self.db.execute("INSERT INTO scratch VALUES(1)")
        self.assertTrue(self.db.in_transaction)
        commands.trust(self.db, self.workspace)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM scratch").fetchone()[0], 0)



class ToolchainTests(unittest.TestCase):
    """Final review I1: nothing a run executes or reads as code, nor the agent itself, may lie inside the workspace."""
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def descriptor(self, **changes):
        return {"version": commands.VERSION, "name": "hello", "description": "Say hello.", "program": "/bin/echo",
                "argv": ["hello"], "arguments": {}, "runs_workspace_code": False, "timeout_seconds": 10,
                "output_bytes": 4096} | changes

    def attempt(self, descriptor):
        path = self.root / "hello.json"
        path.write_text(json.dumps(descriptor))
        commands.register(self.db, path)
        task = create_assistant(self.db, "Say hello", BINARY, self.workspace,
                                fixture=[old.first(run_action("hello")), {"kind": "blocked", "text": "Refused"}],
                                allow_commands=["hello"])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        return task

    def feedback(self, task):
        return [json.loads(c["reply"])["output"]["text"] for c in self.calls(task, "_praxis_feedback")]

    def assert_refused_before_run(self, descriptor, text):
        task = self.attempt(descriptor)
        self.assertFalse(self.calls(task, "_praxis_run"))
        self.assertEqual(len(self.feedback(task)), 1, self.feedback(task))
        self.assertIn(text, self.feedback(task)[0])

    def test_program_folder_inside_workspace_is_refused(self):
        # The operator registered the project's .venv interpreter: the model could plant sitecustomize.py.
        venv = self.workspace / ".venv/bin"
        venv.mkdir(parents=True)
        program = venv / "echo"
        program.write_bytes(Path("/bin/echo").read_bytes())
        program.chmod(0o755)
        self.assert_refused_before_run(self.descriptor(program=str(program)), "lies inside the workspace")

    def test_symlinked_program_with_folder_inside_workspace_is_refused(self):
        venv = self.workspace / ".venv/bin"
        venv.mkdir(parents=True)
        (venv / "echo").symlink_to("/bin/echo")
        self.assert_refused_before_run(self.descriptor(program=str(venv / "echo")), "the program's folder")

    def test_extra_read_inside_workspace_is_refused_also_before_it_exists(self):
        self.assert_refused_before_run(self.descriptor(extra_read=[str(self.workspace / "tools/lib")]), "extra_read")

    def test_path_entry_inside_workspace_is_refused(self):
        self.assert_refused_before_run(self.descriptor(path="/usr/bin:/bin:" + str(self.workspace / "bin")), "PATH folder")
        for value in ("/usr/bin::/bin", "/usr/bin:bin", "/usr/bin:"):
            with self.subTest(path=value):
                self.assertIn("empty or relative", commands.toolchain_inside(self.descriptor(path=value), self.workspace))

    def test_interpreter_binary_and_agent_code_inside_workspace(self):
        self.assertIsNone(commands.toolchain_inside(self.descriptor(), self.workspace))
        python = self.workspace / "py/bin/python3"
        with mock.patch.object(sys, "executable", str(python)):
            self.assertIn("Python interpreter", commands.toolchain_inside(self.descriptor(), self.workspace))
        with mock.patch.dict(os.environ, {"PRAXIS_BINARY": str(self.workspace / "framex")}):
            self.assertIn("FrameX binary", commands.toolchain_inside(self.descriptor(), self.workspace))
        self.assertIn("FrameX-Agents code", commands.toolchain_inside(self.descriptor(), ROOT / "src"))
        self.assertIn("FrameX code", commands.toolchain_inside(self.descriptor(), Path(framex.__file__).resolve().parent.parent))

    def test_perform_refuses_with_failed_receipt(self):
        # The measurement check is disabled in the host: execution itself still refuses, as a failed receipt.
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import framex_agents.commands as c\noriginal = c.measurement\n"
            "def measurement(*args, **kwargs):\n    saved, c.toolchain_inside = c.toolchain_inside, lambda d, w: None\n"
            "    try:\n        return original(*args, **kwargs)\n    finally:\n        c.toolchain_inside = saved\n"
            "c.measurement = measurement\n")
        patcher = mock.patch.dict(os.environ, {"PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)
        task = self.attempt(self.descriptor(extra_read=[str(self.workspace / "tools")]))
        runs = [json.loads(c["reply"]) for c in self.calls(task, "_praxis_run")]
        self.assertEqual(len(runs), 1)
        self.assertFalse(runs[0]["ok"])
        self.assertIn("lies inside the workspace", runs[0]["error"])
        self.assertFalse(self.db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone())

if __name__ == "__main__":
    unittest.main()
