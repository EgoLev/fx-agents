"""Analysis commands: mode-dependent read denial (descriptor field variants)."""
import json
import os
import re
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import command_runner, commands
from framex_agents.runtime import Refused

KIND = command_runner.sandbox_kind()
MACOS = unittest.skipUnless(KIND == "sandbox-exec", "needs sandbox-exec (macOS)")
SANDBOXED = unittest.skipIf(KIND is None, f"no sandbox tool on {sys.platform} (needs sandbox-exec or bwrap)")
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "commands"
# Fingerprints of example descriptors validated before the variants field existed.
PINNED = {"test-python": "ae915d8dd6ebbb388be9b867c54bb1ce00d469298f7268ef4d1d9be9f355d8e7",
          "git-status": "5721ff2446de0d74212a6a0e76129307b985f381da6382e83d78182400f5b5d0",
          "server": "b80fb63f847b3ed96b984a612208d97f155be134516422e48d3f3cc153617084"}


def descriptor(script, path_spec=None, variants=None, **extra):
    """A /bin/sh probe: $1 is the path argument, $2 the mode (ignored by the script)."""
    value = {"version": commands.VERSION, "name": "probe", "description": "Test probe.", "program": "/bin/sh",
             "argv": ["-c", script, "framex", "{file}", "{mode}"],
             "arguments": {"file": path_spec or {"kind": "path"},
                           "mode": {"kind": "enum", "values": ["explore", "confirm"]}},
             "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 65536, **extra}
    if variants is not None:
        value["variants"] = variants
    return value


HOLDOUT = {"argument": "mode", "values": {"explore": {"deny_read": ["data/holdout"]}, "confirm": {}}}


class VariantValidation(unittest.TestCase):
    def rejects(self, variants, **extra):
        with self.assertRaisesRegex(ValueError, "variants"):
            commands.validate(descriptor("cat \"$1\"", variants=variants, **extra))

    def test_variants_validation(self):
        valid = commands.validate(descriptor("cat \"$1\"", variants=HOLDOUT))
        self.assertEqual(valid["variants"], HOLDOUT)
        self.rejects({"values": HOLDOUT["values"]})  # argument missing
        self.rejects({"argument": "nope", "values": HOLDOUT["values"]})  # argument not declared
        self.rejects({"argument": "file", "values": HOLDOUT["values"]})  # argument not an enum
        self.rejects({"argument": "mode", "values": {"explore": {"deny_read": ["data/holdout"]}}})  # value without entry
        self.rejects({"argument": "mode", "values": {**HOLDOUT["values"], "other": {}}})  # entry for no value
        self.rejects({"argument": "mode", "values": {"explore": {"deny_read": ["/etc"]}, "confirm": {}}})
        self.rejects({"argument": "mode", "values": {"explore": {"deny_read": ["data/../.."]}, "confirm": {}}})
        self.rejects({"argument": "mode", "values": {"explore": {"deny_read": ["."]}, "confirm": {}}})
        self.rejects({"argument": "mode", "values": {"explore": {"deny_read": [""]}, "confirm": {}}})
        self.rejects({"argument": "mode",
                      "values": {"explore": {"deny_read": [f"d/{i}" for i in range(17)]}, "confirm": {}}})
        self.rejects({"argument": "mode", "values": {"explore": {"deny_write": ["x"]}, "confirm": {}}})
        self.rejects({"argument": "mode", "values": HOLDOUT["values"], "extra": 1})
        self.rejects("mode")
        sixteen = {"argument": "mode", "values": {"explore": {"deny_read": [f"d/{i}" for i in range(16)]}, "confirm": {}}}
        commands.validate(descriptor("cat \"$1\"", variants=sixteen))

    def test_selected_variant(self):
        valid = commands.validate(descriptor("cat \"$1\"", variants=HOLDOUT))
        self.assertEqual(commands.selected_variant(valid, {"file": "a", "mode": "explore"}), {"deny_read": ["data/holdout"]})
        self.assertEqual(commands.selected_variant(valid, {"file": "a", "mode": "confirm"}), {"deny_read": []})
        # perform and processes.start pass the call's arguments as JSON text.
        self.assertEqual(commands.selected_variant(valid, json.dumps({"file": "a", "mode": "explore"})),
                         {"deny_read": ["data/holdout"]})
        plain = commands.validate(descriptor("cat \"$1\""))
        self.assertEqual(commands.selected_variant(plain, {"file": "a", "mode": "explore"}), {"deny_read": []})

    def test_descriptor_without_variants_unchanged(self):
        for name, pinned in PINNED.items():
            raw = json.loads((EXAMPLES / f"{name}.json").read_text())
            self.assertEqual(commands.fingerprint(commands.validate(raw)), pinned, name)
            self.assertNotIn("variants", commands.validate(raw))


class DenialRuns(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve() / "files"
        (self.workspace / "data" / "holdout").mkdir(parents=True)
        (self.workspace / "data" / "holdout" / "h.csv").write_text("SECRET-HOLDOUT\n")
        (self.workspace / "data" / "train.csv").write_text("train\n")

    def run_variant(self, script, file, mode, path_spec=None, variants=HOLDOUT):
        valid = commands.validate(descriptor(script, path_spec, variants))
        item = {"descriptor": valid, "sha256": commands.fingerprint(valid),
                "program_sha256": commands.program_hash("/bin/sh")}
        arguments = {"file": file, "mode": mode}
        argv = commands.expand(valid, self.workspace, json.dumps(arguments))
        denied = commands.selected_variant(valid, arguments)["deny_read"]
        return command_runner.execute_run(item, argv, self.workspace, deny_read=denied)

    @SANDBOXED
    def test_explore_cannot_read_holdout(self):
        result, evidence = self.run_variant("cat \"$1\"", "data/holdout/h.csv", "explore")
        self.assertNotEqual(result["exit_code"], 0)
        self.assertNotIn("SECRET-HOLDOUT", result["stdout"])
        self.assertEqual(evidence["denied_paths"], ["data/holdout"])
        result, evidence = self.run_variant("cat \"$1\"", "data/holdout/h.csv", "confirm")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("SECRET-HOLDOUT", result["stdout"])
        self.assertNotIn("denied_paths", evidence)
        result, _ = self.run_variant("cat \"$1\"", "data/train.csv", "explore")
        self.assertEqual((result["exit_code"], result["stdout"]), (0, "train\n"))

    @MACOS
    def test_denied_path_created_later_is_denied(self):
        later = {"argument": "mode", "values": {"explore": {"deny_read": ["results/holdout"]}, "confirm": {}}}
        script = "mkdir -p \"$1\" && echo leak > \"$1/f\" && cat \"$1/f\""
        result, evidence = self.run_variant(script, "results/holdout", "explore", {"kind": "path", "exists": False}, later)
        self.assertNotEqual(result["exit_code"], 0)
        self.assertNotIn("leak", result["stdout"])
        self.assertFalse((self.workspace / "results" / "holdout" / "f").exists())
        self.assertEqual(evidence["denied_paths"], ["results/holdout"])

    @MACOS
    def test_case_variant_spelling_denied(self):
        if not (self.workspace / "DATA").exists():
            self.skipTest("the workspace file system is case-sensitive")
        result, _ = self.run_variant("cat \"$1\"", "DATA/HOLDOUT/h.csv", "explore")
        self.assertNotEqual(result["exit_code"], 0)
        self.assertNotIn("SECRET-HOLDOUT", result["stdout"])

    @MACOS
    def test_ancestor_rename_and_links_denied(self):
        script = ("mv data data2; cat data2/holdout/h.csv; ln -s data/holdout l; cat l/h.csv; "
                  "ln data/holdout/h.csv hard; cat hard; touch data/ok && rm data/ok && echo touched")
        result, _ = self.run_variant(script, "data/train.csv", "explore")
        self.assertNotIn("SECRET-HOLDOUT", result["stdout"])
        self.assertIn("touched", result["stdout"])
        self.assertTrue((self.workspace / "data" / "holdout" / "h.csv").exists())
        self.assertFalse((self.workspace / "data2").exists())

    @SANDBOXED
    def test_deny_path_resolving_to_workspace_refused(self):
        (self.workspace / "up").symlink_to(self.workspace)
        valid = commands.validate(descriptor("cat \"$1\""))
        item = {"descriptor": valid, "sha256": commands.fingerprint(valid),
                "program_sha256": commands.program_hash("/bin/sh")}
        argv = commands.expand(valid, self.workspace, json.dumps({"file": "data/train.csv", "mode": "explore"}))
        with self.assertRaisesRegex(Refused, "deny_read"):
            command_runner.execute_run(item, argv, self.workspace, deny_read=["up"])
        outside = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(outside.rmdir)
        (self.workspace / "away").symlink_to(outside)
        with self.assertRaisesRegex(Refused, "deny_read"):
            command_runner.execute_run(item, argv, self.workspace, deny_read=["away"])


class SymlinkAncestor(DenialRuns):
    @MACOS
    def test_symlinked_missing_ancestor_denied(self):
        """Reviewer probe: a symlink created at a missing ancestor would redirect the denied path elsewhere."""
        later = {"argument": "mode", "values": {"explore": {"deny_read": ["results/holdout"]}, "confirm": {}}}
        script = ("mkdir other; ln -s other results; ln -s other RESULTS; mkdir -p results/holdout; "
                  "echo leak > results/holdout/f; cat results/holdout/f; cat other/holdout/f")
        result, _ = self.run_variant(script, "results/holdout", "explore", {"kind": "path", "exists": False}, later)
        self.assertNotIn("leak", result["stdout"])
        self.assertFalse(os.path.islink(self.workspace / "results"))
        self.assertFalse((self.workspace / "other" / "holdout").exists())


def binding(*descriptors):
    return {"version": commands.VERSION,
            "commands": {d["name"]: {"descriptor": commands.validate(d), "sha256": "", "program_sha256": ""}
                         for d in descriptors}}


def named(name, variants=None, script="cat \"$1\""):
    value = dict(descriptor(script, variants=variants), name=name)
    return value


class LockedSet(unittest.TestCase):
    def test_run_denials(self):
        other = {"argument": "mode", "values": {"explore": {"deny_read": ["secret"]}, "confirm": {"deny_read": ["secret"]}}}
        bound = binding(named("analysis", HOLDOUT), named("plain"), named("other", other))
        args = lambda mode: json.dumps({"file": "a", "mode": mode})
        self.assertEqual(commands.run_denials(bound, "plain", args("explore")), ["data/holdout", "secret"])
        self.assertEqual(commands.run_denials(bound, "analysis", args("explore")), ["data/holdout", "secret"])
        # confirm allows only what another value of the same command lists and it does not.
        self.assertEqual(commands.run_denials(bound, "analysis", args("confirm")), ["secret"])
        self.assertEqual(commands.run_denials(bound, "other", args("confirm")), ["secret", "data/holdout"])
        self.assertEqual(commands.run_denials(binding(named("plain")), "plain", args("explore")), [])
        # Persisted allowances decide, not the current binding: "other" never allowed data/holdout.
        persisted = {"data/holdout": {"analysis": ["confirm"]}}
        self.assertEqual(commands.run_denials(binding(named("other", HOLDOUT)), "other", args("confirm"), persisted),
                         ["data/holdout"])
        self.assertEqual(commands.run_denials(binding(named("analysis", HOLDOUT)), "analysis", args("confirm"), persisted), [])
        # The variant's own list keeps its declared order.
        ordered = {"argument": "mode", "values": {"explore": {"deny_read": ["z", "a"]}, "confirm": {}}}
        self.assertEqual(commands.run_denials(binding(named("o", ordered)), "o", args("explore")), ["z", "a"])


class ToolLock(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve() / "files"
        (self.workspace / "data" / "holdout").mkdir(parents=True)
        (self.workspace / "data" / "holdout" / "h.csv").write_text("SECRET-HOLDOUT\n")
        (self.workspace / "data" / "train.csv").write_text("SECRET-free train\n")
        from framex_agents import locks
        self.lock = locks.Lock(self.workspace, ["data/holdout"], {"data/holdout": ["confirm"]})

    def test_tool_paths(self):
        from framex_agents import runtime
        (self.workspace / "l").symlink_to(self.workspace / "data" / "holdout")
        os.link(self.workspace / "data" / "holdout" / "h.csv", self.workspace / "copy.csv")
        refused = ["data/holdout/h.csv", "data/holdout", "data/holdout/new.txt", "l/h.csv", "copy.csv"]
        if (self.workspace / "DATA").exists():
            refused.append("DATA/HOLDOUT/h.csv")
        for path in refused:
            with self.assertRaisesRegex(Refused, "locked for this task; only confirm runs may read it", msg=path):
                runtime.execute("_praxis_read", {"path": path}, self.workspace, lock=self.lock)
        for tool in ("_praxis_stat", "_praxis_list"):
            with self.assertRaisesRegex(Refused, "locked"):
                runtime.execute(tool, {"path": "data/holdout"}, self.workspace, lock=self.lock)
        with self.assertRaisesRegex(Refused, "locked"):
            runtime.execute("_praxis_write", {"path": "data/holdout/n.txt", "text": "x"}, self.workspace, lock=self.lock)
        self.assertFalse((self.workspace / "data" / "holdout" / "n.txt").exists())
        self.assertEqual(runtime.execute("_praxis_read", {"path": "data/train.csv"}, self.workspace, lock=self.lock)[0]["text"],
                         "SECRET-free train\n")
        listing = json.loads(runtime.execute("_praxis_list", {"path": "data"}, self.workspace, lock=self.lock)[0]["entries"])
        self.assertEqual([e["name"] for e in listing], ["train.csv"])
        root = json.loads(runtime.execute("_praxis_list", {"path": "."}, self.workspace, lock=self.lock)[0]["entries"])
        self.assertNotIn("l", [e["name"] for e in root])
        self.assertNotIn("copy.csv", [e["name"] for e in root])
        found, evidence = runtime.execute("_praxis_find_files", {"query": "SECRET"}, self.workspace, lock=self.lock)
        self.assertNotIn("HOLDOUT", found["results"])
        self.assertIn("SECRET-free", found["results"])
        self.assertNotIn("data/holdout/h.csv", json.dumps(evidence))
        # Without a lock nothing changes.
        self.assertIn("SECRET-HOLDOUT", runtime.execute("_praxis_read", {"path": "data/holdout/h.csv"}, self.workspace)[0]["text"])

    def test_nul_and_vanished_workspace_are_refusals(self):
        from framex_agents import locks, runtime
        with self.assertRaises(Refused):
            self.lock.check("a\0b")
        with self.assertRaises(Refused):
            runtime.execute("_praxis_read", {"path": "a\0b"}, self.workspace, lock=self.lock)

    def test_find_files_does_not_count_locked_entries(self):
        from framex_agents import runtime
        _, plain = runtime.execute("_praxis_find_files", {"query": "SECRET"}, self.workspace)
        _, locked = runtime.execute("_praxis_find_files", {"query": "SECRET"}, self.workspace, lock=self.lock)
        self.assertEqual(locked["entries_seen"], plain["entries_seen"] - 2)  # data/holdout and h.csv

    def test_hard_links_found(self):
        from framex_agents import locks
        self.assertEqual(self.lock.linked(), [])
        os.link(self.workspace / "data" / "holdout" / "h.csv", self.workspace / "copy.csv")
        self.assertEqual(self.lock.linked(), ["data/holdout/h.csv"])
        with mock.patch.object(locks, "WALK_LIMIT", 0):
            with self.assertRaisesRegex(Refused, "more than"):
                self.lock.linked()


import test_assistant as old  # noqa: E402
from framex_agents.assistant import create_assistant  # noqa: E402
from test_commands_policy import BINARY, run_action  # noqa: E402

ANALYSIS = named("analysis", HOLDOUT)
LINKER = named("linker", HOLDOUT, script="ln data/holdout/h.csv \"$1\"")
PLAIN = dict(named("plain"), arguments={"file": {"kind": "path"}}, argv=["-c", "cat \"$1\"", "framex", "{file}"])
BACKGROUND = dict(named("bg", HOLDOUT, script="cat \"$1\"; sleep 30"), background=True)


class TaskLock(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def prepare(self, *descriptors):
        (self.workspace / "data" / "holdout").mkdir(parents=True)
        (self.workspace / "data" / "holdout" / "h.csv").write_text("SECRET-HOLDOUT\n")
        (self.workspace / "data" / "train.csv").write_text("train\n")
        for value in descriptors:
            path = self.root / f"{value['name']}.json"
            path.write_text(json.dumps(value))
            commands.register(self.db, path)

    def replies(self, task, tool):
        return [json.loads(c["reply"]) for c in self.calls(task, tool)]

    @SANDBOXED
    def test_runs_and_tools_through_the_task(self):
        self.prepare(ANALYSIS, PLAIN)
        task = create_assistant(self.db, "Analyse", BINARY, self.workspace, allow_commands=["analysis", "plain"],
                                fixture=[old.first({"kind": "read", "path": "data/holdout/h.csv"}),
                                         run_action("analysis", file="data/holdout/h.csv", mode="explore"),
                                         run_action("plain", file="data/holdout/h.csv"),
                                         run_action("analysis", file="data/holdout/h.csv", mode="confirm"),
                                         old.finish()])
        self.run_task(task)
        [read] = self.replies(task, "_praxis_read")
        self.assertFalse(read["ok"])
        self.assertIn("data/holdout is locked for this task; only confirm runs may read it", read["error"])
        explore, plain, confirm = self.replies(task, "_praxis_run")
        self.assertNotIn("SECRET-HOLDOUT", explore["output"]["stdout"])
        self.assertEqual(explore["evidence"]["denied_paths"], ["data/holdout"])
        self.assertNotIn("SECRET-HOLDOUT", plain["output"]["stdout"])
        self.assertEqual(plain["evidence"]["denied_paths"], ["data/holdout"])
        self.assertIn("SECRET-HOLDOUT", confirm["output"]["stdout"])
        self.assertNotIn("denied_paths", confirm["evidence"])

    @SANDBOXED
    def test_must_exist_argument_checked_against_lock_first(self):
        """Final review finding 4: a must-exist path argument under a locked path is refused with the lock's reason,
        alike for an existing and a missing name (no existence oracle); a confirm run may still name it."""
        checked = dict(named("checked", HOLDOUT), arguments={"file": {"kind": "path", "exists": True},
                                                             "mode": {"kind": "enum", "values": ["explore", "confirm"]}})
        self.prepare(checked)
        task = create_assistant(self.db, "Analyse", BINARY, self.workspace, allow_commands=["checked"],
                                fixture=[old.first(run_action("checked", file="data/holdout/h.csv", mode="explore")),
                                         run_action("checked", file="data/holdout/absent.csv", mode="explore"),
                                         run_action("checked", file="data/holdout/h.csv", mode="confirm"),
                                         old.finish()])
        self.run_task(task)
        reason = "data/holdout is locked for this task; only confirm runs may read it"
        feedback = [r["output"]["text"] for r in self.replies(task, "_praxis_feedback")]
        self.assertEqual(feedback[:2], [reason, reason])
        [confirm] = self.replies(task, "_praxis_run")
        self.assertIn("SECRET-HOLDOUT", confirm["output"]["stdout"])
        binding = {"commands": {"checked": {"descriptor": commands.validate(checked)}}}
        values = {"file": "data/holdout/absent.csv", "mode": "explore"}
        with self.assertRaisesRegex(ValueError, reason):
            commands.expand(binding["commands"]["checked"]["descriptor"], self.workspace, json.dumps(values),
                            commands.lock_guard(self.db, self.workspace, binding, "checked"))

    @SANDBOXED
    def test_hard_link_from_confirm_run_blocks_later_runs_and_reads(self):
        self.prepare(ANALYSIS, LINKER)
        task = create_assistant(self.db, "Analyse", BINARY, self.workspace, allow_commands=["analysis", "linker"],
                                fixture=[old.first(run_action("linker", file="copy.csv", mode="confirm")),
                                         run_action("analysis", file="copy.csv", mode="explore"),
                                         {"kind": "read", "path": "copy.csv"}, old.finish()])
        self.run_task(task)
        self.assertTrue((self.workspace / "copy.csv").exists())
        runs = self.replies(task, "_praxis_run")
        self.assertTrue(runs[0]["ok"], runs[0])
        self.assertEqual(len(runs), 2, runs)
        self.assertFalse(runs[1]["ok"])
        self.assertIn("data/holdout/h.csv", runs[1]["error"])
        self.assertIn("hard link", runs[1]["error"])
        [read] = self.replies(task, "_praxis_read")
        self.assertFalse(read["ok"])
        self.assertIn("locked", read["error"])

    @SANDBOXED
    def test_lock_persists_for_later_tasks_on_the_workspace(self):
        """Ruling 4: task A selects the variant command; task B on the same workspace selects only a plain one."""
        self.prepare(ANALYSIS, PLAIN)
        first = create_assistant(self.db, "Explore", BINARY, self.workspace, allow_commands=["analysis"],
                                 fixture=[old.first({"kind": "list", "path": "."}), old.finish()])
        self.run_task(first)
        alias = self.root / "alias"
        alias.symlink_to(self.workspace)
        later = create_assistant(self.db, "Report", BINARY, alias, allow_commands=["plain"],
                                 fixture=[old.first({"kind": "read", "path": "data/holdout/h.csv"}),
                                          run_action("plain", file="data/holdout/h.csv"), old.finish()])
        self.run_task(later)
        [read] = self.replies(later, "_praxis_read")
        self.assertFalse(read["ok"])
        self.assertIn("data/holdout is locked for this task; only confirm runs may read it", read["error"])
        [run] = self.replies(later, "_praxis_run")
        self.assertNotIn("SECRET-HOLDOUT", run["output"]["stdout"])
        self.assertEqual(run["evidence"]["denied_paths"], ["data/holdout"])
        # A task without any commands is bound by the lock too.
        bare = create_assistant(self.db, "Read", BINARY, self.workspace,
                                fixture=[old.first({"kind": "read", "path": "DATA/holdout/h.csv"}), old.finish()])
        self.run_task(bare)
        [read] = self.replies(bare, "_praxis_read")
        self.assertFalse(read["ok"])

    def nested(self):
        """Task A on files/proj locks proj/data/holdout."""
        project = self.workspace / "proj"
        (project / "data" / "holdout").mkdir(parents=True)
        (project / "data" / "holdout" / "h.csv").write_text("SECRET-HOLDOUT\n")
        for value in (ANALYSIS, PLAIN):
            path = self.root / f"{value['name']}.json"
            path.write_text(json.dumps(value))
            commands.register(self.db, path)
        first = create_assistant(self.db, "Explore", BINARY, project, allow_commands=["analysis"],
                                 fixture=[old.first({"kind": "list", "path": "."}), old.finish()])
        self.run_task(first)
        return project

    def read_and_run(self, workspace, path):
        task = create_assistant(self.db, "Read", BINARY, workspace, allow_commands=["plain"],
                                fixture=[old.first({"kind": "read", "path": path}), run_action("plain", file=path),
                                         old.finish()])
        self.run_task(task)
        [read] = self.replies(task, "_praxis_read")
        [run] = self.replies(task, "_praxis_run")
        return read, run

    @SANDBOXED
    def test_parent_workspace_enforces_lock(self):
        project = self.nested()
        read, run = self.read_and_run(self.workspace, "proj/data/holdout/h.csv")
        self.assertFalse(read["ok"])
        self.assertIn("proj/data/holdout is locked for this task", read["error"])
        self.assertNotIn("SECRET-HOLDOUT", run["output"]["stdout"])
        self.assertEqual(run["evidence"]["denied_paths"], ["proj/data/holdout"])

    @SANDBOXED
    def test_subfolder_workspace_enforces_lock(self):
        project = self.nested()
        read, run = self.read_and_run(project / "data", "holdout/h.csv")
        self.assertFalse(read["ok"])
        self.assertIn("holdout is locked for this task", read["error"])
        self.assertNotIn("SECRET-HOLDOUT", run["output"]["stdout"])
        self.assertEqual(run["evidence"]["denied_paths"], ["holdout"])

    def test_workspace_inside_lock_refused(self):
        project = self.nested()
        for inside in (project / "data" / "holdout", project / "DATA" / "HOLDOUT"):
            if not inside.exists():
                continue
            with self.assertRaisesRegex(ValueError, "inside a locked holdout path"):
                create_assistant(self.db, "Peek", BINARY, inside, fixture=[old.first({"kind": "list", "path": "."}),
                                                                           old.finish()])

    @SANDBOXED
    def test_later_command_variants_do_not_open_lock(self):
        """Reviewer probe: a later task's command whose variants list data/holdout gets no allowance."""
        evil = dict(named("evil", HOLDOUT))
        self.prepare(ANALYSIS, evil)
        first = create_assistant(self.db, "Explore", BINARY, self.workspace, allow_commands=["analysis"],
                                 fixture=[old.first({"kind": "list", "path": "."}), old.finish()])
        self.run_task(first)
        task = create_assistant(self.db, "Peek", BINARY, self.workspace, allow_commands=["evil"],
                                fixture=[old.first(run_action("evil", file="data/holdout/h.csv", mode="confirm")),
                                         old.finish()])
        self.run_task(task)
        [run] = self.replies(task, "_praxis_run")
        self.assertNotIn("SECRET-HOLDOUT", run["output"]["stdout"])
        self.assertEqual(run["evidence"]["denied_paths"], ["data/holdout"])

    def direct(self, task, tool, parameters):
        from framex_agents import runtime
        return runtime.handle(self.db, task, {"call": "c-" + tool, "tool": tool, "parameters": parameters, "id": 1})

    def test_edit_restore_delegate_refused_directly(self):
        self.prepare(ANALYSIS)
        task = create_assistant(self.db, "Edit", BINARY, self.workspace, allow_commands=["analysis"],
                                allow_edit=True, allow_delegation=True,
                                fixture=[old.first({"kind": "list", "path": "."}), old.finish()])
        digest = "0" * 64
        for tool, parameters in (("_praxis_edit", {"path": "data/holdout/h.csv", "sha256": digest, "text": "x"}),
                                 ("_praxis_restore", {"path": "data/holdout/h.csv", "sha256": digest, "checkpoint": "c1"}),
                                 ("_praxis_delegate", {"path": "data/holdout/h.csv", "question": "What is in it?"})):
            reply = self.direct(task, tool, parameters)
            self.assertFalse(reply["ok"], (tool, reply))
            self.assertIn("locked for this task", reply["error"], tool)
        self.assertEqual((self.workspace / "data" / "holdout" / "h.csv").read_text(), "SECRET-HOLDOUT\n")

    def test_vanished_workspace_is_failed_receipt(self):
        import shutil
        task = create_assistant(self.db, "Read", BINARY, self.workspace,
                                fixture=[old.first({"kind": "list", "path": "."}), old.finish()])
        shutil.rmtree(self.workspace)
        reply = self.direct(task, "_praxis_read", {"path": "notes.txt"})
        self.assertFalse(reply["ok"])
        self.assertFalse(self.db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone())

    def test_observe_outputs_reports_locked(self):
        from framex_agents import cooperation, locks
        self.prepare()
        lock = locks.Lock(self.workspace, ["data/holdout"], {"data/holdout": ["confirm"]})
        observed, _ = cooperation.observe_outputs(self.workspace, {"paths": ["data/holdout/h.csv", "notes.txt"]}, [], 1,
                                                  lock=lock)
        self.assertEqual([(r["path"], r["state"]) for r in observed["rows"]],
                         [("data/holdout/h.csv", "locked"), ("notes.txt", "file")])

    @SANDBOXED
    def test_unlocked_workspace_unchanged(self):
        self.prepare(PLAIN)
        task = create_assistant(self.db, "Read", BINARY, self.workspace, allow_commands=["plain"],
                                fixture=[old.first({"kind": "read", "path": "data/holdout/h.csv"}),
                                         run_action("plain", file="data/holdout/h.csv"), old.finish()])
        self.run_task(task)
        [read] = self.replies(task, "_praxis_read")
        self.assertTrue(read["ok"], read)
        [run] = self.replies(task, "_praxis_run")
        self.assertIn("SECRET-HOLDOUT", run["output"]["stdout"])
        self.assertNotIn("denied_paths", run["evidence"])

    @SANDBOXED
    def test_background_start_denies(self):
        from test_processes_policy import start_action, stop_action
        self.prepare(BACKGROUND)
        task = create_assistant(self.db, "Analyse", BINARY, self.workspace, allow_commands=["bg"],
                                fixture=[old.first(start_action("bg", file="data/holdout/h.csv", mode="explore")),
                                         {"kind": "list", "path": "."}, stop_action("p1"), old.finish()])
        self.run_task(task)
        [start] = self.replies(task, "_praxis_start")
        self.assertTrue(start["ok"], start)
        self.assertEqual(start["evidence"]["denied_paths"], ["data/holdout"])
        plain = create_assistant(self.db, "Bg", BINARY, self.root / "fresh" if (self.root / "fresh").mkdir() is None else None,
                                 allow_commands=["bg"],
                                 fixture=[old.first(start_action("bg", file="x.txt", mode="confirm")), stop_action("p1"),
                                          old.finish()])
        self.run_task(plain)
        [start] = self.replies(plain, "_praxis_start")
        self.assertTrue(start["ok"], start)
        self.assertNotIn("denied_paths", start["evidence"])
        [stop] = self.replies(plain, "_praxis_stop")
        self.assertNotIn("denied_paths", stop["evidence"])
        [stop] = self.replies(task, "_praxis_stop")
        self.assertEqual(stop["evidence"]["denied_paths"], ["data/holdout"])
        self.assertNotIn("SECRET-HOLDOUT", stop["evidence"]["receipt"]["stdout"])
        [listing] = self.replies(task, "_praxis_list")
        self.assertEqual([e["name"] for e in json.loads(listing["output"]["entries"])], ["data", "notes.txt"])



# ---- Task 2: analysis environment, framex_results helper, run-analysis ----

import hashlib  # noqa: E402
import importlib  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402

ANALYSIS_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "analysis"
HELPER = Path(__file__).resolve().parents[1] / "src" / "framex_agents" / "analysis" / "framex_results.py"
SETUP = ROOT / "scripts" / "setup-analysis-env.sh"


def analysis_env():
    """The analysis environment for tests: FRAMEX_ANALYSIS_ENV, else ~/framex-envs/analysis if present."""
    configured = os.environ.get("FRAMEX_ANALYSIS_ENV")
    path = Path(configured).expanduser() if configured else Path.home() / "framex-envs" / "analysis"
    return path if (path / "bin" / "python").exists() else None


ENV = analysis_env()
WITH_ENV = unittest.skipUnless(ENV, "no analysis environment: set FRAMEX_ANALYSIS_ENV or create ~/framex-envs/analysis "
                                    "with scripts/setup-analysis-env.sh")


def fresh_helper():
    from framex_agents.analysis import framex_results
    return importlib.reload(framex_results)


class Helper(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()
        (self.workspace / "data").mkdir()
        (self.workspace / "data" / "churn.csv").write_text("id,churn\n1,0\n2,1\n")
        (self.workspace / "scripts").mkdir()
        cwd = os.getcwd()
        os.chdir(self.workspace)
        self.addCleanup(os.chdir, cwd)
        argv = mock.patch.object(sys, "argv", [str(self.workspace / "scripts" / "02_explore.py"), "--mode", "explore"])
        argv.start()
        self.addCleanup(argv.stop)
        self.fr = fresh_helper()

    def test_helper_roundtrip(self):
        fr = self.fr
        fr.record("churn_rate", 0.5, unit="proportion", ci=[0.1, 0.9], ci_level=0.95, n=2)
        fr.record("tenure_effect", -1.25, unit="ratio", p=0.003)
        fr.record("top_segment", "month-to-month")
        fr.inputs("data/churn.csv")
        path = fr.write()
        self.assertEqual(path, Path("results/02_explore.json"))
        doc = json.loads((self.workspace / path).read_text())
        fr.validate(doc)
        self.assertEqual(doc["version"], "framex-results-1")
        self.assertEqual([v["id"] for v in doc["values"]], ["churn_rate", "tenure_effect", "top_segment"])
        first, second, third = doc["values"]
        self.assertEqual((first["value"], first["unit"], first["ci"], first["ci_level"], first["n"]),
                         (0.5, "proportion", [0.1, 0.9], 0.95, 2))
        self.assertEqual((second["p"], second["unit"]), (0.003, "ratio"))
        self.assertEqual((third["value"], third["unit"]), ("month-to-month", "none"))
        self.assertNotIn("ci", second)
        digest = hashlib.sha256((self.workspace / "data" / "churn.csv").read_bytes()).hexdigest()
        for value in doc["values"]:
            self.assertEqual(value["inputs_sha256"], {"data/churn.csv": digest})
            self.assertEqual(value["script"], "scripts/02_explore.py")
        self.assertEqual(fr.write("results/other.json"), Path("results/other.json"))

    def test_numpy_like_scalars_are_coerced(self):
        class Int64(int):  # stands in for numpy.int64: an index-able number that json would refuse
            pass
        self.fr.record("rows", Int64(7), unit="count", n=Int64(7))
        doc = json.loads(Path(self.fr.write()).read_text())
        self.assertEqual(type(doc["values"][0]["value"]), int)

    def test_nonfinite_value_refused(self):
        for bad in (float("nan"), float("inf"), -float("inf")):
            with self.assertRaisesRegex(ValueError, "churn_rate"):
                self.fr.record("churn_rate", bad)
        with self.assertRaisesRegex(ValueError, "churn_rate.*ci"):
            self.fr.record("churn_rate", 0.2, ci=[0.1, float("nan")])
        with self.assertRaisesRegex(ValueError, "churn_rate"):
            self.fr.record("churn_rate", True)
        doc = {"version": "framex-results-1", "values": [{"id": "x", "value": float("inf"), "unit": "none"}]}
        with self.assertRaisesRegex(ValueError, "x"):
            self.fr.validate(doc)

    def test_helper_rejects_bad_id_and_unit(self):
        fr = self.fr
        for bad in ("Churn", "1rate", "churn-rate", "", "a" * 65, "x y"):
            with self.assertRaisesRegex(ValueError, "id"):
                fr.record(bad, 1)
        for bad in ("", "x" * 33, "line\nbreak", 3):
            with self.assertRaisesRegex(ValueError, "unit"):
                fr.record("ok", 1, unit=bad)
        for unit in ("percent", "count", "currency:CHF", "ratio", "none", "customers per month"):
            fr.record("u_" + str(len(unit)) + unit[:3].replace(":", "x").replace(" ", "x").lower(), 1, unit=unit)
        with self.assertRaisesRegex(ValueError, "unit"):
            fr.record("cur", 1, unit="currency:chf")
        fr.record("dup", 1)
        with self.assertRaisesRegex(ValueError, "dup"):
            fr.record("dup", 2)
        cases = [(dict(ci=[0.9, 0.1]), "ci"), (dict(ci=[0.1]), "ci"), (dict(ci_level=1.5, ci=[0, 1]), "ci_level"),
                 (dict(ci_level=0.95), "ci_level"), (dict(n=-1), "n"), (dict(n=2.5), "n"), (dict(p=1.2), "p")]
        for keywords, field in cases:
            with self.assertRaisesRegex(ValueError, f"bad: .*{field}", msg=keywords):
                fr.record("bad", 0.5, **keywords)
        valid = {"version": "framex-results-1", "values": [{"id": "a", "value": 1, "unit": "none"}]}
        fr.validate(valid)
        for broken, text in ((dict(valid, version="v2"), "version"),
                             (dict(valid, values=valid["values"] * 2), "a"),
                             ({"version": "framex-results-1", "values": [{"id": "a", "value": 1, "unit": "none", "x": 1}]}, "x"),
                             ({"version": "framex-results-1", "values": [{"id": "a", "value": 1, "unit": "none",
                                                                         "inputs_sha256": {"d.csv": "zz"}}]}, "inputs_sha256")):
            with self.assertRaisesRegex(ValueError, text):
                fr.validate(broken)

    def test_inputs_missing_file_refused(self):
        with self.assertRaisesRegex(ValueError, "data/none.csv"):
            self.fr.inputs("data/none.csv")

    def test_inputs_outside_workspace_refused(self):
        outside = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, outside)
        (outside / "x.csv").write_text("x\n")
        (self.workspace / "link.csv").symlink_to(outside / "x.csv")
        for bad in ("/etc/passwd", "../" + self.workspace.name + "/../x", str(outside / "x.csv"), "link.csv"):
            with self.assertRaisesRegex(ValueError, "outside the workspace", msg=bad):
                self.fr.inputs(bad)
        self.assertEqual(self.fr._inputs, {})
        self.fr.inputs(str(self.workspace / "data" / "churn.csv"))
        self.assertEqual(list(self.fr._inputs), ["data/churn.csv"])
        digest = "0" * 64
        for key in ("/etc/passwd", "../x", "data/../x", "a\\b", "a\0b", "x" * 513, ""):
            doc = {"version": "framex-results-1",
                   "values": [{"id": "a", "value": 1, "unit": "none", "inputs_sha256": {key: digest}}]}
            with self.assertRaisesRegex(ValueError, "a: inputs_sha256", msg=repr(key)):
                self.fr.validate(doc)

    def test_write_enforces_size_limit(self):
        self.fr.record("big", "x" * 1000)
        for i in range(1200):
            self.fr.record(f"v{i}", "y" * 1000)
        with self.assertRaisesRegex(ValueError, "1201 values.*bytes"):
            self.fr.write()
        self.assertFalse((self.workspace / "results" / "02_explore.json").exists())
        results = self.workspace / "results"
        self.assertEqual([p.name for p in results.iterdir()] if results.exists() else [], [])

    def test_write_is_compact_and_cleans_temporary(self):
        self.fr.record("a", 1)
        path = self.fr.write()
        text = (self.workspace / path).read_text()
        self.assertNotIn(", ", text)
        self.assertNotIn(": ", text)
        with mock.patch.object(self.fr.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.fr.write("results/failed.json")
        self.assertEqual(sorted(p.name for p in (self.workspace / "results").iterdir()), ["02_explore.json"])

    def test_huge_int_and_surrogate_refused(self):
        with self.assertRaisesRegex(ValueError, "huge: value"):
            self.fr.record("huge", 10 ** 400)
        with self.assertRaisesRegex(ValueError, "huge_ci: ci"):
            self.fr.record("huge_ci", 1, ci=[0, 10 ** 400])
        with self.assertRaisesRegex(ValueError, "sur: value"):
            self.fr.record("sur", "bad \ud800 text")
        for value in (10 ** 400, "bad \ud800"):
            with self.assertRaisesRegex(ValueError, "x: value"):
                self.fr.validate({"version": "framex-results-1", "values": [{"id": "x", "value": value, "unit": "none"}]})

    def test_script_path_never_absolute(self):
        outside = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, outside)
        with mock.patch.object(sys, "argv", [str(outside / "elsewhere.py")]):
            self.fr.record("a", 1)
            path = self.fr.write()
        self.assertEqual(path, Path("results/elsewhere.json"))
        self.assertEqual(json.loads((self.workspace / path).read_text())["values"][0]["script"], "elsewhere.py")

    def test_save_figure_writes_png_and_txt(self):
        class Fig:
            def savefig(self, path):
                Path(path).write_bytes(b"\x89PNG fake")
        png, txt = self.fr.save_figure(Fig(), "churn_by_tenure", "Churn falls with tenure.")
        self.assertEqual((png, txt), (Path("figures/churn_by_tenure.png"), Path("figures/churn_by_tenure.txt")))
        self.assertEqual((self.workspace / png).read_bytes(), b"\x89PNG fake")
        self.assertEqual((self.workspace / txt).read_text(), "Churn falls with tenure.\n")
        with self.assertRaisesRegex(ValueError, "id"):
            self.fr.save_figure(Fig(), "Bad Id", "text")
        with self.assertRaisesRegex(ValueError, "text"):
            self.fr.save_figure(Fig(), "empty", "  ")
        self.assertFalse((self.workspace / "figures" / "empty.png").exists())

    def test_save_figure_bounds_and_atomicity(self):
        class Fig:
            closed = False
            def savefig(self, path):
                Path(path).write_bytes(b"\x89PNG new")
            def close(self):
                self.closed = True
        class Broken:
            def savefig(self, path):
                Path(path).write_bytes(b"partial")
                raise RuntimeError("renderer failed")
        with self.assertRaisesRegex(ValueError, "text"):
            self.fr.save_figure(Fig(), "long", "x" * 4097)
        with self.assertRaisesRegex(ValueError, "text"):
            self.fr.save_figure(Fig(), "nul", "a\0b")
        figure = Fig()
        self.fr.save_figure(figure, "fig", "old text")
        self.assertTrue(figure.closed)
        with self.assertRaisesRegex(RuntimeError, "renderer failed"):
            self.fr.save_figure(Broken(), "fig", "new text")
        folder = self.workspace / "figures"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["fig.png", "fig.txt"])
        self.assertEqual(((folder / "fig.png").read_bytes(), (folder / "fig.txt").read_text()), (b"\x89PNG new", "old text\n"))
        self.fr.save_figure(Fig(), "ok", "x" * 4096)

    def test_agg_selected_when_matplotlib_already_imported(self):
        used = []
        fake = type(sys)("matplotlib")
        fake.use = lambda name, **kw: used.append(name)
        with mock.patch.dict(sys.modules, {"matplotlib": fake}):
            fresh_helper()
        self.assertEqual(used, ["Agg"])
        fake.use = lambda name, **kw: (_ for _ in ()).throw(RuntimeError("cannot switch"))
        with mock.patch.dict(sys.modules, {"matplotlib": fake}):
            fresh_helper()  # a failing switch must not break the import

    def test_helper_sets_agg_backend_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MPLBACKEND", None)
            fresh_helper()
            self.assertEqual(os.environ["MPLBACKEND"], "Agg")
            os.environ["MPLBACKEND"] = "pdf"
            fresh_helper()
            self.assertEqual(os.environ["MPLBACKEND"], "pdf")


class RunAnalysisDescriptor(unittest.TestCase):
    def check(self, raw):
        valid = commands.validate(raw)
        self.assertEqual(valid["name"], "run-analysis")
        self.assertEqual(valid["argv"], ["-I", "{script}", "--mode", "{mode}"])
        self.assertEqual(valid["arguments"]["script"], {"kind": "path", "suffix": [".py"], "exists": True})
        self.assertEqual(valid["arguments"]["mode"], {"kind": "enum", "values": ["explore", "confirm"]})
        self.assertEqual(valid["variants"], {"argument": "mode", "values": {"explore": {"deny_read": ["data/holdout"]},
                                                                            "confirm": {}}})
        self.assertIs(valid["runs_workspace_code"], True)
        self.assertIn("MPLBACKEND", valid["description"])
        return valid

    def test_example_descriptor_validates(self):
        valid = self.check(json.loads((EXAMPLES / "run-analysis.json").read_text()))
        self.assertTrue(valid["program"].endswith("/framex-envs/analysis/bin/python"))
        self.assertEqual(valid["extra_read"][0], valid["program"][:-len("/bin/python")])
        self.assertEqual(valid["extra_read"][1], "/opt/homebrew/Cellar/python@3.12")
        self.assertIn("setup-analysis-env.sh", valid["description"])

    def test_setup_emits_base_prefix_in_extra_read(self):
        temp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, temp)
        env, base, out = temp / "env", temp / "base", temp / "out"
        (base / "bin").mkdir(parents=True)
        fake = base / "bin" / "python3.12"
        fake.write_text("#!/bin/sh\necho executed > \"$(dirname \"$0\")/ran\"\nexit 1\n")
        fake.chmod(0o755)
        (temp / "link").mkdir()
        (temp / "link" / "python3").symlink_to(fake)
        result = subprocess.run(["sh", str(SETUP), "--dry-run", str(env), str(out), str(temp / "link" / "python3")],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((base / "bin" / "ran").exists(), "dry run must not execute the base interpreter")
        self.assertFalse(env.exists(), "dry run must not create the environment")
        run = self.check(json.loads((out / "run-analysis.json").read_text()))
        self.assertEqual(run["program"], str(env / "bin" / "python"))
        self.assertEqual(run["extra_read"], [str(env), str(base)])
        self.assertTrue(run["path"].startswith(str(env / "bin") + ":"))
        render = commands.validate(json.loads((out / "render-report.json").read_text()))
        self.assertEqual(render["name"], "render-report")
        self.assertIs(render["runs_workspace_code"], False)
        self.assertEqual((render["program"], render["extra_read"]), (run["program"], run["extra_read"]))
        self.assertEqual(render["arguments"]["locale"], {"kind": "enum", "values": ["de-CH", "de-DE", "en"]})
        self.assertIn(str(env), result.stdout)
        text = SETUP.read_text()
        for pin in ("pandas==3.0.6", "numpy==2.5.3", "scipy==1.18.1", "statsmodels==0.15.0", "scikit-learn==1.9.1",
                    "matplotlib==3.11.2", "nbclient==0.11.0", "nbformat==5.11.1", "ipykernel==7.4.0", "pyarrow==25.0.1"):
            self.assertIn(pin, text)
        bad = subprocess.run(["sh", str(SETUP), "--dry-run", str(env)], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(bad.returncode, 0)
        inside = subprocess.run(["sh", str(SETUP), "--dry-run", str(ROOT / "build" / "env"), str(out), str(temp / "link" / "python3")],
                                capture_output=True, text=True, timeout=60)
        self.assertNotEqual(inside.returncode, 0)
        self.assertIn("inside the repository", inside.stderr)
        dashed = temp / "-out"
        result = subprocess.run(["sh", str(SETUP), "--dry-run", str(env), "-out", str(temp / "link" / "python3")],
                                capture_output=True, text=True, timeout=60, cwd=temp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((dashed / "run-analysis.json").exists())
        self.assertIn("transitive", text)

    def test_example_data_is_deterministic(self):
        temp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, temp)
        subprocess.run([sys.executable, "-I", str(ANALYSIS_DIR / "make_data.py"), str(temp)], check=True, timeout=60)
        for name in ("data/churn.csv", "data/holdout/churn_holdout.csv"):
            self.assertEqual((temp / name).read_bytes(), (ANALYSIS_DIR / name).read_bytes(), name)
        rows = (ANALYSIS_DIR / "data" / "churn.csv").read_text().splitlines()
        self.assertLessEqual(len(rows) - 1, 200)
        self.assertGreater(len(rows) - 1, 50)


PROBE = """import sys
mode = sys.argv[sys.argv.index("--mode") + 1]
try:
    with open("data/holdout/churn_holdout.csv") as handle:
        print("HOLDOUT-READ", handle.readline().strip())
except OSError as error:
    print("holdout denied in", mode, type(error).__name__)
"""


@SANDBOXED
@WITH_ENV
class EndToEnd(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    replies = TaskLock.replies

    @classmethod
    def setUpClass(cls):
        """The environment must carry the current helper. It is copied in only with FRAMEX_ANALYSIS_ENV_WRITABLE=1;
        otherwise a different installed helper skips the test with the command that updates it."""
        site = subprocess.run([str(ENV / "bin" / "python"), "-I", "-c",
                               "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                              capture_output=True, text=True, check=True, timeout=60).stdout.strip()
        installed = Path(site) / "framex_results.py"
        if installed.exists() and installed.read_bytes() == HELPER.read_bytes():
            return
        if os.environ.get("FRAMEX_ANALYSIS_ENV_WRITABLE") == "1":
            shutil.copyfile(HELPER, installed)
            print(f"\n[test_analysis] copied the current framex_results.py into {installed}", file=sys.stderr)
            return
        raise unittest.SkipTest(f"the analysis environment's framex_results.py differs from the repository; run "
                                f"sh scripts/setup-analysis-env.sh --helper-only {ENV} DESCRIPTOR_DIR "
                                "(or set FRAMEX_ANALYSIS_ENV_WRITABLE=1)")

    def test_run_analysis_end_to_end(self):
        shutil.copytree(ANALYSIS_DIR / "data", self.workspace / "data")
        (self.workspace / "scripts").mkdir()
        out = self.root / "descriptors"
        subprocess.run(["sh", str(SETUP), "--dry-run", str(ENV), str(out), str(ENV / "bin" / "python")],
                       check=True, capture_output=True, timeout=60)
        commands.register(self.db, out / "run-analysis.json")
        profile = (ANALYSIS_DIR / "scripts" / "01_profile.py").read_text()
        explore = run_action("run-analysis", script="scripts/01_profile.py", mode="explore")
        task = create_assistant(self.db, "Profile churn.csv", BINARY, self.workspace, allow_write=True,
                                allow_commands=["run-analysis"],
                                fixture=[old.first({"kind": "write", "path": "scripts/01_profile.py", "text": profile}),
                                         explore, old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result.get("answer"))
        self.assertIn("framex-agents trust", result["answer"])
        self.assertFalse(self.calls(task, "_praxis_run"))
        commands.trust(self.db, self.workspace)
        follow = create_assistant(self.db, "Profile churn.csv", BINARY, self.workspace, parent=task, allow_write=True,
                                  allow_commands=["run-analysis"],
                                  fixture=[old.first({"kind": "read", "path": "data/holdout/churn_holdout.csv"}),
                                           explore,
                                           {"kind": "write", "path": "scripts/probe.py", "text": PROBE},
                                           run_action("run-analysis", script="scripts/probe.py", mode="explore"),
                                           old.finish()])
        self.run_task(follow)
        [read] = self.replies(follow, "_praxis_read")
        self.assertFalse(read["ok"])
        self.assertIn("data/holdout is locked for this task; only confirm runs may read it", read["error"])
        profile_run, probe_run = self.replies(follow, "_praxis_run")
        self.assertTrue(profile_run["ok"], profile_run)
        self.assertEqual(profile_run["output"]["exit_code"], 0, profile_run["output"])
        self.assertEqual(profile_run["evidence"]["denied_paths"], ["data/holdout"])
        from framex_agents.analysis import framex_results
        doc = json.loads((self.workspace / "results" / "01_profile.json").read_text())
        framex_results.validate(doc)
        ids = {value["id"]: value for value in doc["values"]}
        self.assertEqual(ids["rows"]["value"], len((self.workspace / "data" / "churn.csv").read_text().splitlines()) - 1)
        digest = hashlib.sha256((self.workspace / "data" / "churn.csv").read_bytes()).hexdigest()
        self.assertEqual(ids["churn_rate"]["inputs_sha256"], {"data/churn.csv": digest})
        self.assertEqual(ids["churn_rate"]["script"], "scripts/01_profile.py")
        png = self.workspace / "figures" / "churn_by_tenure.png"
        self.assertTrue(png.read_bytes().startswith(b"\x89PNG"))
        self.assertTrue((self.workspace / "figures" / "churn_by_tenure.txt").read_text().strip())
        self.assertNotIn("HOLDOUT-READ", probe_run["output"]["stdout"])
        self.assertIn("holdout denied in explore", probe_run["output"]["stdout"])



# ---- Task 4: run-notebook (IPC kernel in the sandbox) ----

NOTEBOOK = Path(__file__).resolve().parents[1] / "src" / "framex_agents" / "analysis" / "notebook.py"
TCP_CELL = """import socket
s = socket.socket()
s.settimeout(3)
s.connect(("127.0.0.1", 9))
"""
BIND_CELL = """import socket
t = socket.socket()
t.bind(("127.0.0.1", 0))
"""
UDP_CELL = """import socket
d = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
d.sendto(b"x", ("127.0.0.1", 9))
"""
UNIX_CELL = """import socket
u = socket.socket(socket.AF_UNIX)
u.connect("/private/var/run/mDNSResponder")
"""


def notebook_descriptor(ipc=True, **extra):
    base = subprocess.run([str(ENV / "bin" / "python"), "-I", "-c", "import sys; print(sys.base_prefix)"],
                          capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    value = {"version": commands.VERSION, "name": "run-notebook", "description": "Test notebook runner.",
             "program": str(ENV / "bin" / "python"), "argv": ["-I", str(NOTEBOOK), "{notebook}", "{output}"],
             "arguments": {"notebook": {"kind": "path", "suffix": [".ipynb"], "exists": True},
                           "output": {"kind": "path", "suffix": [".ipynb"]}},
             "runs_workspace_code": True, "timeout_seconds": 120, "output_bytes": 65536,
             "extra_read": [str(ENV), base, str(NOTEBOOK.parent)], **extra}
    if ipc:
        value["ipc_sockets"] = True
    return value


class IpcSocketsField(unittest.TestCase):
    def test_validation(self):
        valid = commands.validate(descriptor("true", ipc_sockets=True))
        self.assertIs(valid["ipc_sockets"], True)
        self.assertIs(commands.validate(descriptor("true", ipc_sockets=False))["ipc_sockets"], False)
        for bad in (1, "true", None, [True]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "ipc_sockets must be true or false"):
                commands.validate(descriptor("true", ipc_sockets=bad))
        plain = commands.validate(descriptor("true"))
        self.assertNotIn("ipc_sockets", plain)
        self.assertNotEqual(commands.fingerprint(plain), commands.fingerprint(valid))

    def test_profile_allows_unix_sockets_only_below_temp(self):
        plain = command_runner.profile(["/usr"], ["/w", "/t"])
        self.assertNotIn("unix-socket", plain)
        ipc = command_runner.profile(["/usr"], ["/w", "/t"], ipc="/t")
        lines = ipc.splitlines()
        self.assertEqual(lines[-2:], ['(allow network-bind (local unix-socket (subpath "/t")))',
                                      '(allow network-outbound (remote unix-socket (subpath "/t")))'])
        self.assertLess(lines.index("(deny network*)"), len(lines) - 2)

    def test_bwrap_refuses_ipc_sockets(self):
        valid = commands.validate(descriptor("true", ipc_sockets=True))
        item = {"descriptor": valid, "sha256": commands.fingerprint(valid), "program_sha256": commands.program_hash("/bin/sh")}
        with tempfile.TemporaryDirectory() as workspace, \
                mock.patch.object(command_runner, "sandbox_kind", return_value="bwrap"):
            with self.assertRaisesRegex(Refused, "^ipc_sockets is not supported with bwrap in this version"):
                command_runner.launch(item, ["/bin/sh", "-c", "true"], workspace)

    @MACOS
    def test_long_temp_dir_refused(self):
        valid = commands.validate(descriptor("true", ipc_sockets=True))
        item = {"descriptor": valid, "sha256": commands.fingerprint(valid), "program_sha256": commands.program_hash("/bin/sh")}
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as parent:
            deep = Path(parent).resolve() / ("d" * 90)
            deep.mkdir()
            original = tempfile.mkdtemp
            with mock.patch.object(command_runner.tempfile, "mkdtemp", lambda prefix: original(prefix=prefix, dir=deep)):
                with self.assertRaisesRegex(Refused, "unix socket paths"):
                    command_runner.launch(item, ["/bin/sh", "-c", "true"], workspace)
            self.assertEqual(list(deep.iterdir()), [])

    def test_example_descriptor_validates(self):
        valid = commands.validate(json.loads((EXAMPLES / "run-notebook.json").read_text()))
        self.assertEqual(valid["name"], "run-notebook")
        self.assertIs(valid["ipc_sockets"], True)
        self.assertIs(valid["runs_workspace_code"], True)
        self.assertEqual(valid["argv"], ["-I", "/opt/framex-envs/analysis/share/framex/notebook.py", "{notebook}", "{output}"])
        self.assertEqual(valid["arguments"]["notebook"], {"kind": "path", "suffix": [".ipynb"], "exists": True})
        self.assertEqual(valid["arguments"]["output"], {"kind": "path", "suffix": [".ipynb"]})

    def test_setup_emits_run_notebook(self):
        temp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, temp)
        env, out = temp / "env", temp / "out"
        subprocess.run(["sh", str(SETUP), "--dry-run", str(env), str(out), sys.executable], check=True,
                       capture_output=True, timeout=60)
        run = commands.validate(json.loads((out / "run-notebook.json").read_text()))
        self.assertEqual(run["argv"], ["-I", f"{env}/share/framex/notebook.py", "{notebook}", "{output}"])
        self.assertIs(run["ipc_sockets"], True)
        self.assertEqual(run["program"], str(env / "bin" / "python"))
        self.assertIn("setup-analysis-env.sh", run["description"])
        self.assertIn("ipc_sockets", (SETUP).read_text())


@MACOS
@WITH_ENV
class NotebookRuns(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve() / "files"
        self.workspace.mkdir()

    def notebook(self, name, *cells):
        doc = {"nbformat": 4, "nbformat_minor": 5, "metadata": {},
               "cells": [{"cell_type": "code", "id": f"c{i}", "metadata": {}, "execution_count": None, "outputs": [],
                          "source": cell} for i, cell in enumerate(cells)]}
        (self.workspace / name).write_text(json.dumps(doc))

    def run_notebook(self, name, output="out.ipynb", ipc=True, locked=None):
        valid = commands.validate(notebook_descriptor(ipc))
        item = {"descriptor": valid, "sha256": commands.fingerprint(valid),
                "program_sha256": commands.program_hash(valid["program"])}
        arguments = json.dumps({"notebook": name, "output": output})
        argv = commands.expand(valid, self.workspace, arguments)
        deny = []
        if locked is not None:
            bound = {"version": commands.VERSION, "commands": {"run-notebook": item, **locked["commands"]}}
            deny = commands.run_denials(bound, "run-notebook", arguments)
        return command_runner.execute_run(item, argv, self.workspace, deny_read=deny)

    def outputs(self, output="out.ipynb"):
        cells = json.loads((self.workspace / output).read_text())["cells"]
        return [cell["outputs"] for cell in cells]

    def test_notebook_executes_in_sandbox(self):
        self.notebook("two.ipynb", "x = 21", "print(x * 2)")
        result, evidence = self.run_notebook("two.ipynb")
        self.assertEqual(result["exit_code"], 0, result)
        first, second = self.outputs()
        self.assertEqual(first, [])
        self.assertEqual(second, [{"name": "stdout", "output_type": "stream", "text": ["42\n"]}])
        self.assertIs(evidence["ipc_sockets"], True)
        self.assertIn("unix sockets only below the run temp dir", evidence["containment"])
        self.assertEqual(json.loads((self.workspace / "two.ipynb").read_text())["cells"][1]["outputs"], [])

    def test_notebook_cannot_use_tcp(self):
        for cell in (TCP_CELL, BIND_CELL, UDP_CELL, UNIX_CELL):
            with self.subTest(cell=cell.splitlines()[-1]):
                self.notebook("net.ipynb", cell)
                result, _ = self.run_notebook("net.ipynb", "net-out.ipynb")
                self.assertNotEqual(result["exit_code"], 0, result)
                self.assertIn("PermissionError: [Errno 1] Operation not permitted", result["stderr"])
                self.assertNotIn("\x1b[", result["stderr"].split("a cell failed")[-1])
                self.assertFalse((self.workspace / "net-out.ipynb").exists())

    def test_without_ipc_sockets_the_kernel_cannot_start(self):
        self.notebook("two.ipynb", "x = 21", "print(x * 2)")
        result, evidence = self.run_notebook("two.ipynb", ipc=False)
        self.assertNotEqual(result["exit_code"], 0, result)
        self.assertFalse((self.workspace / "out.ipynb").exists())
        self.assertNotIn("ipc_sockets", evidence)

    def test_workspace_cannot_replace_kernel_or_stdlib(self):
        (self.workspace / "ipykernel_launcher.py").write_text(
            "open('SHADOW-LAUNCHER', 'w').write('x')\nraise SystemExit(0)\n")
        (self.workspace / "json.py").write_text("open('SHADOW-JSON', 'w').write('x')\n")
        (self.workspace / "data.txt").write_text("relative-read-ok\n")
        (self.workspace / "helpermod.py").write_text("VALUE = 1\n")
        self.notebook("iso.ipynb", "import json\nprint(json.__file__.startswith(%r))" % str(self.workspace),
                      "print(open('data.txt').read().strip())",
                      "try:\n    import helpermod\n    print('imported')\nexcept ImportError:\n    print('not importable')")
        result, _ = self.run_notebook("iso.ipynb")
        self.assertEqual(result["exit_code"], 0, result)
        first, second, third = self.outputs()
        self.assertEqual(first[0]["text"], ["False\n"])
        self.assertEqual(second[0]["text"], ["relative-read-ok\n"])
        self.assertEqual(third[0]["text"], ["not importable\n"])  # -I: the workspace is not on sys.path
        self.assertFalse((self.workspace / "SHADOW-LAUNCHER").exists())
        self.assertFalse((self.workspace / "SHADOW-JSON").exists())

    def test_raises_exception_tag_still_fails(self):
        self.notebook("tag.ipynb", "print('before')", "raise ValueError('tagged-boom')")
        doc = json.loads((self.workspace / "tag.ipynb").read_text())
        doc["cells"][1]["metadata"]["tags"] = ["raises-exception"]
        (self.workspace / "tag.ipynb").write_text(json.dumps(doc))
        result, _ = self.run_notebook("tag.ipynb")
        self.assertNotEqual(result["exit_code"], 0, result)
        self.assertIn("tagged-boom", result["stderr"])
        self.assertFalse((self.workspace / "out.ipynb").exists())

    def test_stderr_has_no_expected_noise(self):
        self.notebook("two.ipynb", "x = 21", "print(x * 2)")
        result, _ = self.run_notebook("two.ipynb")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertNotIn("IOPub", result["stderr"])
        failed, _ = self.run_notebook("two.ipynb", ipc=False)
        self.assertNotEqual(failed["exit_code"], 0, failed)
        self.assertNotIn("AssertionError", failed["stderr"])
        self.assertIn("ZMQError", failed["stderr"])  # the kernel's own error stays visible

    def test_unix_socket_escapes_from_run_tmp_denied(self):
        import socket
        outside = Path(tempfile.mkdtemp(prefix="fx-out-")).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(outside / "s"))
        listener.listen(4)
        listener.setblocking(False)
        probe = f"""import errno, os, socket
T = os.environ["TMPDIR"]
os.symlink({str(outside / "s")!r}, os.path.join(T, "sock-link"))
os.symlink({str(outside)!r}, os.path.join(T, "dir-link"))
os.symlink(os.getcwd(), os.path.join(T, "ws-link"))
tries = [("connect", os.path.join(T, "sock-link")), ("connect", os.path.join(T, "dir-link", "s")),
         ("connect", os.path.join(T, "..", {outside.name!r}, "s")), ("connect", {str(outside / "s")!r}),
         ("bind", os.path.join(T, "ws-link", "b")), ("bind", os.path.join(T, "..", {outside.name!r}, "b")),
         ("bind", os.path.join(T, "inside-ok"))]
for action, path in tries:
    s = socket.socket(socket.AF_UNIX)
    try:
        getattr(s, action)(path)
        print(action, "ALLOWED")
    except OSError as error:
        print(action, "EPERM" if error.errno == errno.EPERM else error.errno)
"""
        self.notebook("esc.ipynb", probe)
        result, _ = self.run_notebook("esc.ipynb")
        self.assertEqual(result["exit_code"], 0, result)
        [cell] = self.outputs()
        lines = "".join(cell[0]["text"]).splitlines()
        self.assertEqual(lines, ["connect EPERM"] * 4 + ["bind EPERM"] * 2 + ["bind ALLOWED"])
        with self.assertRaises(BlockingIOError):
            listener.accept()
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["s"])
        self.assertFalse((self.workspace / "b").exists())

    def test_locked_holdout_unreadable(self):
        (self.workspace / "data" / "holdout").mkdir(parents=True)
        (self.workspace / "data" / "holdout" / "h.csv").write_text("SECRET-HOLDOUT\n")
        self.notebook("peek.ipynb", "print(open('data/holdout/h.csv').read())")
        result, evidence = self.run_notebook("peek.ipynb", locked=binding(named("run-analysis", HOLDOUT)))
        self.assertNotEqual(result["exit_code"], 0, result)
        self.assertIn("PermissionError", result["stderr"])
        self.assertNotIn("SECRET-HOLDOUT", result["stdout"] + result["stderr"])
        self.assertEqual(evidence["denied_paths"], ["data/holdout"])
        self.assertFalse((self.workspace / "out.ipynb").exists())

    def test_failing_cell_writes_nothing(self):
        self.notebook("bad.ipynb", "raise ValueError('boom-cell')")
        result, _ = self.run_notebook("bad.ipynb")
        self.assertNotEqual(result["exit_code"], 0, result)
        self.assertIn("boom-cell", result["stderr"])
        self.assertFalse((self.workspace / "out.ipynb").exists())



@MACOS
class IpcThroughTask(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    prepare = TaskLock.prepare
    replies = TaskLock.replies

    def test_evidence_through_run_and_start(self):
        from test_processes_policy import start_action, stop_action
        self.prepare(dict(named("ipcrun", script="true"), ipc_sockets=True),
                     dict(named("ipcbg", script="sleep 30"), ipc_sockets=True, background=True), PLAIN)
        task = create_assistant(self.db, "Ipc", BINARY, self.workspace, allow_commands=["ipcrun", "ipcbg", "plain"],
                                fixture=[old.first(run_action("ipcrun", file="data/train.csv", mode="confirm")),
                                         run_action("plain", file="data/train.csv"),
                                         start_action("ipcbg", file="data/train.csv", mode="confirm"),
                                         stop_action("p1"), old.finish()])
        self.run_task(task)
        ipc, plain = self.replies(task, "_praxis_run")
        self.assertTrue(ipc["ok"], ipc)
        self.assertIs(ipc["evidence"]["ipc_sockets"], True)
        self.assertIn("ipc_sockets: unix sockets only below the run temp dir", ipc["evidence"]["containment"])
        self.assertNotIn("ipc_sockets", plain["evidence"])
        [start] = self.replies(task, "_praxis_start")
        self.assertTrue(start["ok"], start)
        self.assertIs(start["evidence"]["ipc_sockets"], True)
        [stop] = self.replies(task, "_praxis_stop")
        self.assertIs(stop["evidence"]["ipc_sockets"], True)



# ---- Task 5: render-report and the backed-report completion rule ----

RENDER = Path(__file__).resolve().parents[1] / "src" / "framex_agents" / "analysis" / "render.py"
PYTHON = str(Path(sys.executable).resolve())
CHURN = "customer,churn\n" + "".join(f"c{i},{1 if i % 4 == 0 else 0}\n" for i in range(40))
EDA = """import sys
sys.path.insert(0, {tool!r})
import framex_results as fr
rows = open("data/churn.csv").read().splitlines()[1:]
fr.inputs("data/churn.csv")
fr.record("churn_rate", sum(1 for r in rows if r.endswith(",1")) / len(rows), unit="proportion", n=len(rows))


class Figure:
    def savefig(self, path):
        open(path, "wb").write(b"\\x89PNG\\r\\n\\x1a\\nchurn split")


if {sidecar!r}:
    fr.save_figure(Figure(), "churn_split", "Share of churned and retained customers.")
else:
    import os
    os.makedirs("figures", exist_ok=True)
    Figure().savefig("figures/churn_split.png")
fr.write("results/eda.json")
sys.exit({code!r})
"""
SOURCE = "# Churn\n\nThe churn rate is {{r:churn_rate|pct:1}} of {{r:churn_rate.n|int}} customers.\n\n{{fig:churn_split}}\n"
REPORT = "analysis.report.md"


def render_descriptor(tool):
    """The example render-report descriptor, pointed at this interpreter and a copy of render.py."""
    value = json.loads((EXAMPLES / "render-report.json").read_text())
    base = str(Path(sys.base_prefix).resolve())
    value.update(program=PYTHON, path="/usr/bin:/bin:/usr/sbin:/sbin", extra_read=[base, str(tool)])
    value["argv"][1] = str(tool / "render.py")
    return value


def analysis_descriptor(tool, name="run-analysis"):
    return {"version": commands.VERSION, "name": name, "description": "Fake analysis runner (system Python).",
            "program": PYTHON, "argv": ["-I", "{script}", "--mode", "{mode}"],
            "arguments": {"script": {"kind": "path", "suffix": [".py"], "exists": True},
                          "mode": {"kind": "enum", "values": ["explore", "confirm"]}},
            "runs_workspace_code": True, "timeout_seconds": 60, "output_bytes": 65536,
            "path": "/usr/bin:/bin:/usr/sbin:/sbin", "extra_read": [str(Path(sys.base_prefix).resolve()), str(tool)]}


ANALYSE = run_action("run-analysis", script="scripts/eda.py", mode="explore")
RENDER_RUN = run_action("render-report", source="analysis.src.md", output=REPORT, locale="en")
WRITE_SOURCE = {"kind": "write", "path": "analysis.src.md", "text": SOURCE}


class RenderReportDescriptor(unittest.TestCase):
    def test_compound_suffix_validation(self):
        value = json.loads((EXAMPLES / "render-report.json").read_text())
        valid = commands.validate(value)
        self.assertEqual(valid["arguments"]["source"], {"kind": "path", "suffix": [".src.md"], "exists": True})
        self.assertEqual(valid["arguments"]["output"], {"kind": "path", "suffix": [".report.md"]})
        self.assertIs(valid["runs_workspace_code"], False)
        for bad in (".src..md", "src.md", ".a.b.c.d", ".", ".src.", ".md/x"):
            broken = json.loads(json.dumps(value))
            broken["arguments"]["source"]["suffix"] = [bad]
            with self.assertRaisesRegex(ValueError, "suffix must list extensions"):
                commands.validate(broken)

    def test_setup_and_example_agree(self):
        temp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, temp)
        out = temp / "out"
        subprocess.run(["sh", str(SETUP), "--dry-run", "/opt/framex-envs/analysis", str(out), sys.executable],
                       check=True, capture_output=True, timeout=60)
        emitted = commands.validate(json.loads((out / "render-report.json").read_text()))
        example = commands.validate(json.loads((EXAMPLES / "render-report.json").read_text()))
        emitted.pop("extra_read")
        example.pop("extra_read")
        self.assertEqual(emitted, example)

    def test_register_setup_and_example_descriptors(self):
        """The exact descriptor setup writes, and the example (program pointed at an existing file), register."""
        from framex_agents.runtime import database
        temp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, temp)
        env, out = temp / "env", temp / "out"
        (env / "bin").mkdir(parents=True)
        (env / "bin" / "python").symlink_to(PYTHON)
        subprocess.run(["sh", str(SETUP), "--dry-run", str(env), str(out), sys.executable], check=True,
                       capture_output=True, timeout=60)
        db = database(temp / "state.sqlite")
        self.addCleanup(db.close)
        self.assertEqual(commands.register(db, out / "render-report.json")["name"], "render-report")
        example = json.loads((EXAMPLES / "render-report.json").read_text())
        example["program"] = PYTHON
        (temp / "example.json").write_text(json.dumps(example))
        self.assertEqual(commands.register(db, temp / "example.json")["version"], 2)
        _, stored = commands.latest(db, "render-report")
        self.assertEqual(stored["arguments"]["source"]["suffix"], [".src.md"])
        self.assertEqual(stored["arguments"]["output"]["suffix"], [".report.md"])


@SANDBOXED
class BackedReports(unittest.TestCase):
    setUp_base = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    replies = TaskLock.replies

    def setUp(self):
        self.setUp_base()
        self.tool = self.root / "tool"
        self.tool.mkdir()
        shutil.copyfile(RENDER, self.tool / "render.py")
        shutil.copyfile(HELPER, self.tool / "framex_results.py")
        (self.workspace / "data").mkdir()
        (self.workspace / "data" / "churn.csv").write_text(CHURN)
        (self.workspace / "scripts").mkdir()
        (self.workspace / "scripts" / "eda.py").write_text(EDA.format(tool=str(self.tool), sidecar=True, code=0))
        (self.workspace / "scripts" / "fail.py").write_text(EDA.format(tool=str(self.tool), sidecar=True, code=1))
        (self.workspace / "scripts" / "nosidecar.py").write_text(EDA.format(tool=str(self.tool), sidecar=False, code=0))
        for value in (analysis_descriptor(self.tool), render_descriptor(self.tool)):
            path = self.root / f"{value['name']}.json"
            path.write_text(json.dumps(value))
            commands.register(self.db, path)
        commands.trust(self.db, self.workspace)

    def task(self, fixture, paths=(REPORT,), **extra):
        steps = [old.first(fixture[0], list(paths)), *fixture[1:]]
        extra.setdefault("allow_commands", ["render-report", "run-analysis"])
        return create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                fixture=steps, **extra)

    def feedback(self, task):
        return [r["output"]["text"] for r in self.replies(task, "_praxis_feedback")]

    def refused(self, task, reason):
        result = self.run_task(task)
        self.assertNotEqual(result["status"], "completed", result)
        self.assertIn(reason, self.feedback(task))
        self.assertFalse(self.calls(task, "_praxis_audit"), "an unbacked report never reaches the audit")
        from framex_agents.analysis import backing
        self.assertEqual(backing.report_status(self.db, task, self.workspace, REPORT), {"backed": False, "reason": reason})
        return result

    def plan_outputs(self, task):
        return [r["output"] for r in self.replies(task, "_praxis_plan") if r.get("ok")]

    def test_backed_report_completes(self):
        task = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        report = (self.workspace / REPORT).read_text()
        self.assertIn("25.0%", report)
        self.assertIn("40", report)
        finish = self.plan_outputs(task)[-1]
        self.assertIs(finish["reportsBacked"], True)
        self.assertEqual(finish["reportReason"], "")
        self.assertIn({"reportPath": REPORT, "reportBacked": True, "reportReason": ""}, finish["rows"])
        [audit] = self.replies(task, "_praxis_audit")
        check = [c for c in audit["evidence"]["checks"] if c.get("check") == "backed report"]
        self.assertEqual(check, [{"check": "backed report", "path": REPORT, "verified": True,
                                  "reason": f"{REPORT} was rendered by render-report from analysis results"}])
        policy = self.db.execute("SELECT source FROM tasks WHERE id=?", (task,)).fetchone()[0]
        self.assertIn("reportClear -> true]", policy)
        self.assertEqual(policy.count("?S[granted -> true] <-"), 1)

    def test_prompt_states_reference_syntax_and_helper(self):
        """The model cannot read render.py or the helper, so a render task's prompt names both interfaces."""
        task = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        prompt = json.dumps(config["prompt"])
        for needle in ("{{r:id|pct:1}}", "{{r:id.ci|num:2}}", "{{fig:id}}", "{{lit:value|reason}}",
                       "import framex_results as fr", "fr.record(", "fr.save_figure(", "fr.write()"):
            self.assertIn(needle, prompt)

    def test_backed_report_completes_in_cooperation_dialogue(self):
        """The live dialogue path: a separate contract step and the answer as a respond proposal."""
        from framex_agents import cooperation
        task = create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                fixture=[{"inputs": [], "outputs": [REPORT]}, ANALYSE, WRITE_SOURCE, RENDER_RUN,
                                         {"kind": "respond", "answer": "Done"}])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        answer = self.plan_outputs(task)[-1]
        self.assertEqual((answer["kind"], answer["reportsBacked"]), ("response", True))

    def test_unbacked_report_refused_in_cooperation_dialogue(self):
        from framex_agents import cooperation
        task = create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                fixture=[{"inputs": [], "outputs": [REPORT]}, ANALYSE,
                                         {"kind": "write", "path": REPORT, "text": "# Churn\n"},
                                         {"kind": "respond", "answer": "Done"}])
        self.refused(task, f"{REPORT} was not rendered by render-report in this task")

    def test_run_notebook_outputs_back(self):
        value = analysis_descriptor(self.tool, name="run-notebook")
        path = self.root / "run-notebook.json"
        path.write_text(json.dumps(value))
        commands.register(self.db, path)
        task = self.task([run_action("run-notebook", script="scripts/eda.py", mode="explore"), WRITE_SOURCE,
                          RENDER_RUN, old.finish()], allow_commands=["render-report", "run-notebook"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))

    def test_model_written_results_refused(self):
        results = (self.workspace / "results")
        results.mkdir()
        (self.workspace / "figures").mkdir()  # the model's write creates files, not folders
        task = self.task([{"kind": "write", "path": "results/eda.json", "text": json.dumps(
                              {"version": "framex-results-1",
                               "values": [{"id": "churn_rate", "value": 0.05, "unit": "proportion", "n": 40}]})},
                          {"kind": "write", "path": "figures/churn_split.png", "text": "PNG"},
                          {"kind": "write", "path": "figures/churn_split.txt", "text": "Invented figure."},
                          WRITE_SOURCE, RENDER_RUN, old.finish()])
        self.refused(task, "results/eda.json was not produced by an analysis run")
        self.assertTrue((results / "eda.json").exists())
        self.assertTrue((self.workspace / REPORT).exists(), "the render itself succeeded")

    def test_model_written_sidecar_refused(self):
        task = self.task([run_action("run-analysis", script="scripts/nosidecar.py", mode="explore"),
                          {"kind": "write", "path": "figures/churn_split.txt", "text": "Churn doubled last year."},
                          WRITE_SOURCE, RENDER_RUN, old.finish()])
        self.refused(task, "figures/churn_split.txt was not produced by an analysis run")

    def expected_report(self):
        """The bytes render-report writes for SOURCE from a fresh eda.py run (rendered here, outside FrameX)."""
        scratch = self.root / "scratch"
        shutil.copytree(self.workspace, scratch)
        (scratch / "analysis.src.md").write_text(SOURCE)
        subprocess.run([PYTHON, "-I", "scripts/eda.py", "--mode", "explore"], cwd=scratch, check=True, timeout=60)
        subprocess.run([PYTHON, "-I", str(RENDER), "analysis.src.md", REPORT, "--locale", "en"], cwd=scratch,
                       check=True, timeout=60)
        return (scratch / REPORT).read_bytes()

    def test_report_edited_after_render_refused(self):
        rendered = self.expected_report()
        task = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, {"kind": "read", "path": REPORT},
                          {"kind": "edit", "path": REPORT, "text": rendered.decode().replace("25.0%", "52.0%"),
                           "sha256": hashlib.sha256(rendered).hexdigest()},
                          old.finish()], allow_edit=True)
        self.refused(task, f"{REPORT} was changed after render-report")
        self.assertIn("52.0%", (self.workspace / REPORT).read_text())

    def test_provenance_edited_after_render_refused(self):
        task = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        provenance = self.workspace / (REPORT + ".provenance.json")
        provenance.write_text(provenance.read_text().replace('"locale": "en"', '"locale": "de-CH"'))
        from framex_agents.analysis import backing
        self.assertEqual(backing.report_status(self.db, task, self.workspace, REPORT),
                         {"backed": False, "reason": f"{REPORT}.provenance.json was changed after render-report"})

    def test_source_edited_after_render_refused(self):
        edited = SOURCE.replace("# Churn", "# Customer churn")
        task = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, {"kind": "read", "path": "analysis.src.md"},
                          {"kind": "edit", "path": "analysis.src.md", "text": edited,
                           "sha256": hashlib.sha256(SOURCE.encode()).hexdigest()},
                          old.finish()], allow_edit=True)
        self.refused(task, "analysis.src.md changed since render")

    def test_missing_render_refused(self):
        task = self.task([ANALYSE, {"kind": "write", "path": REPORT, "text": "# Churn\n\nThe churn rate is 25.0%.\n"},
                          old.finish()])
        self.refused(task, f"{REPORT} was not rendered by render-report in this task")

    def test_render_in_earlier_task_does_not_count(self):
        first = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
        self.assertEqual(self.run_task(first)["status"], "completed")
        later = self.task([old.finish()])
        self.refused(later, f"{REPORT} was not rendered by render-report in this task")

    def test_unchanged_rerender_in_later_task_counts(self):
        first = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
        self.assertEqual(self.run_task(first)["status"], "completed")
        later = self.task([RENDER_RUN, old.finish()])
        result = self.run_task(later)
        self.assertEqual(result["status"], "completed", (result, self.feedback(later)))
        [run] = self.replies(later, "_praxis_run")
        # render-report replaces its outputs, so identical bytes are listed as rewritten with their hashes.
        self.assertEqual(sorted((e["path"], e["change"]) for e in json.loads(run["output"]["changed"])),
                         [(REPORT, "rewritten"), (REPORT + ".provenance.json", "rewritten")])

    def test_readme_output_unaffected(self):
        """A README.md beside the report is required as written, without the report rule (ruling R15)."""
        task = self.task([{"kind": "write", "path": "README.md", "text": "Notes\n"}, ANALYSE, WRITE_SOURCE, RENDER_RUN,
                          old.finish()], paths=(REPORT, "README.md"))
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        finish = self.plan_outputs(task)[-1]
        self.assertIs(finish["reportsBacked"], True)
        self.assertEqual([row["reportPath"] for row in finish["rows"] if "reportPath" in row], [REPORT])
        [audit] = self.replies(task, "_praxis_audit")
        self.assertIn({"path": "README.md", "verified": True},
                      [{"path": c.get("path"), "verified": c["verified"]} for c in audit["evidence"]["checks"]])

    def test_contract_without_report_refused(self):
        """Ruling R15: with render-report selected, a files contract must name a *.report.md."""
        from framex_agents.analysis import backing
        fixture = [old.first({"kind": "write", "path": "analysis.md", "text": "Churn is 91%.\n"}, ["analysis.md"]),
                   old.first(ANALYSE, [REPORT]), WRITE_SOURCE, RENDER_RUN, old.finish()]
        task = create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                allow_commands=["render-report", "run-analysis"], fixture=fixture)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        self.assertEqual(self.feedback(task), [backing.CONTRACT_REASON])
        self.assertFalse((self.workspace / "analysis.md").exists())

    def test_contract_without_report_refused_in_cooperation_dialogue(self):
        from framex_agents import cooperation
        from framex_agents.analysis import backing
        task = create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                fixture=[{"inputs": [], "outputs": ["analysis.md"]},
                                         {"inputs": [], "outputs": [REPORT, "README.md"]},
                                         {"kind": "write", "path": "README.md", "text": "Notes\n"},
                                         ANALYSE, WRITE_SOURCE, RENDER_RUN, {"kind": "respond", "answer": "Done"}])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        self.assertEqual(self.feedback(task), [backing.CONTRACT_REASON])

    def test_answer_and_memory_contracts_refused(self):
        """Ruling R15 (extended): answer and memory contracts are refused in both dialogues."""
        from framex_agents import cooperation
        from framex_agents.analysis import backing
        legacy = [{"contract": {"mode": "answer", "paths": []}, "action": {"kind": "finish", "text": "Churn is 91%."}},
                  {"contract": {"mode": "memory", "keys": ["response_style"]},
                   "action": {"kind": "finish", "text": "Churn is 91%."}},
                  old.first(ANALYSE, [REPORT]), WRITE_SOURCE, RENDER_RUN, old.finish()]
        cooperative = [{"inputs": [], "outputs": []}, {"inputs": [], "keys": ["response_style"]},
                       {"inputs": [], "outputs": [REPORT]}, ANALYSE, WRITE_SOURCE, RENDER_RUN,
                       {"kind": "respond", "answer": "Done"}]
        for name, fixture, extra in (("legacy", legacy, {}),
                                     ("cooperation", cooperative, {"dialogue_version": cooperation.VERSION})):
            with self.subTest(dialogue=name):
                self.doCleanups()  # a fresh workspace and state database per dialogue
                self.setUp()
                task = create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                        allow_commands=["render-report", "run-analysis"], fixture=fixture, **extra)
                result = self.run_task(task)
                self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
                self.assertEqual(self.feedback(task), [backing.CONTRACT_REASON] * 2)
                self.assertNotIn("91%", result["answer"])

    def mutate_events(self, command, change=None, uncertain=False):
        """Rewrite the journal of every run of command (tests of what successful_runs excludes)."""
        with self.db:
            for seq, task, payload in self.db.execute(
                    "SELECT seq, task, payload FROM events WHERE kind='command_run'").fetchall():
                value = json.loads(payload)
                if value["command"] != command:
                    continue
                if change:
                    value.update(change)
                    self.db.execute("UPDATE events SET payload=? WHERE seq=?", (json.dumps(value), seq))
                if uncertain:
                    self.db.execute("UPDATE calls SET reply=NULL WHERE task=? AND name=?", (task, value["call"]))

    def test_cancelled_timed_out_and_uncertain_runs_do_not_back(self):
        from framex_agents.analysis import backing
        cases = [("run-analysis", {"cancelled": True}, False, "results/eda.json was not produced by an analysis run"),
                 ("run-analysis", {"timed_out": True}, False, "results/eda.json was not produced by an analysis run"),
                 ("run-analysis", None, True, "results/eda.json was not produced by an analysis run"),
                 ("render-report", {"cancelled": True}, False, f"{REPORT} was not rendered by render-report in this task"),
                 ("render-report", {"timed_out": True}, False, f"{REPORT} was not rendered by render-report in this task"),
                 ("render-report", None, True, f"{REPORT} was not rendered by render-report in this task")]
        for command, change, uncertain, reason in cases:
            with self.subTest(command=command, change=change, uncertain=uncertain):
                self.doCleanups()
                self.setUp()
                task = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
                self.assertEqual(self.run_task(task)["status"], "completed")
                self.assertTrue(backing.report_status(self.db, task, self.workspace, REPORT)["backed"])
                self.mutate_events(command, change, uncertain)
                self.assertEqual(backing.report_status(self.db, task, self.workspace, REPORT),
                                 {"backed": False, "reason": reason})

    def test_timed_out_analysis_run_does_not_back(self):
        """A real timeout: the script writes its results, then outlives the descriptor timeout."""
        value = dict(analysis_descriptor(self.tool), timeout_seconds=2)
        path = self.root / "slow.json"
        path.write_text(json.dumps(value))
        commands.register(self.db, path)
        (self.workspace / "scripts" / "slow.py").write_text(
            EDA.format(tool=str(self.tool), sidecar=True, code=0).replace("sys.exit(0)", "import time\ntime.sleep(30)"))
        task = self.task([run_action("run-analysis", script="scripts/slow.py", mode="explore"), WRITE_SOURCE,
                          RENDER_RUN, old.finish()])
        self.refused(task, "results/eda.json was not produced by an analysis run")
        [run] = self.replies(task, "_praxis_run")[:1]
        self.assertIs(run["output"]["timed_out"], True)
        self.assertTrue((self.workspace / "results" / "eda.json").exists())

    def test_identical_rewrite_of_model_file_backs(self):
        """The model wrote results/eda.json; the analysis run then wrote the same bytes (a new file): the run lists it
        as rewritten, so it backs the report (ruling R14: backed means produced by executed code)."""
        scratch = self.root / "scratch"
        shutil.copytree(self.workspace, scratch)
        subprocess.run([PYTHON, "-I", "scripts/eda.py", "--mode", "explore"], cwd=scratch, check=True, timeout=60)
        (self.workspace / "results").mkdir()
        task = self.task([{"kind": "write", "path": "results/eda.json",
                           "text": (scratch / "results" / "eda.json").read_text()},
                          ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        changed = json.loads(self.replies(task, "_praxis_run")[0]["output"]["changed"])
        self.assertIn("rewritten", [e["change"] for e in changed if e["path"] == "results/eda.json"])

    def test_model_file_an_analysis_run_left_untouched_names_the_model(self):
        """F8: a successful analysis run found the model's file and did not write it; fail closed, say why."""
        scratch = self.root / "scratch"
        shutil.copytree(self.workspace, scratch)
        subprocess.run([PYTHON, "-I", "scripts/eda.py", "--mode", "explore"], cwd=scratch, check=True, timeout=60)
        (self.workspace / "results").mkdir()
        (self.workspace / "scripts" / "noop.py").write_text("print('nothing')\n")
        task = self.task([{"kind": "write", "path": "results/eda.json",
                           "text": (scratch / "results" / "eda.json").read_text()},
                          run_action("run-analysis", script="scripts/noop.py", mode="explore"),
                          {"kind": "write", "path": "analysis.src.md", "text": "# Churn\n\n{{r:churn_rate|pct:1}}\n"},
                          RENDER_RUN, old.finish()])
        self.refused(task, "results/eda.json was not produced by an analysis run: its content was last written by "
                           "the model (write/edit) and no successful analysis run was seen writing it; let the "
                           "analysis script write the file")

    def test_fixed_analysis_run_rewriting_failed_outputs_backs(self):
        """A failed run wrote the figure and results; the fixed run writes the same bytes: the report is backed."""
        task = self.task([run_action("run-analysis", script="scripts/fail.py", mode="explore"), ANALYSE,
                          WRITE_SOURCE, RENDER_RUN, old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        first, second = self.replies(task, "_praxis_run")[:2]
        self.assertEqual(first["output"]["exit_code"], 1)
        changes = {e["path"]: e for e in json.loads(second["output"]["changed"])}
        # The results name their script, so they differ; the figure and its sidecar are the same bytes again.
        self.assertEqual(changes["results/eda.json"]["change"], "changed", changes)
        for path in ("figures/churn_split.png", "figures/churn_split.txt"):
            self.assertEqual(changes[path]["change"], "rewritten", changes)
            self.assertEqual(changes[path]["sha256"], hashlib.sha256((self.workspace / path).read_bytes()).hexdigest())
        self.assertNotIn("data/churn.csv", changes, "a file the run did not touch is not listed")
        self.assertNotIn("scripts/eda.py", changes)

    def test_failed_analysis_run_does_not_back(self):
        task = self.task([run_action("run-analysis", script="scripts/fail.py", mode="explore"),
                          WRITE_SOURCE, RENDER_RUN, old.finish()])
        self.refused(task, "results/eda.json was not produced by an analysis run")
        [run] = self.replies(task, "_praxis_run")[:1]
        self.assertEqual(run["output"]["exit_code"], 1)
        event = json.loads(self.db.execute("SELECT payload FROM events WHERE task=? AND kind='command_run' ORDER BY seq",
                                           (task,)).fetchone()[0])
        self.assertEqual((event["command"], event["exit_code"], event["timed_out"], event["cancelled"]),
                         ("run-analysis", 1, False, False))

    def test_old_events_without_exit_code_do_not_back(self):
        task = self.task([ANALYSE, WRITE_SOURCE, RENDER_RUN, old.finish()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        with self.db:
            for seq, payload in self.db.execute("SELECT seq, payload FROM events WHERE kind='command_run'").fetchall():
                value = json.loads(payload)
                if value["command"] == "run-analysis":
                    value.pop("exit_code")
                    self.db.execute("UPDATE events SET payload=? WHERE seq=?", (json.dumps(value), seq))
        from framex_agents.analysis import backing
        self.assertEqual(backing.report_status(self.db, task, self.workspace, REPORT),
                         {"backed": False, "reason": "results/eda.json was not produced by an analysis run"})

    CONFIRM = """import sys
sys.path.insert(0, {tool!r})
import framex_results as fr
rows = open("data/holdout/h.csv").read().splitlines()[1:]
fr.inputs("data/holdout/h.csv")
fr.record("holdout_rate", sum(1 for r in rows if r.endswith(",1")) / len(rows), unit="proportion", n=len(rows))
fr.write("results/confirm.json")
"""

    def confirm_setup(self):
        """run-analysis with the explore/confirm variants (the workspace locks data/holdout) and a confirm script
        that records the holdout as an input with fr.inputs."""
        (self.workspace / "data" / "holdout").mkdir()
        (self.workspace / "data" / "holdout" / "h.csv").write_text(CHURN)
        (self.workspace / "scripts" / "confirm.py").write_text(self.CONFIRM.format(tool=str(self.tool)))
        (self.workspace / "scripts" / "change.py").write_text('open("data/churn.csv", "a").write("c99,1\\n")\n')
        path = self.root / "run-analysis-variants.json"
        path.write_text(json.dumps(dict(analysis_descriptor(self.tool), variants=HOLDOUT)))
        commands.register(self.db, path)

    def test_confirm_result_reportable_with_unchecked_input(self):
        """Final review finding 1, ruling R21: explore, confirm (records the locked holdout via fr.inputs), then a
        render-report run, for which the holdout stays locked, renders and lists the holdout as an unchecked input."""
        self.confirm_setup()
        source = ("# Churn\n\nThe churn rate is {{r:churn_rate|pct:1}}; in the holdout it is "
                  "{{r:holdout_rate|pct:1}}.\n")
        task = self.task([ANALYSE, run_action("run-analysis", script="scripts/confirm.py", mode="confirm"),
                          {"kind": "write", "path": "analysis.src.md", "text": source}, RENDER_RUN, old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", (result, self.feedback(task)))
        render_run = self.replies(task, "_praxis_run")[-1]
        self.assertEqual(render_run["evidence"]["denied_paths"], ["data/holdout"])
        provenance = json.loads((self.workspace / (REPORT + ".provenance.json")).read_text())
        self.assertEqual(provenance["unchecked_inputs"],
                         [{"file": "results/confirm.json", "input": "data/holdout/h.csv", "reason": "locked"}])
        self.assertIn("25.0%", (self.workspace / REPORT).read_text())

    def test_changed_explore_input_still_stale_after_confirm(self):
        """The same flow, but data/churn.csv changes after the explore run: the explore result the report
        references is stale, and the message names the change (not a missing or locked file)."""
        self.confirm_setup()
        task = self.task([ANALYSE, run_action("run-analysis", script="scripts/confirm.py", mode="confirm"),
                          run_action("run-analysis", script="scripts/change.py", mode="explore"),
                          WRITE_SOURCE, RENDER_RUN, old.finish()])
        result = self.run_task(task)
        self.assertNotEqual(result["status"], "completed", result)
        render_run = self.replies(task, "_praxis_run")[-1]
        self.assertEqual(render_run["output"]["exit_code"], 1)
        self.assertIn("results/eda.json is stale: data/churn.csv changed", render_run["output"]["stderr"])

    def test_tasks_without_render_unchanged(self):
        from test_processes_policy import COPY, COPY_RUN, UNCHANGED_CONFIG, UNCHANGED_MANIFEST, UNCHANGED_SOURCE
        path = self.root / "copy.json"
        path.write_text(json.dumps(COPY))
        commands.register(self.db, path)
        task = create_assistant(self.db, "Copy", BINARY, self.workspace, fixture=[old.first(COPY_RUN), old.finish()],
                                allow_commands=["copy"])
        source = self.db.execute("SELECT source FROM tasks WHERE id=?", (task,)).fetchone()[0]
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        stripped = re.sub(r'assistantConfig\[sha256 -> "[0-9a-f]{64}"\]\.', "", source)
        self.assertEqual(hashlib.sha256(stripped.encode()).hexdigest(), UNCHANGED_SOURCE)
        self.assertEqual(hashlib.sha256(commands.encode(config["tool_manifest"]).encode()).hexdigest(), UNCHANGED_MANIFEST)
        config.pop("commands")
        self.assertEqual(hashlib.sha256(commands.encode(config).encode()).hexdigest(), UNCHANGED_CONFIG)
        analysis_only = create_assistant(self.db, "Analyse", BINARY, self.workspace, fixture=[old.first(ANALYSE)],
                                         allow_commands=["run-analysis"])
        source = self.db.execute("SELECT source FROM tasks WHERE id=?", (analysis_only,)).fetchone()[0]
        self.assertNotIn("reportClear", source)
        prompt = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (analysis_only,)).fetchone()[0])["prompt"]
        self.assertNotIn("render-report", json.dumps(prompt))


if __name__ == "__main__":
    unittest.main()
