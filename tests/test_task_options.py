"""Task 5b: per-task variant restriction (R13), longer analysis tasks (R13), contract inputs (R17) and the
unread-input hint and blocker (R18)."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import commands, cooperation as cp, grounding
from framex_agents.assistant import create_assistant
from test_analysis import HOLDOUT, SANDBOXED, named
from test_commands_policy import BINARY, COPY, run_action

ANALYSIS = named("run-analysis", HOLDOUT)
NOTEBOOK = named("run-notebook", HOLDOUT)
BACKGROUND = dict(named("bg", HOLDOUT, script="cat \"$1\"; sleep 30"), background=True)
EXPLORE_ONLY = {"run-analysis": {"mode": ["explore"]}}
REFUSAL = "run-analysis mode=confirm is not allowed in this task; allowed: explore"


def start_action(command, **arguments):
    return {"kind": "start", "command": command, "arguments": json.dumps(arguments)}


class Base(unittest.TestCase):
    setUp_base = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def setUp(self):
        self.setUp_base()
        (self.workspace / "data" / "holdout").mkdir(parents=True)
        (self.workspace / "data" / "holdout" / "h.csv").write_text("SECRET-HOLDOUT\n")
        (self.workspace / "data" / "train.csv").write_text("train\n")

    def register(self, *descriptors):
        for value in descriptors:
            path = self.root / f"{value['name']}.json"
            path.write_text(json.dumps(value))
            commands.register(self.db, path)

    def replies(self, task, tool):
        return [json.loads(c["reply"]) for c in self.calls(task, tool)]

    def feedback(self, task):
        return [r["output"]["text"] for r in self.replies(task, "_praxis_feedback")]

    def plans(self, task):
        return [r["output"] for r in self.replies(task, "_praxis_plan") if r.get("ok")]

    def contexts(self, task):
        return [json.loads(r[0])["content"] for r in
                self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]

    def stored(self, task):
        source = self.db.execute("SELECT source FROM tasks WHERE id=?", (task,)).fetchone()[0]
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        return source, config


class VariantRestriction(Base):
    def task(self, fixture, allow_variants=EXPLORE_ONLY, allow_commands=("run-analysis",), **extra):
        return create_assistant(self.db, "Analyse", BINARY, self.workspace, fixture=fixture,
                                allow_commands=list(allow_commands), allow_variants=allow_variants, **extra)

    def test_invalid_option_refused_at_creation(self):
        self.register(ANALYSIS, COPY)
        cases = [({"run-notebook": {"mode": ["explore"]}}, "run-notebook is not selected for this task"),
                 ({"copy": {"mode": ["explore"]}}, "copy has no variants"),
                 ({"run-analysis": {"file": ["explore"]}}, "run-analysis has variants keyed by mode, not file"),
                 ({"run-analysis": {"mode": ["holdout"]}}, "run-analysis mode has no value holdout; values: explore, confirm"),
                 ({"run-analysis": {"mode": []}}, "allow at least one value"),
                 ({"run-analysis": {"mode": ["explore", "explore"]}}, "repeats"),
                 ({"run-analysis": {"mode": "explore"}}, "list"),
                 ({}, "names no command"),
                 ([], "allow_variants")]
        for option, message in cases:
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, message):
                self.task([old.first(old.finish())], allow_variants=option, allow_commands=("run-analysis", "copy"))
        with self.assertRaisesRegex(ValueError, "select the command"):
            create_assistant(self.db, "Analyse", BINARY, self.workspace, fixture=[old.first(old.finish())],
                             allow_variants=EXPLORE_ONLY)
        self.assertFalse(self.db.execute("SELECT 1 FROM assistant_tasks").fetchone())

    def test_explore_only_task_refuses_confirm_run(self):
        self.register(ANALYSIS)
        task = self.task([old.first(run_action("run-analysis", file="data/holdout/h.csv", mode="confirm")),
                          {"kind": "blocked", "text": "Refused."}])
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        self.assertFalse(self.calls(task, "_praxis_run"))
        self.assertEqual(self.feedback(task), [REFUSAL])
        first = self.plans(task)[0]
        self.assertEqual((first["variantCommand"], first["variantArgument"], first["variantValue"]),
                         ("run-analysis", "mode", "confirm"))

    def test_explore_only_task_refuses_confirm_start(self):
        self.register(dict(BACKGROUND, name="run-analysis"))
        task = self.task([old.first(start_action("run-analysis", file="data/holdout/h.csv", mode="confirm")),
                          {"kind": "blocked", "text": "Refused."}])
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        self.assertFalse(self.calls(task, "_praxis_start"))
        self.assertEqual(self.feedback(task), [REFUSAL])

    @SANDBOXED
    def test_allowed_value_runs(self):
        self.register(ANALYSIS)
        task = self.task([old.first(run_action("run-analysis", file="data/train.csv", mode="explore")), old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        [run] = self.replies(task, "_praxis_run")
        self.assertTrue(run["ok"], run)
        self.assertIn("train", run["output"]["stdout"])
        self.assertFalse(self.feedback(task))

    @SANDBOXED
    def test_unrestricted_command_in_the_same_task_runs(self):
        self.register(ANALYSIS, named("other"))
        task = self.task([old.first(run_action("other", file="data/train.csv", mode="confirm")), old.finish()],
                         allow_commands=("run-analysis", "other"))
        self.assertEqual(self.run_task(task)["status"], "completed")
        [run] = self.replies(task, "_praxis_run")
        self.assertIn("train", run["output"]["stdout"])
        self.assertFalse(self.plans(task)[0]["variantApplies"])

    def test_every_selected_command_with_variants_must_be_listed(self):
        """Ruling R20: run-notebook beside an explore-only run-analysis would reach the holdout with confirm."""
        self.register(ANALYSIS, NOTEBOOK)
        with self.assertRaisesRegex(ValueError, "allow_variants must list every selected command with variants; "
                                                "missing: run-notebook"):
            self.task([old.first(old.finish())], allow_commands=("run-analysis", "run-notebook"))
        both = {"run-analysis": {"mode": ["explore"]}, "run-notebook": {"mode": ["explore"]}}
        task = self.task([old.first(run_action("run-notebook", file="data/holdout/h.csv", mode="confirm")),
                          {"kind": "blocked", "text": "Refused."}], allow_variants=both,
                         allow_commands=("run-analysis", "run-notebook"))
        self.run_task(task)
        self.assertFalse(self.calls(task, "_praxis_run"))
        self.assertEqual(self.feedback(task), ["run-notebook mode=confirm is not allowed in this task; allowed: explore"])

    def test_invalid_enum_value_keeps_argument_reason(self):
        self.register(ANALYSIS)
        task = self.task([{"inputs": [], "outputs": []},
                          run_action("run-analysis", file="data/holdout/h.csv", mode="nope"),
                          {"kind": "respond", "blocker": "Stop"}], dialogue_version=cp.VERSION)
        self.run_task(task)
        # An invalid enum value is an argument error (one reason), not a variant refusal.
        [reason] = self.feedback(task)
        self.assertNotIn("not allowed in this task", reason)
        self.assertIn("mode", reason)

    @SANDBOXED
    def test_several_allowed_values_run(self):
        self.register(ANALYSIS)
        both = {"run-analysis": {"mode": ["confirm", "explore"]}}
        task = self.task([old.first(run_action("run-analysis", file="data/holdout/h.csv", mode="confirm")),
                          run_action("run-analysis", file="data/train.csv", mode="explore"), old.finish()],
                         allow_variants=both)
        self.assertEqual(self.run_task(task)["status"], "completed")
        _, config = self.stored(task)
        self.assertEqual(config["allow_variants"], {"run-analysis": {"mode": ["explore", "confirm"]}})
        confirm, explore = self.replies(task, "_praxis_run")
        self.assertIn("SECRET-HOLDOUT", confirm["output"]["stdout"])
        self.assertIn("train", explore["output"]["stdout"])
        self.assertFalse(self.feedback(task))

    def test_restriction_recorded_and_absent_option_unchanged(self):
        self.register(ANALYSIS)
        restricted = self.task([old.first(old.finish())])
        source, config = self.stored(restricted)
        self.assertEqual(config["allow_variants"], EXPLORE_ONLY)
        self.assertIn("variantClear -> true", source)
        self.assertIn('allows -> "explore"', source)
        plain = self.task([old.first(old.finish())], allow_variants=None)
        source, config = self.stored(plain)
        self.assertNotIn("allow_variants", config)
        self.assertNotIn("variant", source.replace("variants", ""))

    def test_copy_task_stays_byte_identical(self):
        from test_processes_policy import COPY_RUN, UNCHANGED_CONFIG, UNCHANGED_MANIFEST, UNCHANGED_SOURCE
        self.register(COPY)
        task = create_assistant(self.db, "Copy", BINARY, self.workspace, fixture=[old.first(COPY_RUN), old.finish()],
                                allow_commands=["copy"], allow_variants=None)
        source, config = self.stored(task)
        stripped = re.sub(r'assistantConfig\[sha256 -> "[0-9a-f]{64}"\]\.', "", source)
        self.assertEqual(hashlib.sha256(stripped.encode()).hexdigest(), UNCHANGED_SOURCE)
        self.assertEqual(hashlib.sha256(commands.encode(config["tool_manifest"]).encode()).hexdigest(), UNCHANGED_MANIFEST)
        config.pop("commands")
        self.assertEqual(hashlib.sha256(commands.encode(config).encode()).hexdigest(), UNCHANGED_CONFIG)

    def test_cli_option_grammar(self):
        parse = commands.parse_allow_variants
        self.assertIsNone(parse(None))
        self.assertIsNone(parse([]))
        self.assertEqual(parse(["run-analysis:mode=explore"]), EXPLORE_ONLY)
        self.assertEqual(parse(["run-analysis:mode=explore", "run-analysis:mode=confirm", "run-notebook:mode=explore"]),
                         {"run-analysis": {"mode": ["explore", "confirm"]}, "run-notebook": {"mode": ["explore"]}})
        for bad in ("run-analysis", "run-analysis:mode", "run-analysis=explore", ":mode=explore", "run-analysis:=explore",
                    "run-analysis:mode="):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "COMMAND:ARGUMENT=VALUE"):
                parse([bad])

    def cli(self, *args):
        import subprocess
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        return subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY), *args],
                              capture_output=True, text=True, env=env, cwd=ROOT / "src", timeout=300)

    def test_cli_records_restriction_in_show(self):
        self.register(ANALYSIS)
        self.db.close()
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps([old.first(run_action("run-analysis", file="data/holdout/h.csv", mode="confirm")),
                                       {"kind": "blocked", "text": "Refused."}]))
        done = self.cli("ask", "Analyse", "--workspace", str(self.workspace), "--fixture", str(fixture),
                        "--allow-command", "run-analysis", "--allow-variant", "run-analysis:mode=explore", "--steps", "40")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("blocked", done.stdout)
        task = done.stdout.split("Task: ", 1)[1].split()[0]
        shown = json.loads(self.cli("show", task).stdout)
        config = json.loads(shown["assistant"][0]["config"])
        self.assertEqual((config["allow_variants"], config["steps"]), (EXPLORE_ONLY, 40))
        self.assertIn(REFUSAL, json.dumps(shown["calls"]))
        bad = self.cli("ask", "Analyse", "--workspace", str(self.workspace), "--fixture", str(fixture),
                       "--allow-command", "run-analysis", "--allow-variant", "run-analysis:mode=holdout")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("run-analysis mode has no value holdout; values: explore, confirm", bad.stderr)
        malformed = self.cli("ask", "Analyse", "--workspace", str(self.workspace), "--fixture", str(fixture),
                             "--allow-command", "run-analysis", "--allow-variant", "run-analysis=explore")
        self.assertIn("COMMAND:ARGUMENT=VALUE", malformed.stderr)


class StepCap(Base):
    def make(self, steps, allow_commands=None):
        return create_assistant(self.db, "Analyse", BINARY, self.workspace, fixture=[old.first(old.finish())],
                                steps=steps, allow_commands=allow_commands)

    def test_cap(self):
        self.register(ANALYSIS, NOTEBOOK, COPY)
        for steps, selected in ((33, None), (33, ["copy"]), (97, ["run-analysis"]), (2, ["run-analysis"])):
            with self.subTest(steps=steps, selected=selected), self.assertRaisesRegex(ValueError, "steps must be"):
                self.make(steps, selected)
        with self.assertRaisesRegex(ValueError, r"3\.\.32 .*run-analysis or run-notebook"):
            self.make(33)
        self.make(32)
        self.make(96, ["run-analysis"])
        self.make(96, ["run-notebook", "copy"])

    def test_long_analysis_task_runs_past_step_32(self):
        self.register(ANALYSIS)
        reads = [{"kind": "list", "path": "."} for _ in range(35)]
        task = create_assistant(self.db, "Analyse", BINARY, self.workspace, steps=40, allow_commands=["run-analysis"],
                                fixture=[old.first(reads[0]), *reads[1:], old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 36)


class ContractInputs(Base):
    def grounded(self, fixture, version=cp.VERSION, **extra):
        return create_assistant(self.db, "Summarise the notes", BINARY, self.workspace, fixture=fixture,
                                dialogue_version=version, **extra)

    def test_glob_patterns_refused_by_normalize(self):
        message = "Name concrete files; patterns such as results/*.json are not allowed."
        for proposal in ({"inputs": ["results/*.json"], "outputs": []},
                         {"inputs": ["data/train?.csv"], "outputs": []},
                         {"inputs": [], "outputs": ["out[1].txt"]},
                         {"inputs": [], "outputs": ["results/]x.json"]}):
            with self.subTest(proposal=proposal):
                result = grounding.normalize(proposal, "contract", None, {})
                self.assertEqual(result, {"kind": "invalid", "text": message})

    def test_glob_in_inputs_and_outputs_refused_in_task(self):
        for contract in ({"inputs": ["results/*.json"], "outputs": []}, {"inputs": [], "outputs": ["figures/*.png"]}):
            with self.subTest(contract=contract):
                task = self.grounded([contract, {"inputs": [], "outputs": []}, {"kind": "respond", "answer": "Done."}])
                result = self.run_task(task)
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(self.feedback(task)[0],
                                 "Name concrete files; patterns such as results/*.json are not allowed.")

    def test_missing_input_refused_at_contract_time(self):
        task = self.grounded([{"inputs": ["data/missing.csv"], "outputs": ["out.txt"]},
                              {"inputs": ["notes.txt"], "outputs": ["out.txt"]},
                              {"kind": "read", "path": "notes.txt"},
                              {"kind": "write", "path": "out.txt", "text": "Summary"},
                              {"kind": "respond", "answer": "Saved out.txt."}], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.feedback(task), ["Input data/missing.csv does not exist; name existing files or none."])
        first = self.plans(task)[0]
        self.assertEqual(first["kind"], "invalid")
        self.assertNotIn("contractMode", first)
        self.assertFalse([row for row in first.get("rows", []) if "requiredInput" in row])

    def test_missing_input_names_files_with_that_name(self):
        """Live run of 9 October (Task 6): the model named churn.csv for data/churn.csv 35 times; the feedback now
        names existing files with that name, never one under a locked path."""
        (self.workspace / "data" / "churn.csv").write_text("customer,churn\n")
        (self.workspace / "data" / "holdout" / "churn.csv").write_text("SECRET-HOLDOUT\n")
        self.register(ANALYSIS)
        task = self.grounded([{"inputs": ["churn.csv"], "outputs": []}, {"inputs": [], "outputs": []},
                              {"kind": "respond", "answer": "Done."}], allow_commands=["run-analysis"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task)[0], "Input churn.csv does not exist; a file with that name exists at "
                                                 "data/churn.csv. Name existing files or none.")

    def test_same_name_files_cap_case_and_symlinks(self):
        """Task 6 review minor 3: at most three names, sorted; names compare case-folded; symlinks are not
        followed or named."""
        for folder in ("a", "b", "c", "d"):
            (self.workspace / folder).mkdir()
            (self.workspace / folder / ("CHURN.CSV" if folder == "b" else "churn.csv")).write_text("x\n")
        (self.workspace / "e").mkdir()
        (self.workspace / "e" / "churn.csv").symlink_to(self.workspace / "a" / "churn.csv")
        (self.workspace / "f").symlink_to(self.workspace / "a", target_is_directory=True)
        self.assertEqual(grounding.same_name_files(self.workspace, "churn.csv"),
                         ["a/churn.csv", "b/CHURN.CSV", "c/churn.csv"])
        self.assertEqual(grounding.same_name_files(self.workspace, "x/Churn.Csv", limit=10),
                         ["a/churn.csv", "b/CHURN.CSV", "c/churn.csv", "d/churn.csv"])

    def test_same_name_walk_counts_directories(self):
        """Final review finding 9: folders count toward the walk bound, not only files."""
        for index in range(30):
            (self.workspace / "empty" / f"f{index:02d}").mkdir(parents=True)
        (self.workspace / "zz").mkdir()
        (self.workspace / "zz" / "churn.csv").write_text("x\n")
        self.assertEqual(grounding.same_name_files(self.workspace, "churn.csv"), ["zz/churn.csv"])
        with mock.patch.object(grounding, "SAME_NAME_LIMIT", 20):
            self.assertEqual(grounding.same_name_files(self.workspace, "churn.csv"), [])

    def test_unreadable_inputs_refused_at_contract_time(self):
        (self.workspace / "big.txt").write_bytes(b"x" * (256 * 1024 + 1))
        (self.workspace / "image.bin").write_bytes(b"\xff\xfe\x00\x80")
        self.register(ANALYSIS)
        cases = [("data", "Input data is not a regular file; name files or none."),
                 ("big.txt", "Input big.txt exceeds 256 KiB, so read cannot open it; name smaller files or none."),
                 ("image.bin", "Input image.bin is not UTF-8 text, so read cannot open it; name text files or none."),
                 ("data/holdout/h.csv", "Input data/holdout/h.csv is locked for this task, so read cannot open it; "
                                        "name readable files or none.")]
        for path, message in cases:
            with self.subTest(path=path):
                task = self.grounded([{"inputs": [path], "outputs": []}, {"inputs": [], "outputs": []},
                                      {"kind": "respond", "answer": "Done."}], allow_commands=["run-analysis"])
                self.assertEqual(self.run_task(task)["status"], "completed")
                self.assertEqual(self.feedback(task)[0], message)

    def test_output_need_not_exist(self):
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": ["new/out.txt"]}, {"kind": "respond", "blocker": "x"},
                              {"kind": "respond", "blocker": "x"}], allow_write=True)
        self.run_task(task)
        self.assertEqual(self.plans(task)[0]["kind"], "contract")


class UnreadInputs(Base):
    HINT = "write and edit become available after reading: notes.txt"

    def grounded(self, fixture, version=cp.VERSION, **extra):
        return create_assistant(self.db, "Summarise the notes", BINARY, self.workspace, fixture=fixture,
                                dialogue_version=version, **extra)

    def hints(self, task):
        return [context.get("policy", {}).get("work_state", {}).get("write_after_reading") for context in self.contexts(task)]

    def test_hint_while_inputs_unread(self):
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": ["out.txt"]}, {"kind": "read", "path": "notes.txt"},
                              {"kind": "write", "path": "out.txt", "text": "Summary"},
                              {"kind": "respond", "answer": "Saved out.txt."}], allow_write=True, allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.hints(task), [None, self.HINT, None, None])
        only_write = self.grounded([{"inputs": ["notes.txt"], "outputs": []}, {"kind": "read", "path": "notes.txt"},
                                    {"kind": "respond", "answer": "Read."}], allow_write=True)
        self.run_task(only_write)
        self.assertEqual(self.hints(only_write)[1], "write becomes available after reading: notes.txt")

    def test_no_hint_without_write_or_inputs(self):
        for grants, contract in (({}, {"inputs": ["notes.txt"], "outputs": []}),
                                 ({"allow_write": True}, {"inputs": [], "outputs": ["out.txt"]})):
            with self.subTest(grants=grants):
                task = self.grounded([contract, {"kind": "respond", "question": "Which?"}], **grants)
                self.run_task(task)
                self.assertTrue(self.contexts(task))
                self.assertNotIn("write_after_reading", json.dumps(self.contexts(task)))

    def test_first_blocker_with_unread_input_rejected_once(self):
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": ["out.txt"]},
                              {"kind": "respond", "blocker": "I have no tool to write files."},
                              {"kind": "respond", "blocker": "I still cannot proceed."}], allow_write=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["answer"], "I still cannot proceed.")
        self.assertEqual(self.feedback(task), [
            "Read the declared inputs before reporting a blocker: notes.txt. "
            "Write becomes available after reading them; if the blocker remains, report it again."])

    def test_blocker_accepted_when_inputs_read_or_absent(self):
        cases = [[{"inputs": ["notes.txt"], "outputs": ["out.txt"]}, {"kind": "read", "path": "notes.txt"},
                  {"kind": "respond", "blocker": "Cannot."}],
                 [{"inputs": [], "outputs": ["out.txt"]}, {"kind": "respond", "blocker": "Cannot."}]]
        for fixture in cases:
            with self.subTest(fixture=fixture[0]):
                task = self.grounded(fixture, allow_write=True)
                result = self.run_task(task)
                self.assertEqual((result["status"], result["answer"]), ("blocked", "Cannot."))
                self.assertFalse(self.feedback(task))
                blocker = self.plans(task)[-1]
                self.assertEqual((blocker["unreadInputCount"], blocker["holdShown"]), (0, False))
                self.assertNotIn("unreadFeedback", blocker)

    def test_blocker_accepted_after_failed_read(self):
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": ["out.txt"]}, {"kind": "read", "path": "notes.txt"},
                              {"kind": "respond", "blocker": "The notes vanished."}], allow_write=True)
        # The input existed at contract time and disappears before its read: it is no longer readable.
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(old.vanish_hook(self.root, self.workspace, "notes.txt")) + os.pathsep + os.environ["PYTHONPATH"]}):
            result = self.run_task(task)
        self.assertFalse(self.replies(task, "_praxis_read")[0]["ok"])
        self.assertEqual((result["status"], result["answer"]), ("blocked", "The notes vanished."))
        self.assertFalse(self.feedback(task))

    def test_blocker_in_completion_reserve_accepted(self):
        # steps=3: step 1 proposes the contract, steps 2 and 3 are the completion reserve (work_steps = 1).
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": ["out.txt"]},
                              {"kind": "respond", "blocker": "Out of steps."}], allow_write=True, steps=3)
        result = self.run_task(task)
        self.assertEqual((result["status"], result["answer"]), ("blocked", "Out of steps."))
        self.assertFalse(self.feedback(task))

    def test_legacy_dialogue_unchanged(self):
        task = create_assistant(self.db, "Read", BINARY, self.workspace, allow_write=True,
                                fixture=[old.first({"kind": "blocked", "text": "Cannot."})])
        source, _ = self.stored(task)
        self.assertNotIn("blockerClear", source)
        self.assertEqual(self.run_task(task)["status"], "blocked")

    def test_grounded_answer_only_task_keeps_pre_5b_policy(self):
        """Ruling R19: without write, edit or a command the fragment, gate and config key are absent."""
        for version, pinned in GROUNDED_ANSWER_ONLY.items():
            with self.subTest(version=version):
                task = self.grounded([{"inputs": [], "outputs": []}, {"kind": "respond", "answer": "Done."}], version=version)
                source, config = self.stored(task)
                stripped = re.sub(r'assistantConfig\[sha256 -> "[0-9a-f]{64}"\]\.', "", source)
                self.assertEqual((hashlib.sha256(stripped.encode()).hexdigest(),
                                  hashlib.sha256(commands.encode(config).encode()).hexdigest()), pinned)
                self.assertNotIn("blockerClear", source)
                self.assertNotIn("unread_inputs", config)
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": []},
                              {"kind": "respond", "blocker": "No tools."}])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.feedback(task))

    def test_run_only_task_gets_feature_and_hint_names_run(self):
        self.register(ANALYSIS)
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": []},
                              {"kind": "respond", "blocker": "No tools."}, {"kind": "respond", "blocker": "No tools."}],
                             allow_commands=["run-analysis"])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        source, config = self.stored(task)
        self.assertEqual(config["unread_inputs"], grounding.UNREAD_VERSION)
        self.assertIn("blockerClear", source)
        self.assertEqual(self.hints(task)[1], "run becomes available after reading: notes.txt")
        self.assertIn("Run becomes available after reading them", self.feedback(task)[0])
        self.assertEqual(grounding.unlocked_after_reading(["workspace.create", "workspace.edit", "workspace.run"]),
                         "write, edit and run")

    def test_hint_only_for_tasks_recording_the_feature(self):
        """A task created before the feature (no unread_inputs in its configuration) gets no hint on resume."""
        task = self.grounded([{"inputs": ["notes.txt"], "outputs": ["out.txt"]}, {"kind": "respond", "question": "Which?"}],
                             allow_write=True)
        self.run_task(task)
        context = self.contexts(task)[1]
        self.assertIn("write_after_reading", context["policy"]["work_state"])
        _, config = self.stored(task)
        config.pop("unread_inputs")
        state = {"policy": {"work_state": {"files_to_read": ["notes.txt"]}}, "tools": {}, "contract": None,
                 "context_scope": ""}
        with mock.patch.object(grounding.dialogue, "project", lambda context, config: dict(context, phase="action")):
            shown = grounding.project(json.loads(json.dumps(state)), dict(config, unread_inputs=grounding.UNREAD_VERSION), [])
            hidden = grounding.project(json.loads(json.dumps(state)), config, [])
        self.assertIn("write_after_reading", shown["policy"]["work_state"])
        self.assertNotIn("write_after_reading", hidden["policy"]["work_state"])


class ContractStall(Base):
    """Final review finding 2, ruling R22: two consecutive invalid contract proposals with the same feedback and the
    same raw proposal end the task as repair_stalled (policies/contract-stall.fx decides on host fingerprints)."""
    BAD = {"inputs": ["churn.csv"], "outputs": ["out.txt"]}

    def grounded(self, fixture, version=cp.VERSION, **extra):
        return create_assistant(self.db, "Summarise churn.csv", BINARY, self.workspace, fixture=fixture,
                                dialogue_version=version, **extra)

    def test_identical_refused_contract_stalls(self):
        for version in (cp.VERSION, grounding.VERSION):
            with self.subTest(version=version):
                task = self.grounded([self.BAD] * 12, version=version, allow_write=True, steps=12)
                self.assertEqual(self.run_task(task)["status"], "repair_stalled")
                plans = self.plans(task)
                self.assertEqual(len(plans), 2)
                self.assertEqual({plan["kind"] for plan in plans}, {"invalid"})
                self.assertEqual(plans[0]["contractFingerprint"], plans[1]["contractFingerprint"])
                source, config = self.stored(task)
                self.assertEqual(config["contract_stall"], grounding.CONTRACT_STALL_VERSION)
                self.assertIn("contractFingerprint", source)

    def test_variant_task_stalls(self):
        self.register(ANALYSIS)
        task = self.grounded([{"inputs": ["data/holdout/h.csv"], "outputs": []}] * 6, allow_commands=["run-analysis"],
                             allow_variants=EXPLORE_ONLY, steps=6)
        self.assertEqual(self.run_task(task)["status"], "repair_stalled")
        self.assertEqual(len(self.plans(task)), 2)

    def test_separated_dialogue_task_stalls(self):
        """R22 names no dialogue: the separated non-grounded dialogue (praxis-dialogue-2) has a contract phase too."""
        from framex_agents import dialogue
        self.register(ANALYSIS)
        task = self.grounded([{"kind": "nonsense"}] * 6, version=dialogue.VERSION, allow_commands=["run-analysis"],
                             allow_variants=EXPLORE_ONLY, steps=6)
        self.assertEqual(self.run_task(task)["status"], "repair_stalled")
        self.assertEqual(len(self.plans(task)), 2)

    def test_differing_proposals_continue(self):
        """A changed proposal (same feedback, other raw proposal) or a non-consecutive repeat keeps repairing."""
        other = {"inputs": ["churn.csv"], "outputs": ["summary.txt"]}
        task = self.grounded([self.BAD, other, self.BAD, {"inputs": ["notes.txt"], "outputs": ["out.txt"]},
                              {"kind": "read", "path": "notes.txt"}, {"kind": "write", "path": "out.txt", "text": "Summary"},
                              {"kind": "respond", "answer": "Saved out.txt."}], allow_write=True, steps=10)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(set(self.feedback(task)[:3])), 1)

    def test_tasks_without_the_features_unchanged(self):
        """A grounded answer-only task gets no fingerprint, config key or fragment (its pinned policy hash is
        checked in UnreadInputs); it keeps the step bound."""
        task = self.grounded([self.BAD] * 4, steps=4)
        self.assertNotEqual(self.run_task(task)["status"], "repair_stalled")
        source, config = self.stored(task)
        self.assertNotIn("contract_stall", config)
        self.assertNotIn("contractFingerprint", source)
        self.assertFalse([plan for plan in self.plans(task) if "contractFingerprint" in plan])


# Hashes of grounded answer-only tasks (no write, edit or command), recorded at 7e27b2e before Task 5b.
GROUNDED_ANSWER_ONLY = {
    cp.VERSION: ("73aaf1c35db73aa19ceccce3a88d3e309b76caef3c70384d10e96c79679311f1",
                 "e48365fec2fb71b148077a9fd9b8ceb4fca5ccbabaf0936976193173177e4a88"),
    grounding.VERSION: ("d8b5b18e845343eb9bfb93012aa0da85d91ecb7f3e58c3f2caecf1a6f04f4564",
                        "cd2950306b9e3a80e2f83f4cc8477d44492693b41996e3467ec53009a58daae0")}


if __name__ == "__main__":
    unittest.main()
