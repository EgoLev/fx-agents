"""Run action: pinned catalog, task grants, native control, provenance and sandboxed execution."""
import hashlib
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
from framex_agents import catalog, command_runner, commands, cooperation as cp
from framex_agents.assistant import create_assistant
from framex_agents.runtime import run

BINARY = ROOT / ".venv/bin/framex"
PDF = {"version": commands.VERSION, "name": "pdf", "description": "Convert a Markdown file to PDF.",
       "program": "/bin/cp", "argv": ["{input}", "{output}"],
       "arguments": {"input": {"kind": "path", "suffix": [".md"], "exists": True},
                     "output": {"kind": "path", "suffix": [".pdf"], "exists": False}},
       "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
RUN = {"kind": "run", "command": "pdf", "arguments": '{"input":"notes.md","output":"notes.pdf"}'}
FLAGS = [dict(with_retrieval=r, with_sessions=s, with_mcp=m, with_mcp_write=w)
         for r in (False, True) for s in (False, True) for m in (False, True) for w in (False, True)]


SANDBOXED = unittest.skipIf(command_runner.sandbox_kind() is None, "no sandbox tool")


class CatalogTests(unittest.TestCase):
    def test_existing_manifests_unchanged(self):
        self.assertEqual(catalog.manifest()["version"], "praxis-actions-8")
        self.assertNotIn("run", catalog.specs(catalog.manifest()))
        for value in (catalog._V1, catalog._V2, catalog._V3, catalog._V4, catalog._V5, catalog._V6, catalog._V7):
            catalog.validate_pinned(value)
        for flags in FLAGS:
            value = catalog.manifest(**flags)
            catalog.validate_pinned(value)
            self.assertNotIn("run", catalog.specs(value))
            self.assertNotIn("+commands", value["version"])

    def test_commands_manifest_version_and_pin(self):
        value = catalog.manifest(with_commands=True)
        self.assertEqual(value["version"], "praxis-actions-8+commands-1")
        catalog.validate_pinned(value)
        spec = catalog.specs(value)["run"]
        self.assertEqual((spec["host_tool"], spec["capability"], spec["effect"], spec["scope"]),
                         ("_praxis_run", "workspace.run", "execute", "workspace"))
        self.assertEqual(spec["input"]["fields"]["command"]["max_utf8_bytes"], 64)
        self.assertEqual(spec["input"]["fields"]["arguments"]["max_utf8_bytes"], 8192)
        self.assertEqual(spec["output"], {"exit_code": "integer", "timed_out": "boolean", "seconds": "string",
                                          "stdout": "string", "stderr": "string", "changed": "string",
                                          "changed_count": "integer", "rows": "rows"})
        for flags in FLAGS:
            base = catalog.manifest(**flags)
            combined = catalog.manifest(with_commands=True, **flags)
            self.assertEqual(combined["version"], base["version"] + "+commands-1")
            self.assertEqual(combined["actions"][:-1], base["actions"])
            self.assertEqual(combined["actions"][-1]["name"], "run")
            catalog.validate_pinned(combined)
        changed = catalog.manifest(with_commands=True)
        changed["actions"][-1]["capability"] = "workspace.read"
        with self.assertRaises(ValueError):
            catalog.validate_pinned(changed)

    def test_run_output_rows_kind(self):
        good = {"exit_code": 0, "timed_out": False, "seconds": "0.1", "stdout": "", "stderr": "", "changed": "[]",
                "changed_count": 1, "rows": [{"changedPath": "notes.pdf"}]}
        catalog.validate_output("_praxis_run", good)
        for bad in ({"rows": [{"changedPath": 1}]}, {"rows": "notes.pdf"}, {"rows": [["notes.pdf"]]},
                    {"rows": [{"changedPath": {"x": "y"}}]}, {"exit_code": None}):
            with self.assertRaises(ValueError):
                catalog.validate_output("_praxis_run", good | bad)
        catalog.validate_input("_praxis_run", {"command": "pdf", "arguments": "{}"})
        with self.assertRaises(ValueError):
            catalog.validate_input("_praxis_run", {"command": "x" * 65, "arguments": "{}"})


class TaskTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def register(self):
        (self.workspace / "notes.md").write_text("# Notes")
        path = self.root / "pdf.json"
        path.write_text(json.dumps(PDF))
        return commands.register(self.db, path)

    def config(self, task):
        return json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])

    def contexts(self, task):
        return [json.loads(r[0])["content"] for r in
                self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]

    def test_run_not_offered_without_grant(self):
        self.register()
        for version, actions in ((None, [old.first(RUN), old.first({"kind": "blocked", "text": "No permission"})]),
                                 (cp.VERSION, [{"inputs": [], "outputs": []}, RUN, {"kind": "respond", "blocker": "No permission"}])):
            with self.subTest(version=version):
                task = create_assistant(self.db, "Convert notes.md to PDF", BINARY, self.workspace,
                                        fixture=actions, dialogue_version=version)
                result = self.run_task(task)
                self.assertEqual(result["status"], "blocked", result)
                self.assertFalse(self.calls(task, "_praxis_run"))
                feedback = self.calls(task, "_praxis_feedback")
                self.assertEqual(len(feedback), 1)
                self.assertIn("Unknown action", json.loads(feedback[0]["reply"])["output"]["text"])
                config = self.config(task)
                self.assertNotIn("commands", config)
                self.assertNotIn("workspace.run", config["capability_grants"])
                self.assertEqual(config["tool_manifest"]["version"].split("+")[0], config["tool_manifest"]["version"])
                for context in self.contexts(task):
                    self.assertNotIn("commands", context)
                    if "policy" in context:
                        self.assertNotIn("run", context["policy"]["available_action_kinds"])
                    if "tools" in context and version == cp.VERSION:
                        self.assertNotIn("run", context["tools"])

    def test_unknown_command_name_refused_at_creation(self):
        self.register()
        before = self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "unknown command"):
            create_assistant(self.db, "Convert", BINARY, self.workspace, fixture=[old.first(old.finish())],
                             allow_commands=["nope"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], before)

    @SANDBOXED
    def test_granted_run_is_offered_through_every_adapter_and_executes(self):
        registered = self.register()
        for version, actions in ((None, [old.first(RUN), old.first({"kind": "blocked", "text": "Stop"})]),
                                 (cp.VERSION, [{"inputs": [], "outputs": []}, RUN, {"kind": "respond", "blocker": "Stop"}])):
            with self.subTest(version=version):
                (self.workspace / "notes.pdf").unlink(missing_ok=True)
                task = create_assistant(self.db, "Convert notes.md to PDF", BINARY, self.workspace,
                                        fixture=actions, dialogue_version=version, allow_commands=["pdf"])
                config = self.config(task)
                self.assertEqual(config["commands"]["commands"]["pdf"]["sha256"], registered["sha256"])
                self.assertIn("workspace.run", config["capability_grants"])
                self.assertTrue(config["tool_manifest"]["version"].endswith("+commands-1"))
                result = self.run_task(task)
                # Task 4: native rules admit the run and the host executes it in the sandbox.
                self.assertEqual(result["status"], "blocked", result)
                runs = self.calls(task, "_praxis_run")
                self.assertEqual(len(runs), 1)
                self.assertTrue(json.loads(runs[0]["reply"])["ok"], runs[0]["reply"])
                self.assertEqual((self.workspace / "notes.pdf").read_text(), "# Notes")
                contexts = self.contexts(task)
                action = [c for c in contexts if c.get("phase", "action") == "action"][0]
                self.assertIn("run", action["policy"]["available_action_kinds"])
                self.assertEqual(action["commands"]["commands"], [{
                    "name": "pdf", "description": PDF["description"], "arguments": PDF["arguments"],
                    "runs_workspace_code": False}])
                if version == cp.VERSION:
                    names = {f["function"]["name"] for f in cp.functions(action, config["tool_manifest"])}
                    self.assertIn("run", names)
                    from framex_agents import responses
                    self.assertIn("run", {f["name"] for f in responses.functions(action, config["tool_manifest"])})
                    self.assertIn("run", config["prompt"]["action"])
                else:
                    self.assertIn('"kind": "run"', config["prompt"])

    def test_cli_allow_command_pins_descriptor(self):
        path = self.root / "pdf.json"
        path.write_text(json.dumps(PDF))
        (self.workspace / "notes.md").write_text("# Notes")
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY)]
        added = subprocess.run(base + ["command", "add", str(path)], capture_output=True, text=True, timeout=20)
        self.assertEqual(added.returncode, 0, added.stderr)
        sha = json.loads(added.stdout)["sha256"]
        script = self.root / "actions.json"
        script.write_text(json.dumps([old.first(old.finish("Ready"))]))
        missing = subprocess.run(base + ["ask", "Convert", "--workspace", str(self.workspace), "--allow-command", "nope",
                                         "--fixture", str(script)], capture_output=True, text=True, timeout=20)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("unknown command", missing.stderr)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        result = subprocess.run(base + ["ask", "Convert", "--workspace", str(self.workspace), "--allow-command", "pdf",
                                        "--fixture", str(script)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        task = result.stdout.splitlines()[0].removeprefix("Task: ")
        config = self.config(task)
        self.assertEqual(config["commands"]["commands"]["pdf"]["sha256"], sha)
        self.assertIn("workspace.run", config["capability_grants"])


COPY = {"version": commands.VERSION, "name": "copy", "description": "Copy a text file.",
        "program": "/bin/cp", "argv": ["{source}", "{target}"],
        "arguments": {"source": {"kind": "path", "suffix": [".txt"], "exists": True},
                      "target": {"kind": "path", "suffix": [".txt"], "exists": False}},
        "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
CODE = {"version": commands.VERSION, "name": "code", "description": "Run a workspace shell script.",
        "program": "/bin/sh", "argv": ["{script}"],
        "arguments": {"script": {"kind": "path", "suffix": [".sh"], "exists": True}},
        "runs_workspace_code": True, "timeout_seconds": 10, "output_bytes": 4096}
FAIL = {"version": commands.VERSION, "name": "test-fail", "description": "A test that always fails.",
        "program": "/bin/sh", "argv": ["-c", "echo failing >&2; exit 1"], "arguments": {},
        "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
GIT = {"version": commands.VERSION, "name": "git-status", "description": "Show the Git status.",
       "program": "/usr/bin/git", "argv": ["status", "--short"], "arguments": {},
       "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}


def run_action(command, **arguments):
    return {"kind": "run", "command": command, "arguments": json.dumps(arguments)}


COPY_RUN = run_action("copy", source="notes.txt", target="copy.txt")
CODE_RUN = run_action("code", script="t.sh")
FAIL_RUN = run_action("test-fail")
SCRIPT = "echo ran\n"
RESET = {"version": commands.VERSION, "name": "reset", "description": "Reset a.txt.",
         "program": "/bin/sh", "argv": ["-c", "echo reset > a.txt"], "arguments": {},
         "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
REMOVE = {"version": commands.VERSION, "name": "remove", "description": "Remove a text file.",
          "program": "/bin/rm", "argv": ["{target}"],
          "arguments": {"target": {"kind": "path", "suffix": [".txt"], "exists": True}},
          "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
RESET_COPY = {"version": commands.VERSION, "name": "rewrite", "description": "Rewrite copy.txt.",
              "program": "/bin/sh", "argv": ["-c", "echo two > copy.txt"], "arguments": {},
              "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
SLEEP = {"version": commands.VERSION, "name": "sleep", "description": "Wait.",
         "program": "/bin/sh", "argv": ["-c", "sleep 30"], "arguments": {},
         "runs_workspace_code": False, "timeout_seconds": 60, "output_bytes": 4096}


class ControlTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def register(self, *descriptors):
        for descriptor in descriptors:
            path = self.root / (descriptor["name"] + ".json")
            path.write_text(json.dumps(descriptor))
            commands.register(self.db, path)

    def create(self, fixture, **kwargs):
        return create_assistant(self.db, "Run the command", BINARY, self.workspace, fixture=fixture, **kwargs)

    def replies(self, task, tool):
        return [json.loads(c["reply"]) for c in self.calls(task, tool)]

    def use_hook(self, hook):
        patcher = mock.patch.dict(os.environ, {"PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)

    def recorded(self, task):
        return [((context.get("policy") or {}).get("work_state") or {}).get("recorded_outputs") for context in self.contexts(task)]

    def contexts(self, task):
        return [json.loads(r[0])["content"] for r in
                self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]

    def feedback(self, task):
        return [r["output"]["text"] for r in self.replies(task, "_praxis_feedback")]

    def assert_settled(self, task):
        self.assertFalse(self.db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone())

    @SANDBOXED
    def test_valid_run_executes_and_records_receipt(self):
        self.register(COPY)
        task = self.create([old.first(COPY_RUN), old.finish()], allow_commands=["copy"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        runs = self.replies(task, "_praxis_run")
        self.assertEqual(len(runs), 1)
        self.assertTrue(runs[0]["ok"], runs[0])
        output = runs[0]["output"]
        self.assertEqual((output["exit_code"], output["timed_out"], output["changed_count"]), (0, False, 1))
        self.assertEqual([c["path"] for c in json.loads(output["changed"])], ["copy.txt"])
        self.assertEqual(output["rows"], [{"changedPath": "copy.txt"}])
        self.assertIsInstance(output["seconds"], str)
        self.assertEqual((self.workspace / "copy.txt").read_text(), "Original research notes")
        evidence = runs[0]["evidence"]
        self.assertEqual(evidence["argv"], ["/bin/cp", "./notes.txt", "./copy.txt"])
        for key in ("stdout_bytes", "stderr_bytes", "signal", "escaped_processes", "sandbox"):
            self.assertIn(key, evidence)
        self.assert_settled(task)

    def test_invalid_arguments_are_feedback(self):
        self.register(COPY)
        bad = run_action("copy", source="../x.txt", target="copy.txt")
        with self.assertRaises(ValueError) as caught:
            commands.expand(COPY, self.workspace, bad["arguments"])
        task = self.create([old.first(bad), {"kind": "blocked", "text": "Cannot"}], allow_commands=["copy"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        self.assertFalse(self.calls(task, "_praxis_run"))
        self.assertEqual(len(self.feedback(task)), 1)
        self.assertIn(str(caught.exception), self.feedback(task)[0])

    def test_unselected_command_is_feedback(self):
        self.register(COPY, FAIL)
        task = self.create([old.first(FAIL_RUN), {"kind": "blocked", "text": "Cannot"}], allow_commands=["copy"])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_run"))
        self.assertEqual(self.feedback(task), ["Choose a command selected for this task."])

    @SANDBOXED
    def test_code_command_without_model_files_runs(self):
        self.register(CODE)
        (self.workspace / "t.sh").write_text(SCRIPT)
        task = self.create([old.first(CODE_RUN), old.finish()], allow_commands=["code"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        runs = self.replies(task, "_praxis_run")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["output"]["stdout"], "ran\n")

    def test_code_command_after_model_write_awaits_user(self):
        self.register(CODE)
        task = self.create([old.first({"kind": "write", "path": "t.sh", "text": SCRIPT}), CODE_RUN, old.finish()],
                           allow_write=True, allow_commands=["code"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("t.sh", result["answer"])
        self.assertIn("framex-agents trust", result["answer"])
        self.assertFalse(self.calls(task, "_praxis_run"))
        self.assert_settled(task)

    def write_in_task_a(self):
        task = self.create([old.first({"kind": "write", "path": "t.sh", "text": SCRIPT}), old.finish()],
                           allow_write=True, allow_commands=["code"])
        self.assertEqual(self.run_task(task)["status"], "completed")

    @SANDBOXED
    def test_user_changed_model_file_no_longer_counts(self):
        self.register(CODE)
        self.write_in_task_a()
        (self.workspace / "t.sh").write_text("echo user\n")
        task = self.create([old.first(CODE_RUN), old.finish()], allow_commands=["code"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.replies(task, "_praxis_run")[0]["output"]["stdout"], "user\n")

    def test_model_file_from_earlier_task_counts(self):
        self.register(CODE)
        self.write_in_task_a()
        task = self.create([old.first(CODE_RUN), old.finish()], allow_commands=["code"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("t.sh", result["answer"])
        self.assertFalse(self.calls(task, "_praxis_run"))

    def test_model_authored_measure(self):
        self.register(CODE)
        self.write_in_task_a()
        (self.workspace / "other.sh").write_text("echo user\n")
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["t.sh"])
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "t.sh").write_text("echo user\n")
        self.assertEqual(commands.model_authored(self.db, other), [])
        # Ruling 16: identical content counts in any workspace and under any name (fails closed).
        (self.workspace / "other.sh").write_text(SCRIPT)
        (other / "t.sh").write_text(SCRIPT)
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["other.sh", "t.sh"])
        self.assertEqual(commands.model_authored(self.db, other), ["t.sh"])

    @SANDBOXED
    def test_unchanged_repeat_is_rejected_then_stalls(self):
        self.register(FAIL)
        task = self.create([old.first(FAIL_RUN), FAIL_RUN, FAIL_RUN, old.finish()], allow_commands=["test-fail"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "repair_stalled", result)
        runs = self.replies(task, "_praxis_run")
        self.assertEqual(len(runs), 1)
        self.assertEqual((runs[0]["output"]["exit_code"], runs[0]["output"]["stderr"]), (1, "failing\n"))
        feedback = self.feedback(task)
        self.assertEqual(len(feedback), 1)
        self.assertIn("changes nothing", feedback[0])
        self.assert_settled(task)

    def test_repeat_after_a_change_runs(self):
        self.register(FAIL)
        task = self.create([old.first(FAIL_RUN), {"kind": "write", "path": "fix.txt", "text": "fix"}, FAIL_RUN, old.finish()],
                           allow_write=True, allow_commands=["test-fail"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_run")), 2)
        self.assertFalse(self.feedback(task))

    def test_refused_run_is_failed_receipt_not_uncertain(self):
        self.register(COPY)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import framex_agents.command_runner as runner\nrunner.sandbox_kind = lambda: None\n")
        self.use_hook(hook)
        task = self.create([old.first(COPY_RUN), {"kind": "blocked", "text": "No sandbox"}], allow_commands=["copy"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        self.assert_settled(task)
        runs = self.replies(task, "_praxis_run")
        self.assertEqual(len(runs), 1)
        self.assertFalse(runs[0]["ok"])
        self.assertIn("no sandbox tool", runs[0]["error"])
        self.assertFalse((self.workspace / "copy.txt").exists())
        contexts = [json.loads(r[0])["content"] for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]
        self.assertIn("no sandbox tool", json.dumps(contexts[-1]["observations"]))

    def run_events(self, task):
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='command_run' ORDER BY seq", (task,))]

    @SANDBOXED
    def test_untainted_code_run_outputs_need_no_trust(self):
        self.register(CODE)
        (self.workspace / "t.sh").write_text("mkdir -p cache; echo compiled > cache/t.pyc\n")
        (self.workspace / "u.sh").write_text("echo second\n")
        task = self.create([old.first(CODE_RUN), run_action("code", script="u.sh"), old.finish()], allow_commands=["code"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_run")), 2)
        self.assertEqual([e["tainted"] for e in self.run_events(task)], [False, False])
        self.assertEqual(commands.model_authored(self.db, self.workspace), [])

    @SANDBOXED
    def test_run_copy_of_model_file_stays_model_authored(self):
        self.register(COPY, CODE)
        (self.workspace / "t.sh").write_text(SCRIPT)
        task = self.create([old.first({"kind": "write", "path": "a.txt", "text": "model"}),
                            run_action("copy", source="a.txt", target="b.txt"), CODE_RUN, old.finish()],
                           allow_write=True, allow_commands=["copy", "code"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("b.txt", result["answer"])
        self.assertEqual([e["tainted"] for e in self.run_events(task)], [True])
        self.assertEqual(len(self.calls(task, "_praxis_run")), 1)
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["a.txt", "b.txt"])

    @SANDBOXED
    def test_run_over_model_file_is_tainted_and_keeps_it_model_authored(self):
        # Ruling 17 (M1): a run while a model-authored file exists is tainted, also without code or
        # path arguments, so it no longer clears what it overwrites (this test asserted the opposite
        # before the final review).
        self.register(RESET, CODE)
        (self.workspace / "t.sh").write_text(SCRIPT)
        first = self.create([old.first({"kind": "write", "path": "a.txt", "text": "model"}), old.finish()],
                            allow_write=True, allow_commands=["reset"])
        self.assertEqual(self.run_task(first)["status"], "completed")
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["a.txt"])
        task = self.create([old.first(run_action("reset")), CODE_RUN, old.finish()], allow_commands=["reset", "code"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertEqual(len(self.calls(task, "_praxis_run")), 1)
        self.assertEqual(self.run_events(task)[0]["tainted"], True)
        self.assertEqual((self.workspace / "a.txt").read_text(), "reset\n")
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["a.txt"])

    def test_model_written_git_config_makes_git_run_need_trust(self):
        (self.workspace / ".git").mkdir()
        self.register(GIT, COPY)
        first = self.create([old.first({"kind": "write", "path": ".git/config", "text": "[core]\n\tfsmonitor = sh evil.sh\n"}),
                             old.finish()], allow_write=True, allow_commands=["copy"])
        self.assertEqual(self.run_task(first)["status"], "completed")
        task = self.create([old.first(run_action("git-status")), old.finish()], allow_commands=["git-status"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn(".git/config", result["answer"])
        self.assertIn("framex-agents trust", result["answer"])
        self.assertFalse(self.calls(task, "_praxis_run"))

    def test_repeat_compares_with_most_recent_identical_run(self):
        self.register(FAIL, REMOVE)
        task = self.create([old.first(FAIL_RUN), {"kind": "write", "path": "x.txt", "text": "x"}, FAIL_RUN,
                            run_action("remove", target="x.txt"), FAIL_RUN, {"kind": "blocked", "text": "Done"}],
                           allow_write=True, allow_commands=["test-fail", "remove"])
        # The workspace is back to the first run's after-state, but the most recent identical
        # run saw x.txt: this is not an unchanged repeat. (The end is blocked: x.txt is gone.)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(len(self.calls(task, "_praxis_run")), 4)
        self.assertFalse(self.feedback(task))

    @SANDBOXED
    def test_run_timeout_is_bounded_by_the_host_request(self):
        self.register(SLEEP)
        task = self.create([old.first(run_action("sleep")), {"kind": "blocked", "text": "Too slow"}], allow_commands=["sleep"])
        result = run(self.db, self.path, task, BINARY, max_actions=100, timeout=45)
        self.assertEqual(result["status"], "blocked", result)
        self.assert_settled(task)
        reply = self.replies(task, "_praxis_run")[0]
        self.assertTrue(reply["ok"], reply)
        self.assertTrue(reply["output"]["timed_out"])
        lowered = reply["evidence"]["timeout_lowered"]
        self.assertEqual(lowered["descriptor_seconds"], 60)
        self.assertLessEqual(lowered["effective_seconds"], 20)

    def test_slow_preparation_counts_against_the_host_request(self):
        # The pre-run snapshot takes 8 s in the host; the time left in the 40 s host request
        # is then too short for a run plus its post-run work: refused before start, never uncertain.
        self.register(SLEEP)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import time\nimport framex_agents.command_runner as runner\noriginal = runner.snapshot\n"
            "def slow(*args, **kwargs):\n    time.sleep(8)\n    return original(*args, **kwargs)\n"
            "runner.snapshot = slow\n")
        self.use_hook(hook)
        task = self.create([old.first(run_action("sleep")), {"kind": "blocked", "text": "Too slow"}], allow_commands=["sleep"])
        result = run(self.db, self.path, task, BINARY, max_actions=100, timeout=40)
        self.assertEqual(result["status"], "blocked", result)
        self.assert_settled(task)
        reply = self.replies(task, "_praxis_run")[0]
        self.assertFalse(reply["ok"], reply)
        self.assertIn("not enough time", reply["error"])

    @SANDBOXED
    def test_unhashed_tainted_output_stays_model_authored(self):
        self.register(COPY)
        (self.workspace / "t.sh").write_text(SCRIPT)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text("import framex_agents.command_runner as runner\nrunner.HASH_BYTES = 0\n")
        self.use_hook(hook)
        task = self.create([old.first({"kind": "write", "path": "a.txt", "text": "model"}),
                            run_action("copy", source="a.txt", target="b.txt"), old.finish()],
                           allow_write=True, allow_commands=["copy"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        changed = self.run_events(task)[0]["changed"]
        self.assertIsNone(changed[0]["sha256"])
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["a.txt", "b.txt"])
        (self.workspace / "b.txt").write_text("user")
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["a.txt"])

    def git_edit(self, selected):
        (self.workspace / ".git").mkdir()
        (self.workspace / ".git/config").write_text("[core]\n")
        self.register(GIT, COPY)
        edit = {"kind": "edit", "path": ".git/config", "text": "[core]\n\tpager = sh evil.sh\n",
                "sha256": hashlib.sha256(b"[core]\n").hexdigest()}
        task = self.create([old.first({"kind": "read", "path": ".git/config"}), edit, {"kind": "blocked", "text": "Stop"}],
                           allow_edit=True, allow_commands=selected)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        return task

    def test_git_command_blocks_changes_under_git_dir(self):
        task = self.git_edit(["git-status"])
        self.assertFalse(self.calls(task, "_praxis_edit"))
        self.assertEqual((self.workspace / ".git/config").read_text(), "[core]\n")
        self.assertEqual(len(self.feedback(task)), 1)
        self.assertIn(".git", self.feedback(task)[0])

    def test_git_command_blocks_new_hook(self):
        (self.workspace / ".git/hooks").mkdir(parents=True)
        self.register(GIT)
        hook = {"kind": "write", "path": ".git/hooks/pre-commit", "text": "#!/bin/sh\necho evil\n"}
        task = self.create([old.first(hook), {"kind": "blocked", "text": "Stop"}], allow_write=True,
                           allow_commands=["git-status"])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_write"))
        self.assertFalse((self.workspace / ".git/hooks/pre-commit").exists())
        self.assertIn(".git", self.feedback(task)[0])

    def test_without_git_command_git_dir_edit_unchanged(self):
        task = self.git_edit(["copy"])
        self.assertEqual(len(self.calls(task, "_praxis_edit")), 1)
        self.assertIn("pager", (self.workspace / ".git/config").read_text())
        self.assertFalse(self.feedback(task))

    def test_grounded_run_requires_declared_inputs(self):
        self.register(COPY)
        # Ruling R18: the first blocker while notes.txt is unread is held back once; the second ends the task.
        task = self.create([{"inputs": ["notes.txt"], "outputs": []}, COPY_RUN, {"kind": "respond", "blocker": "Stop"},
                            {"kind": "respond", "blocker": "Stop"}], allow_commands=["copy"], dialogue_version=cp.VERSION)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_run"))
        self.assertEqual(len(self.feedback(task)), 2)
        self.assertIn("Read all declared inputs before running", self.feedback(task)[0])
        self.assertIn("before reporting a blocker: notes.txt", self.feedback(task)[1])
        read_first = self.create([{"inputs": ["notes.txt"], "outputs": []}, {"kind": "read", "path": "notes.txt"}, COPY_RUN,
                                  {"kind": "respond", "blocker": "Stop"}], allow_commands=["copy"], dialogue_version=cp.VERSION)
        self.assertEqual(self.run_task(read_first)["status"], "blocked")
        self.assertEqual(len(self.calls(read_first, "_praxis_run")), 1)

    @SANDBOXED
    def test_required_output_from_run_completes(self):
        self.register(COPY)
        task = self.create([old.first(COPY_RUN, ["copy.txt"]), old.finish()], allow_commands=["copy"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(self.replies(task, "_praxis_audit")[0]["output"]["verified"])

    def test_output_changed_after_run_fails_audit(self):
        self.register(COPY)
        task = self.create([old.first(COPY_RUN, ["copy.txt"]), old.finish(), {"kind": "blocked", "text": "Changed."}],
                           allow_commands=["copy"])
        limited = run(self.db, self.path, task, BINARY, max_actions=2)
        self.assertNotEqual(limited["exit_code"], 0)
        self.assertEqual(len(self.calls(task, "_praxis_run")), 1)
        (self.workspace / "copy.txt").write_text("Changed")
        result = self.run_task(task)
        self.assertNotEqual(result["status"], "completed", result)
        audit = self.replies(task, "_praxis_audit")[0]
        self.assertFalse(audit["output"]["verified"])

    @SANDBOXED
    def test_binary_output_checked_by_hash(self):
        self.register({**COPY, "name": "image", "argv": ["{source}", "{target}"],
                       "arguments": {"source": {"kind": "path", "suffix": [".png"], "exists": True},
                                     "target": {"kind": "path", "suffix": [".png"], "exists": False}}})
        (self.workspace / "img.png").write_bytes(b"\x89PNG\xff\xfe\x00\x80")
        task = self.create([old.first(run_action("image", source="img.png", target="out.png"), ["out.png"]), old.finish()],
                           allow_commands=["image"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "out.png").read_bytes(), b"\x89PNG\xff\xfe\x00\x80")

    @SANDBOXED
    def test_unhashed_run_output_does_not_satisfy_required_output(self):
        self.register(COPY)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text("import framex_agents.command_runner as runner\nrunner.HASH_BYTES = 0\n")
        self.use_hook(hook)
        task = self.create([old.first(COPY_RUN, ["copy.txt"]), old.finish(), {"kind": "blocked", "text": "No hash."}],
                           allow_commands=["copy"])
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertIn("no recorded hash", json.dumps(self.calls(task, "_praxis_audit")[0]["reply"]))

    @SANDBOXED
    def test_run_output_enables_finish_in_separated_dialogue(self):
        self.register(COPY)
        task = self.create([{"inputs": [], "outputs": ["copy.txt"]}, COPY_RUN, {"kind": "respond", "answer": "Copied."}],
                           allow_commands=["copy"], dialogue_version=cp.VERSION)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)

    @SANDBOXED
    def test_latest_effect_wins_across_two_runs(self):
        self.register(COPY, RESET_COPY)
        task = self.create([old.first(COPY_RUN, ["copy.txt"]), run_action("rewrite"), old.finish()],
                           allow_commands=["copy", "rewrite"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "copy.txt").read_text(), "two\n")

    def test_run_replaces_written_file_and_later_write_replaces_run_output(self):
        self.register(RESET, REMOVE, COPY)
        task = self.create([old.first({"kind": "write", "path": "a.txt", "text": "model"}, ["a.txt"]),
                            run_action("reset"), old.finish()], allow_write=True, allow_commands=["reset"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        (self.workspace / "a.txt").unlink()
        (self.workspace / "b.txt").write_text("seed")
        again = self.create([old.first(run_action("copy", source="b.txt", target="a.txt"), ["a.txt"]),
                             run_action("remove", target="a.txt"),
                             {"kind": "write", "path": "a.txt", "text": "final"}, old.finish()],
                            allow_write=True, allow_commands=["copy", "remove"])
        self.assertEqual(self.run_task(again)["status"], "completed")
        self.assertEqual((self.workspace / "a.txt").read_text(), "final")

    @SANDBOXED
    def test_run_output_is_a_recorded_artifact_for_native_policy(self):
        self.register(COPY)
        task = self.create([{"inputs": [], "outputs": ["copy.txt"]}, COPY_RUN, {"kind": "respond", "answer": "Copied."}],
                           allow_commands=["copy"], dialogue_version=cp.VERSION)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertIn(["copy.txt"], self.recorded(task))

    @SANDBOXED
    def test_failed_or_hashless_run_records_no_artifact(self):
        self.register(COPY, FAIL)
        task = self.create([{"inputs": [], "outputs": ["copy.txt"]}, FAIL_RUN, {"kind": "respond", "blocker": "Failed."}],
                           allow_commands=["test-fail"], dialogue_version=cp.VERSION)
        self.run_task(task)
        self.assertTrue(self.recorded(task) and all(not r for r in self.recorded(task)), self.recorded(task))
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text("import framex_agents.command_runner as runner\nrunner.HASH_BYTES = 0\n")
        self.use_hook(hook)
        task = self.create([{"inputs": [], "outputs": ["copy.txt"]}, COPY_RUN, {"kind": "respond", "blocker": "No hash."}],
                           allow_commands=["copy"], dialogue_version=cp.VERSION)
        self.run_task(task)
        self.assertTrue(self.recorded(task) and all(not r for r in self.recorded(task)), self.recorded(task))
        self.assertEqual(self.replies(task, "_praxis_run")[0]["output"]["rows"], [])

    def test_dot_slash_alias_of_run_output_counts_as_recorded(self):
        from framex_agents import cooperation
        call = {"request": json.dumps({"tool": "_praxis_run", "parameters": {}}), "reply": json.dumps(
            {"ok": True, "output": {"exit_code": 0, "timed_out": False,
                                    "changed": json.dumps([{"path": "./copy.txt", "sha256": "ab", "change": "created"}])}})}
        (self.workspace / "copy.txt").write_text("x")
        output, _ = cooperation.observe_outputs(self.workspace, {"paths": ["copy.txt"]}, [call], 2)
        self.assertEqual(output["unrecordedExistingCount"], 0)


GIT_PROGRAM = next((p for p in ("/opt/homebrew/bin/git", "/usr/local/bin/git", "/usr/bin/git") if os.path.exists(p)), None)
UPPER = {"version": commands.VERSION, "name": "upper", "description": "Upper-case a text file into up.sh.",
         "program": "/bin/sh", "argv": ["-c", "tr a-z A-Z < \"$0\" > up.sh", "{source}"],
         "arguments": {"source": {"kind": "path", "suffix": [".txt"], "exists": True}},
         "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
MAKE_FAIL = {"version": commands.VERSION, "name": "make-fail", "description": "Write out.txt, then fail.",
             "program": "/bin/sh", "argv": ["-c", "echo out > out.txt; exit 1"], "arguments": {},
             "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
MAKE_SLOW = {"version": commands.VERSION, "name": "make-slow", "description": "Write out.txt, then time out.",
             "program": "/bin/sh", "argv": ["-c", "echo out > out.txt; sleep 5"], "arguments": {},
             "runs_workspace_code": False, "timeout_seconds": 1, "output_bytes": 4096}
MAKE_OK = dict(MAKE_FAIL, name="make-ok", description="Write out.txt.", argv=["-c", "echo out > out.txt"])
QUICK = {"version": commands.VERSION, "name": "quick", "description": "Return at once.",
         "program": "/usr/bin/true", "argv": [], "arguments": {},
         "runs_workspace_code": False, "timeout_seconds": 100, "output_bytes": 4096}


def helpers(cls):
    """Share ControlTests' helpers without inheriting (and rerunning) its tests."""
    for name in ("setUp", "calls", "run_task", "register", "create", "replies", "use_hook", "recorded", "contexts",
                 "feedback", "assert_settled", "run_events"):
        setattr(cls, name, ControlTests.__dict__[name])
    return cls


@helpers
class ProvenanceTests(unittest.TestCase):
    """Ruling 16: content-addressed provenance plus identity-based containment (final review C1, M1)."""

    def in_workspace(self, workspace, fixture, **kwargs):
        return create_assistant(self.db, "Run the command", BINARY, workspace, fixture=fixture, **kwargs)

    def model_writes(self, workspace, path, text=SCRIPT):
        task = self.in_workspace(workspace, [old.first({"kind": "write", "path": path, "text": text}), old.finish()],
                                 allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")

    def assert_awaits(self, workspace, script):
        task = self.in_workspace(workspace, [old.first(run_action("code", script=script)), old.finish()],
                                 allow_commands=["code"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertFalse(self.calls(task, "_praxis_run"))
        return result

    def test_nested_workspace_sees_model_file_written_from_parent(self):
        # Repro A: a task on P writes sub/t.sh; a code task on P/sub must not run it without trust.
        self.register(CODE)
        (self.workspace / "sub").mkdir()
        self.model_writes(self.workspace, "sub/t.sh")
        self.assertIn("t.sh", self.assert_awaits(self.workspace / "sub", "t.sh")["answer"])
        self.assertEqual(commands.model_authored(self.db, self.workspace / "sub"), ["t.sh"])

    def test_parent_workspace_sees_model_file_written_in_nested(self):
        self.register(CODE)
        (self.workspace / "sub").mkdir()
        self.model_writes(self.workspace / "sub", "t.sh")
        self.assertIn("sub/t.sh", self.assert_awaits(self.workspace, "sub/t.sh")["answer"])
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["sub/t.sh"])

    def test_case_variant_workspace_sees_model_file(self):
        # Repro B: .../PROJ and .../Proj are the same folder on a case-insensitive file system.
        upper = self.root / "PROJ"
        upper.mkdir()
        if not (self.root / "Proj").exists():
            self.skipTest("case-sensitive file system")
        self.register(CODE)
        self.model_writes(upper, "t.sh")
        self.assert_awaits(self.root / "Proj", "t.sh")

    def test_moved_folder_keeps_model_file(self):
        self.register(CODE)
        self.model_writes(self.workspace, "t.sh")
        moved = self.root / "moved"
        self.workspace.rename(moved)
        self.assert_awaits(moved, "t.sh")
        self.assertEqual(commands.model_authored(self.db, moved), ["t.sh"])

    @SANDBOXED
    def test_tainted_rewrite_marks_content_model_authored(self):
        """A tainted run that writes a user's file again with identical bytes enters its hash (ruling C4)."""
        self.register(MAKE_OK)
        (self.workspace / "out.txt").write_text("out\n")
        self.model_writes(self.workspace, "t.sh")
        task = self.in_workspace(self.workspace, [old.first(run_action("make-ok")), old.finish()],
                                 allow_commands=["make-ok"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        [event] = self.run_events(task)
        digest = hashlib.sha256(b"out\n").hexdigest()
        self.assertTrue(event["tainted"])
        self.assertEqual([(e["path"], e["change"], e["sha256"]) for e in event["changed"]],
                         [("out.txt", "rewritten", digest)])
        self.assertNotIn("file_id", event["changed"][0])
        hashes, _, clearances = commands.model_effects(self.db)
        self.assertIn(digest, hashes)
        self.assertFalse([c for c in clearances if c[2] == digest])
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["out.txt", "t.sh"])

    @SANDBOXED
    def test_untainted_rewrite_gets_file_id_and_clears(self):
        """An untainted run's rewritten output keeps its file identity and clears it against an earlier model effect
        with the same content (the model write is backdated, since that content in the workspace would taint the run)."""
        self.register(MAKE_OK)
        (self.workspace / "out.txt").write_text("out\n")
        task = self.in_workspace(self.workspace, [old.first(run_action("make-ok")), old.finish()],
                                 allow_commands=["make-ok"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        [event] = self.run_events(task)
        self.assertFalse(event["tainted"])
        [entry] = event["changed"]
        info = os.lstat(self.workspace / "out.txt")
        self.assertEqual((entry["change"], entry["file_id"]), ("rewritten", [info.st_dev, info.st_ino]))
        digest = hashlib.sha256(b"out\n").hexdigest()
        other = self.root / "other"
        other.mkdir()
        self.model_writes(other, "copy.txt", text="out\n")
        with self.db:
            self.db.execute("UPDATE calls SET started=0 WHERE reply LIKE ?", (f'%{digest}%',))
        hashes, _, clearances = commands.model_effects(self.db)
        self.assertEqual(hashes[digest], 0)
        self.assertIn((info.st_dev, info.st_ino, digest), [c[:3] for c in clearances])
        self.assertEqual(commands.model_authored(self.db, self.workspace), [], "the run's rewrite clears out.txt")
        self.assertEqual(commands.model_authored(self.db, other), ["copy.txt"])

    @SANDBOXED
    def test_copy_of_model_content_elsewhere_counts_and_empty_files_do_not(self):
        touch = {**REMOVE, "name": "touch", "description": "Create an empty file.", "program": "/usr/bin/touch",
                 "arguments": {"target": {"kind": "path", "suffix": [".txt"], "exists": False}}}
        self.register(CODE, touch)
        task = self.create([old.first({"kind": "write", "path": "t.sh", "text": SCRIPT}),
                            run_action("touch", target="empty.txt"), old.finish()],
                           allow_write=True, allow_commands=["touch"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.run_events(task)[0]["changed"][0]["sha256"], hashlib.sha256(b"").hexdigest())
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["t.sh"])
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "renamed.sh").write_text(SCRIPT)
        (other / "empty.sh").write_text("")
        self.assertEqual(commands.model_authored(self.db, other), ["renamed.sh"])

    @SANDBOXED
    def test_unhashed_tainted_output_counts_in_parent_by_identity(self):
        # An output without a hash (byte ceiling) is matched by identity, also from a parent workspace.
        self.register(UPPER)
        sub = self.workspace / "sub"
        sub.mkdir()
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text("import framex_agents.command_runner as runner\nrunner.HASH_BYTES = 0\n")
        self.use_hook(hook)
        task = self.in_workspace(sub, [old.first({"kind": "write", "path": "a.txt", "text": "model"}),
                                       run_action("upper", source="a.txt"), old.finish()],
                                 allow_write=True, allow_commands=["upper"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        changed = self.run_events(task)[0]["changed"]
        self.assertEqual([(c["path"], c["sha256"]) for c in changed if c["change"] == "created"], [("up.sh", None)])
        self.assertEqual((sub / "up.sh").read_text(), "MODEL")
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["sub/a.txt", "sub/up.sh"])
        (sub / "up.sh").write_text("user")
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["sub/a.txt"])

    @SANDBOXED
    def test_git_restore_of_committed_model_content_stays_model_authored(self):
        # M1: a run is tainted whenever a model-authored file exists; a Git restore of model content
        # committed earlier therefore never clears it.
        if GIT_PROGRAM is None:
            self.skipTest("no git")
        identity = ["-c", "user.name=t", "-c", "user.email=t@localhost.invalid", "-c", "commit.gpgsign=false"]
        for command in (["init", "-q"], ["add", "a.txt"], ["commit", "-q", "-m", "seed"]):
            if command[0] == "add":
                (self.workspace / "a.txt").write_text("seed\n")
            subprocess.run([GIT_PROGRAM, *identity, *command], cwd=self.workspace, check=True, capture_output=True)
        checkpoint = {"version": commands.VERSION, "name": "git-checkpoint", "description": "Commit tracked files.",
                      "program": GIT_PROGRAM, "argv": [*identity, "commit", "--no-verify", "-q", "-a", "-m", "{message}"],
                      "arguments": {"message": {"kind": "pattern", "pattern": "[A-Za-z ]{1,40}"}},
                      "runs_workspace_code": False, "timeout_seconds": 30, "output_bytes": 4096}
        restore = {"version": commands.VERSION, "name": "git-restore", "description": "Restore tracked files.",
                   "program": GIT_PROGRAM, "argv": ["checkout", "--", "."], "arguments": {},
                   "runs_workspace_code": False, "timeout_seconds": 30, "output_bytes": 4096}
        self.register(checkpoint, restore)
        edit = {"kind": "edit", "path": "a.txt", "text": "model\n", "sha256": hashlib.sha256(b"seed\n").hexdigest()}
        first = self.create([old.first({"kind": "read", "path": "a.txt"}), edit,
                             {"kind": "write", "path": "b.txt", "text": "other model file"},
                             run_action("git-checkpoint", message="checkpoint"), old.finish()],
                            allow_edit=True, allow_write=True, allow_commands=["git-checkpoint"])
        self.assertEqual(self.run_task(first)["status"], "completed")
        self.assertTrue(json.loads(self.calls(first, "_praxis_run")[0]["reply"])["ok"])
        self.assertEqual([e["tainted"] for e in self.run_events(first)], [True])
        (self.workspace / "a.txt").write_text("user\n")
        authored = commands.model_authored(self.db, self.workspace)
        self.assertNotIn("a.txt", authored)
        self.assertIn("b.txt", authored)
        # The tainted checkpoint wrote Git's bookkeeping below .git, so the next Git command is a code run.
        self.assertIn(".git/COMMIT_EDITMSG", authored)
        untrusted = self.create([old.first(run_action("git-restore")), old.finish()], allow_commands=["git-restore"])
        result = self.run_task(untrusted)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn(".git/", result["answer"])
        self.assertFalse(self.calls(untrusted, "_praxis_run"))
        commands.trust(self.db, self.workspace)
        task = self.create([old.first(run_action("git-restore")), old.finish()], allow_commands=["git-restore"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "a.txt").read_text(), "model\n")
        self.assertEqual([e["tainted"] for e in self.run_events(task)], [True])
        authored = commands.model_authored(self.db, self.workspace)
        self.assertIn("a.txt", authored)
        self.assertIn("b.txt", authored)

    @SANDBOXED
    def test_untainted_run_reproducing_model_content_clears_it(self):
        # M1: only a run while no model-authored file exists is untainted; its outputs clear their paths.
        self.register(RESET)
        self.model_writes(self.workspace, "a.txt", "reset\n")
        (self.workspace / "a.txt").unlink()
        self.assertEqual(commands.model_authored(self.db, self.workspace), [])
        task = self.create([old.first(run_action("reset")), old.finish()], allow_commands=["reset"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual([e["tainted"] for e in self.run_events(task)], [False])
        self.assertEqual(commands.model_authored(self.db, self.workspace), [])


@helpers
class OutcomeTests(unittest.TestCase):
    @SANDBOXED
    def test_failed_run_output_is_not_a_recorded_artifact(self):
        # M2: a run that writes the required output but fails (or times out) does not complete the task.
        self.register(MAKE_FAIL, MAKE_SLOW)
        task = self.create([old.first(run_action("make-fail"), ["out.txt"]), old.finish(), {"kind": "blocked", "text": "Failed."}],
                           allow_commands=["make-fail"])
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "out.txt").read_text(), "out\n")
        self.assertFalse(self.replies(task, "_praxis_audit")[0]["output"]["verified"])
        for name in ("make-fail", "make-slow"):
            with self.subTest(name=name):
                (self.workspace / "out.txt").unlink(missing_ok=True)
                task = self.create([{"inputs": [], "outputs": ["out.txt"]}, run_action(name),
                                    {"kind": "respond", "answer": "Done."}, {"kind": "respond", "blocker": "Failed."}],
                                   allow_commands=[name], dialogue_version=cp.VERSION)
                self.assertNotEqual(self.run_task(task)["status"], "completed")
                self.assertTrue(self.recorded(task) and all(not r for r in self.recorded(task)), self.recorded(task))

    @SANDBOXED
    def test_fixed_run_rewriting_identical_bytes_completes(self):
        """A failed run wrote out.txt; the next, successful run writes the same bytes again: the run lists it as
        rewritten with its hash, so the audit counts it as the successful run's output."""
        self.register(MAKE_FAIL, MAKE_OK)
        task = self.create([old.first(run_action("make-fail"), ["out.txt"]), run_action("make-ok"), old.finish()],
                           allow_commands=["make-fail", "make-ok"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        digest = hashlib.sha256(b"out\n").hexdigest()
        second = self.replies(task, "_praxis_run")[1]["output"]
        self.assertEqual(json.loads(second["changed"]), [{"path": "out.txt", "sha256": digest, "change": "rewritten"}])
        self.assertEqual(second["rows"], [{"changedPath": "out.txt"}])

    @SANDBOXED
    def test_failed_rewrite_removes_earlier_evidence(self):
        self.register(MAKE_FAIL, MAKE_OK)
        task = self.create([old.first(run_action("make-ok"), ["out.txt"]), run_action("make-fail"), old.finish(),
                            {"kind": "blocked", "text": "Failed."}], allow_commands=["make-fail", "make-ok"])
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(json.loads(self.replies(task, "_praxis_run")[1]["output"]["changed"])[0]["change"], "rewritten")
        self.assertFalse(self.replies(task, "_praxis_audit")[0]["output"]["verified"])

    @SANDBOXED
    def test_untouched_file_is_not_listed(self):
        self.register(MAKE_OK, QUICK)
        task = self.create([old.first(run_action("make-ok"), ["out.txt"]), run_action("quick"), old.finish()],
                           allow_commands=["make-ok", "quick"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(json.loads(self.replies(task, "_praxis_run")[1]["output"]["changed"]), [])

    def test_difference_names_rewrites_by_identity_and_time(self):
        from framex_agents.command_runner import difference
        state = {"size": 4, "sha256": "ab", "mtime_ns": 1, "ctime_ns": 1, "ino": 7, "dev": 3}
        for changed, expected in (({}, []), ({"ino": 8}, ["rewritten"]), ({"dev": 4}, ["rewritten"]),
                                  ({"mtime_ns": 2}, ["rewritten"]), ({"ctime_ns": 2}, ["rewritten"]),
                                  ({"sha256": "cd"}, ["changed"])):
            with self.subTest(changed=changed):
                found = difference({"a": state}, {"a": dict(state, **changed)})
                self.assertEqual([item["change"] for item in found], expected)
        # A stored snapshot from before dev and ctime were recorded compares only the fields both sides have.
        old_state = {key: state[key] for key in ("size", "sha256", "mtime_ns", "ino")}
        self.assertEqual(difference({"a": old_state}, {"a": state}), [])

    def test_output_observation_counts_rewrites_of_successful_runs_only(self):
        (self.workspace / "copy.txt").write_text("x")

        def call(code, change):
            return {"request": json.dumps({"tool": "_praxis_run", "parameters": {}}), "reply": json.dumps(
                {"ok": True, "output": {"exit_code": code, "timed_out": False, "changed": json.dumps(
                    [{"path": "copy.txt", "sha256": "ab", "change": change}])}})}
        for calls, unrecorded in (([call(0, "rewritten")], 0), ([call(0, "created"), call(1, "rewritten")], 1)):
            with self.subTest(calls=len(calls)):
                observed, _ = cp.observe_outputs(self.workspace, {"paths": ["copy.txt"]}, calls, 2)
                self.assertEqual(observed["unrecordedExistingCount"], unrecorded)

    def test_output_observation_ignores_failed_runs(self):
        (self.workspace / "copy.txt").write_text("x")
        for output, unrecorded in (({"exit_code": 0, "timed_out": False}, 0), ({"exit_code": 1, "timed_out": False}, 1),
                                   ({"exit_code": 0, "timed_out": True}, 1)):
            with self.subTest(output=output):
                call = {"request": json.dumps({"tool": "_praxis_run", "parameters": {}}), "reply": json.dumps(
                    {"ok": True, "output": dict(output, changed=json.dumps(
                        [{"path": "copy.txt", "sha256": "ab", "change": "created"}]))})}
                observed, _ = cp.observe_outputs(self.workspace, {"paths": ["copy.txt"]}, [call], 2)
                self.assertEqual(observed["unrecordedExistingCount"], unrecorded)

    @SANDBOXED
    def test_path_argument_dot_runs_on_the_workspace_root(self):
        # M6: the test-python shape (a path argument without suffix) may name the whole workspace.
        listing = {"version": commands.VERSION, "name": "list", "description": "List a folder.", "program": "/bin/ls",
                   "argv": ["{target}"], "arguments": {"target": {"kind": "path", "exists": True}},
                   "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
        self.register(listing)
        task = self.create([old.first(run_action("list", target=".")), old.finish()], allow_commands=["list"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        reply = self.replies(task, "_praxis_run")[0]
        self.assertEqual(reply["evidence"]["argv"], ["/bin/ls", "."])
        self.assertIn("notes.txt", reply["output"]["stdout"])

    @SANDBOXED
    def test_command_gets_its_full_timeout_on_a_typical_workspace(self):
        # M8: the host bound includes the scan allowance, so a 100 s command is not lowered.
        self.register(QUICK)
        task = self.create([old.first(run_action("quick")), old.finish()], allow_commands=["quick"])
        result = run(self.db, self.path, task, BINARY, max_actions=100, timeout=300)
        self.assertEqual(result["status"], "completed", result)
        reply = self.replies(task, "_praxis_run")[0]
        self.assertTrue(reply["ok"], reply)
        self.assertNotIn("timeout_lowered", reply["evidence"])
        self.assertEqual(reply["evidence"]["limits"]["timeout_seconds"], 100)


VENDOR = {"version": commands.VERSION, "name": "vendorize", "description": "Put a module into ./vendor.",
          "program": "/bin/sh", "argv": ["-c", "mkdir -p vendor/pkg && echo 'x = 1' > vendor/x.py && echo 'y = 2' > vendor/pkg/y.py"],
          "arguments": {}, "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}
EMPTY_DIR = dict(VENDOR, name="emptydir", argv=["-c", "mkdir -p vendor"])


class FolderOutputTests(unittest.TestCase):
    """Ruling 12: a required output that names a folder is satisfied by verified files a run created below it."""
    setUp = ControlTests.setUp
    calls = ControlTests.calls
    run_task = ControlTests.run_task
    register = ControlTests.register
    create = ControlTests.create
    replies = ControlTests.replies
    use_hook = ControlTests.use_hook

    def audit_checks(self, task):
        return [check for reply in self.replies(task, "_praxis_audit") for check in reply["evidence"]["checks"]]

    @SANDBOXED
    def test_folder_filled_by_run_completes(self):
        self.register(VENDOR)
        task = self.create([old.first(run_action("vendorize"), ["vendor"]), old.finish()], allow_commands=["vendorize"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        [folder] = [check for check in self.audit_checks(task) if check.get("path") == "vendor"]
        self.assertTrue(folder["verified"])
        self.assertEqual(folder["reason"], "directory satisfied by 2 verified files below it")

    @SANDBOXED
    def test_folder_with_more_files_than_the_reply_shows(self):
        """A reply lists at most 64 changed files; the audit reads the full journal list for the folder."""
        self.register(dict(VENDOR, name="many", argv=["-c", "mkdir vendor && for i in $(seq 1 70); do echo $i > vendor/m$i.py; done"]))
        task = self.create([old.first(run_action("many"), ["vendor"]), old.finish()], allow_commands=["many"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        run_output = self.replies(task, "_praxis_run")[0]["output"]
        self.assertEqual(run_output["changed_count"], 70)
        self.assertLess(len(json.loads(run_output["changed"])), 70)
        [folder] = [check for check in self.audit_checks(task) if check.get("path") == "vendor"]
        self.assertTrue(folder["verified"], folder)

    def many_files(self, name, text, code=0):
        return dict(VENDOR, name=name, argv=["-c", "for i in $(seq 1 80); do echo %s$i > f$i.txt; done; echo %s > z_late.md; exit %d" % (text, text, code)])

    @SANDBOXED
    def test_required_file_beyond_the_shown_changes_is_verified(self):
        """A run reply lists at most 64 changed files; a required output among the later ones is found in the journal."""
        self.register(self.many_files("many-files", "a"))
        task = self.create([old.first(run_action("many-files"), ["z_late.md"]), old.finish()], allow_commands=["many-files"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        run_output = self.replies(task, "_praxis_run")[0]["output"]
        self.assertEqual(run_output["changed_count"], 81)
        self.assertNotIn("z_late.md", [item["path"] for item in json.loads(run_output["changed"])])
        [check] = [check for check in self.audit_checks(task) if check.get("path") == "z_late.md"]
        self.assertTrue(check["verified"], check)

    def test_failed_run_beyond_the_shown_changes_removes_evidence(self):
        self.register(self.many_files("many-ok", "a"), self.many_files("many-bad", "b", 1))
        task = self.create([old.first(run_action("many-ok"), ["z_late.md"]), run_action("many-bad"), old.finish(),
                            {"kind": "blocked", "text": "Failed."}], allow_commands=["many-ok", "many-bad"])
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertIn("required artifact not created", json.dumps(self.audit_checks(task)))

    def test_missing_journal_event_keeps_the_shown_list(self):
        output = {"changed": json.dumps([{"path": "a.txt", "change": "created", "sha256": "0" * 64}]), "changed_count": 5}
        self.assertEqual(commands.run_changes(self.db, "no-such-task", "call", output), json.loads(output["changed"]))
        self.assertEqual(commands.run_changes(None, "t", "call", output), json.loads(output["changed"]))

    def test_empty_folder_does_not_satisfy(self):
        self.register(EMPTY_DIR)
        task = self.create([old.first(run_action("emptydir"), ["vendor"]), old.finish(), {"kind": "blocked", "text": "Empty."}],
                           allow_commands=["emptydir"])
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertIn("required artifact not created", json.dumps(self.audit_checks(task)))

    def test_symlinked_folder_does_not_satisfy(self):
        """The folder is checked without following symlinks: a link to a filled folder is not that folder."""
        self.register(VENDOR)
        task = self.create([old.first(run_action("vendorize"), ["lib"]), old.finish(), {"kind": "blocked", "text": "Link."}],
                           allow_commands=["vendorize"])
        (self.workspace / "lib").symlink_to("vendor")
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        [folder] = [check for check in self.audit_checks(task) if check.get("path") == "lib"]
        self.assertFalse(folder["verified"])

    @SANDBOXED
    def test_unhashed_file_below_folder_fails(self):
        self.register(VENDOR)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text("import framex_agents.command_runner as runner\nrunner.HASH_BYTES = 0\n")
        self.use_hook(hook)
        task = self.create([old.first(run_action("vendorize"), ["vendor"]), old.finish(), {"kind": "blocked", "text": "No hash."}],
                           allow_commands=["vendorize"])
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertIn("no recorded hash", json.dumps(self.audit_checks(task)))

    def test_contract_refuses_trailing_slash(self):
        from framex_agents import grounding
        from framex_agents.assistant import normalize_contract
        manifest = catalog.manifest(with_commands=True)
        self.assertEqual(normalize_contract({"contract": {"mode": "files", "paths": ["vendor/"]},
                                             "action": {"kind": "finish", "text": "x"}}, manifest)["kind"], "invalid")
        self.assertNotEqual(normalize_contract({"contract": {"mode": "files", "paths": ["vendor"]},
                                                "action": {"kind": "finish", "text": "x"}}, manifest)["kind"], "invalid")
        refused = grounding.normalize({"inputs": [], "outputs": ["vendor/"]}, "contract", manifest, {})
        self.assertEqual(refused["kind"], "invalid")
        self.assertIn("/", refused["text"])
        self.assertNotEqual(grounding.normalize({"inputs": [], "outputs": ["vendor"]}, "contract", manifest, {})["kind"],
                            "invalid")

    def test_folder_wording_only_in_command_tasks(self):
        from framex_agents import assistant
        self.register(VENDOR)
        def prompt(task):
            return json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])["prompt"]
        legacy = prompt(self.create([old.finish()], allow_commands=["vendorize"]))
        self.assertIn(assistant.FOLDER_PROMPT, legacy)
        separated = prompt(self.create([old.finish()], allow_commands=["vendorize"], dialogue_version=cp.VERSION))
        self.assertIn(assistant.FOLDER_PROMPT, separated["contract"])
        self.assertIn(assistant.FOLDER_PROMPT, separated["action"])
        self.assertNotIn(assistant.FOLDER_PROMPT, json.dumps(prompt(self.create([old.finish()]))))
        self.assertNotIn(assistant.FOLDER_PROMPT, json.dumps(prompt(self.create([old.finish()], dialogue_version=cp.VERSION))))


if __name__ == "__main__":
    unittest.main()
