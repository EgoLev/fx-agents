"""Independent critic (building block 3): Task 1, report tasks with --review-required end awaiting review; Task 2,
critic tasks (--review TASK); Task 3, the verdict, the report's review status and staleness; Task 4, revision rounds and recovery."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_analysis as ta  # noqa: E402  (module import: unittest must not rediscover BackedReports here)
import test_assistant as old  # noqa: E402
from framex_agents import commands, cooperation, review  # noqa: E402
from framex_agents.assistant import create_assistant  # noqa: E402
from test_commands_policy import BINARY, run_action  # noqa: E402

REPORT = ta.REPORT
COMPLETED = 'outcome[verdict -> "completed"; answer -> ?Text] <- ?S[kind -> "finish"; message -> ?Text; auditPassed -> true]'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@ta.SANDBOXED
class ReviewRequired(unittest.TestCase):
    setUp = ta.BackedReports.setUp
    setUp_base = ta.BackedReports.setUp_base
    task = ta.BackedReports.task
    calls = ta.BackedReports.calls
    run_task = ta.BackedReports.run_task
    replies = ta.BackedReports.replies
    feedback = ta.BackedReports.feedback

    def stored(self, task):
        source = self.db.execute("SELECT source FROM tasks WHERE id=?", (task,)).fetchone()[0]
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        return source, config

    def report_task(self, **extra):
        """A cooperation-dialogue report task with a contract input it reads before the analysis."""
        return create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                fixture=[{"inputs": ["data/churn.csv"], "outputs": [REPORT]},
                                         {"kind": "read", "path": "data/churn.csv"}, ta.ANALYSE, ta.WRITE_SOURCE,
                                         ta.RENDER_RUN, {"kind": "respond", "answer": "Done"}], **extra)

    def events(self, task, kind):
        return [json.loads(r[0]) for r in
                self.db.execute("SELECT payload FROM events WHERE task=? AND kind=? ORDER BY seq", (task, kind))]

    def test_review_required_needs_render_report(self):
        with self.assertRaisesRegex(ValueError, "--review-required needs render-report"):
            create_assistant(self.db, "Analyse", BINARY, self.workspace, allow_write=True,
                             allow_commands=["run-analysis"], review_required=True,
                             fixture=[old.first(old.finish())])
        with self.assertRaisesRegex(ValueError, "--review-required needs render-report"):
            create_assistant(self.db, "Answer", BINARY, self.workspace, review_required=True,
                             fixture=[old.first(old.finish())])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, "explicit boolean"):
            self.task([ta.ANALYSE, old.finish()], review_required="yes")

    def test_report_ends_awaiting_review(self):
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True)
        source, config = self.stored(task)
        self.assertEqual(config["review"], {"required": True})
        self.assertIn("reviewMode[reviewRequired -> true].", source)
        # The base completed outcome is gated (the fragment's verdict outcome belongs to critic tasks).
        self.assertNotIn(COMPLETED + ".", source)
        self.assertEqual(source.count(COMPLETED + " AND NOT reviewMode[reviewRequired -> true]."), 1)
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_review", (result, self.feedback(task)))
        self.assertEqual(result["answer"], "Done")
        self.assertNotIn("reviewRequired", result["stderr"])  # closed slot: no scope warning on the gated rule
        self.assertEqual(len(self.events(task, "review_set")), 1)
        self.assertEqual(self.events(task, "assistant_result")[-1]["status"], "awaiting_review")

    def test_cooperation_report_ends_awaiting_review(self):
        task = self.report_task(review_required=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_review", (result, self.feedback(task)))

    def test_cli_exit_and_state_line(self):
        script = self.root / "actions.json"
        script.write_text(json.dumps([old.first(ta.ANALYSE, [REPORT]), ta.WRITE_SOURCE, ta.RENDER_RUN,
                                      old.finish("Report ready")]))
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY)]
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        ask = base + ["ask", "Write the churn report", "--workspace", str(self.workspace), "--allow-write",
                      "--fixture", str(script), "--allow-command", "run-analysis"]
        refused = subprocess.run(ask + ["--review-required"], capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--review-required needs render-report", refused.stderr)
        result = subprocess.run(ask + ["--allow-command", "render-report", "--review-required"], capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        lines = result.stdout.splitlines()
        self.assertTrue(lines[0].startswith("Task: "), lines)
        self.assertEqual(lines[1:3], ["awaiting_review", "Report ready"])

    def test_reviewed_set_contents(self):
        task = self.report_task(review_required=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_review", self.feedback(task))
        [recorded] = self.events(task, "review_set")
        w = self.workspace
        provenance = json.loads((w / (REPORT + ".provenance.json")).read_text())
        expected = {
            "report": {"path": REPORT, "sha256": sha(w / REPORT)},
            "provenance": {"path": REPORT + ".provenance.json", "sha256": sha(w / (REPORT + ".provenance.json"))},
            "source": {"path": "analysis.src.md", "sha256": sha(w / "analysis.src.md")},
            "results": [{"path": "results/eda.json", "sha256": sha(w / "results" / "eda.json")}],
            "figures": [{"path": "figures/churn_split.png", "sha256": sha(w / "figures" / "churn_split.png")},
                        {"path": "figures/churn_split.txt", "sha256": sha(w / "figures" / "churn_split.txt")}],
            "scripts": [{"path": "scripts/eda.py", "sha256": sha(w / "scripts" / "eda.py")}],
            "inputs": [{"path": "data/churn.csv", "sha256": sha(w / "data" / "churn.csv")}]}
        self.assertEqual(recorded, expected)
        self.assertEqual(provenance["source"]["sha256"], expected["source"]["sha256"])
        contract = review.task_contract(self.db, task)
        self.assertEqual(review.reviewed_set(self.db, task, w, contract), expected)
        # A vanished file stays in the set without a hash.
        (w / "data" / "churn.csv").unlink()
        self.assertEqual(review.reviewed_set(self.db, task, w, contract)["inputs"],
                         [{"path": "data/churn.csv", "sha256": None}])

    def test_show_has_review_block(self):
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True)
        self.assertEqual(review.status(self.db, task, self.workspace),
                         {"status": None, "round": 1, "reviewed_set": None, "verdicts": []})
        self.run_task(task)
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY)]
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        shown = subprocess.run(base + ["show", task], capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        block = json.loads(shown.stdout)["review"]
        self.assertEqual((block["status"], block["round"], block["verdicts"]), ("awaiting_review", 1, []))
        self.assertEqual(block["reviewed_set"]["report"]["path"], REPORT)
        # A plain task's show output has no review block.
        plain = create_assistant(self.db, "Answer", BINARY, self.workspace, fixture=[old.first(old.finish())])
        shown = subprocess.run(base + ["show", plain], capture_output=True, text=True, timeout=60, env=env)
        self.assertNotIn("review", json.loads(shown.stdout))

    def test_round_counts_review_required_parents(self):
        first = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True)
        self.run_task(first)
        second = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True,
                           parent=first)
        self.assertEqual(review.status(self.db, second, self.workspace)["round"], 2)

    def contract_task(self, outputs):
        return create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                review_required=True,
                                fixture=[{"inputs": [], "outputs": outputs}, {"inputs": [], "outputs": [REPORT]},
                                         ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, {"kind": "respond", "answer": "Done"}])

    def test_contract_needs_exactly_one_report(self):
        """Ruling C2: zero or several reports refuse the contract proposal natively; no contract is frozen from it."""
        for outputs in (["README.md"], [REPORT, "second.report.md"]):
            with self.subTest(outputs=outputs):
                task = self.contract_task(outputs)
                result = self.run_task(task)
                self.assertIn(review.CONTRACT_REASON, self.feedback(task))
                self.assertEqual(result["status"], "awaiting_review", (result, self.feedback(task)))
                self.assertEqual(review.task_contract(self.db, task)["paths"], [REPORT])
                self.assertIsNone(review.contract_refusal({"contractMode": "files", "contractPaths": json.dumps([REPORT])}))
                for name in (REPORT, REPORT + ".provenance.json"):
                    (self.workspace / name).unlink()
        # Legacy form: the contract travels with the first action.
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()],
                         paths=(REPORT, "second.report.md"), review_required=True)
        result = self.run_task(task)
        self.assertNotEqual(result["status"], "awaiting_review")
        self.assertIn(review.CONTRACT_REASON, self.feedback(task))
        self.assertIsNone(review.task_contract(self.db, task))
        self.assertFalse(self.events(task, "review_set"))
        self.assertEqual(review.reviewed_set(self.db, task, self.workspace,
                                             {"mode": "files", "paths": [REPORT, "second.report.md"]}), None)
        self.assertEqual(review.check(self.db, task, self.workspace, None), (None, review.CONTRACT_REASON))

    def test_unrecordable_set_ends_blocked(self):
        """Ruling C3: when the reviewed set cannot be recorded, the native outcome is blocked with the reason."""
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import framex_agents.review as r\n"
            "r.check = lambda *a, **k: (None, 'the reviewed set was not recorded: forced')\n")
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True)
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"]}):
            result = self.run_task(task)
        self.assertEqual((result["status"], result["answer"]),
                         ("blocked", "the reviewed set was not recorded: forced"))
        self.assertFalse(self.events(task, "review_set"))
        self.assertIsNone(review.status(self.db, task, self.workspace)["status"])

    def test_changed_file_is_not_enrolled(self):
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_review")
        contract = review.task_contract(self.db, task)
        (self.workspace / "figures" / "churn_split.txt").write_text("changed")
        found, reason = review.check(self.db, task, self.workspace, contract)
        self.assertIsNone(found)
        self.assertIn("figures/churn_split.txt", reason)

    def test_record_failure_is_atomic(self):
        """A failure while recording the set rolls back the terminal proof with it: report_failed, nothing recorded."""
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True)
        with mock.patch("framex_agents.review.record", side_effect=RuntimeError("injected")):
            result = self.run_task(task)
        self.assertEqual(result["status"], "report_failed")
        self.assertFalse(self.events(task, "terminal_proof"))
        self.assertFalse(self.events(task, "review_set"))

    def test_diagnostics_finished_at_awaiting_review(self):
        from framex import Client
        from framex.tools import decode
        from framex_agents import diagnostics
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()], review_required=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_review")
        source = self.db.execute("SELECT source FROM tasks WHERE id=?", (task,)).fetchone()[0]
        [receipts] = self.events(task, "native_receipts")
        fragment = diagnostics.fragment(diagnostics.binding(), 4)
        rule = 'diagnostics#current[diagnostics#finished -> true] <- workflow[status -> "awaiting_review"].'
        self.assertEqual(source.count(rule), 1)
        for program, expected in ((source, "true"), (source.replace(rule, ""), "false")):
            with Client(BINARY) as client:
                client.load(program + "\n" + receipts["source"] + "\n" + fragment)
                self.assertEqual([decode(b["S"]) for b in client.query("workflow[status -> ?S]")["bindings"]],
                                 ["awaiting_review"])
                self.assertEqual(client.query("diagnostics#current[diagnostics#finished -> true]")["status"], expected)

    def test_tasks_without_review_unchanged(self):
        from test_processes_policy import COPY_RUN, UNCHANGED_CONFIG, UNCHANGED_MANIFEST, UNCHANGED_SOURCE
        from test_commands_policy import COPY
        path = self.root / "copy.json"
        path.write_text(json.dumps(COPY))
        commands.register(self.db, path)
        plain = create_assistant(self.db, "Copy", BINARY, self.workspace, fixture=[old.first(COPY_RUN), old.finish()],
                                 allow_commands=["copy"])
        source, config = self.stored(plain)
        stripped = re.sub(r'assistantConfig\[sha256 -> "[0-9a-f]{64}"\]\.', "", source)
        self.assertEqual(hashlib.sha256(stripped.encode()).hexdigest(), UNCHANGED_SOURCE)
        self.assertEqual(hashlib.sha256(commands.encode(config["tool_manifest"]).encode()).hexdigest(),
                         UNCHANGED_MANIFEST)
        config.pop("commands")
        self.assertEqual(hashlib.sha256(commands.encode(config).encode()).hexdigest(), UNCHANGED_CONFIG)
        # A report task without the option keeps its policy, config and completed outcome.
        task = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()])
        source, config = self.stored(task)
        self.assertNotIn("review", config)
        self.assertNotIn("awaiting_review", source)
        self.assertNotIn("reviewMode", source)
        self.assertIn(COMPLETED + ".", source)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertFalse(self.events(task, "review_set"))
        self.assertEqual(review.status(self.db, task, self.workspace)["status"], None)


CRITIC_ID = "c" * 32
FOLDER = f"review/{CRITIC_ID}/"
PROVENANCE = REPORT + ".provenance.json"
READS = [{"kind": "read", "path": path} for path in (REPORT, PROVENANCE, "scripts/eda.py", "data/churn.csv")]
CHECK = """import sys
sys.path.insert(0, {tool!r})
import framex_results as fr
rows = open("data/churn.csv").read().splitlines()[1:]
fr.inputs("data/churn.csv")
fr.record("check_rate", sum(1 for r in rows if r.endswith(",1")) / len(rows), unit="proportion", n=len(rows))
fr.write("results/check.json")
"""
ANSWER = {"kind": "respond", "answer": "Reviewed"}
APPROVE = {"kind": "verdict", "decision": "approve", "findings": []}


def hosted(model):
    return {"provider": "openai", "model": model, "endpoint": "https://openrouter.ai/api/v1/chat/completions",
            "key_env": "OPENROUTER_API_KEY", "effort": "", "adapter_version": "praxis-openrouter-tools-1",
            "timeout_seconds": 120, "max_output_tokens": 4096, "thinking": None, "temperature": None}


@ta.SANDBOXED
class Critic(unittest.TestCase):
    """Task 2: a critic task (--review TASK) on an independent model, read-only except its own folder."""
    setUp_base = ta.BackedReports.setUp_base
    backed_setUp = ta.BackedReports.setUp
    calls = ta.BackedReports.calls
    run_task = ta.BackedReports.run_task
    replies = ta.BackedReports.replies
    feedback = ta.BackedReports.feedback
    task = ta.BackedReports.task
    refused = ta.BackedReports.refused
    report_task = ReviewRequired.report_task
    events = ReviewRequired.events
    stored = ReviewRequired.stored

    def setUp(self):
        self.backed_setUp()
        # The real run-analysis has explore/confirm variants; the critic is restricted to explore.
        value = dict(ta.analysis_descriptor(self.tool), variants=ta.HOLDOUT)
        path = self.root / "run-analysis-variants.json"
        path.write_text(json.dumps(value))
        commands.register(self.db, path)

    def author(self):
        task = self.report_task(review_required=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_review", (result, self.feedback(task)))
        return task

    def critic(self, author, actions, goal="", **extra):
        with mock.patch("framex_agents.review.new_task_id", return_value=CRITIC_ID):
            return create_assistant(self.db, goal, BINARY, extra.pop("workspace", self.workspace),
                                    review_of=author, fixture=actions, **extra)

    def test_independent(self):
        fixture_a = {"provider": "fixture", "model": "authored", "fixture_sha256": "a" * 64}
        fixture_b = dict(fixture_a, fixture_sha256="b" * 64)
        gpt = {"provider": "openai", "model": "gpt-5"}
        self.assertIn("same model", review.independent(gpt, dict(gpt)))
        self.assertIn("same model", review.independent(gpt, {"provider": "openai", "model": "openai/GPT-5"}))
        self.assertIsNone(review.independent(gpt, {"provider": "openai", "model": "anthropic/claude-sonnet-4.5"}))
        self.assertIn("different model", review.independent(gpt, {"provider": "ollama", "model": "gpt-5"}))
        self.assertIn("different model", review.independent(gpt, {"provider": "openrouter", "model": "openai/GPT-5"}))
        self.assertIsNone(review.independent(gpt, {"provider": "openai", "model": "gpt-5-mini"}))
        self.assertIn("same fixture", review.independent(fixture_a, dict(fixture_a)))
        self.assertIsNone(review.independent(fixture_a, fixture_b))
        self.assertIsNone(review.independent(fixture_a, gpt))
        self.assertIsNone(review.independent(gpt, fixture_a))

    def test_critic_refused_same_model(self):
        author = self.author()
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (author,)).fetchone()[0])
        # Only the author's model identity matters here; its pinned fingerprint breaks, but it never runs again.
        config.update(provider=hosted("openai/gpt-5"), fixture=None)
        self.db.execute("UPDATE assistant_tasks SET config=? WHERE task=?", (json.dumps(config), author))
        self.db.commit()
        before = self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "same model"):
            create_assistant(self.db, "", BINARY, self.workspace, review_of=author, provider_config=hosted("openai/gpt-5"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], before)
        self.assertFalse((self.workspace / "review").exists())
        critic = create_assistant(self.db, "", BINARY, self.workspace, review_of=author,
                                  provider_config=hosted("anthropic/claude-sonnet-4.5"))
        _, stored = self.stored(critic)
        self.assertEqual(stored["review"]["author"], {"provider": "openai", "model": "openai/gpt-5"})
        self.assertEqual(stored["review"]["critic"], {"provider": "openai", "model": "anthropic/claude-sonnet-4.5"})

    def test_critic_refused_same_fixture(self):
        author = self.author()
        fixture = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (author,)).fetchone()[0])["fixture"]
        with self.assertRaisesRegex(ValueError, "same fixture"):
            self.critic(author, fixture)

    def test_critic_allowed_different_fixture(self):
        author = self.author()
        critic = self.critic(author, READS + [APPROVE])
        _, config = self.stored(critic)
        identity = config["review"]["critic"]
        self.assertEqual((identity["provider"], identity["model"]), ("fixture", "authored"))
        self.assertNotEqual(identity["fixture_sha256"], config["review"]["author"]["fixture_sha256"])

    def test_critic_refused_not_awaiting(self):
        plain = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()])
        self.assertEqual(self.run_task(plain)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "is not awaiting_review"):
            self.critic(plain, READS + [APPROVE])
        with self.assertRaisesRegex(ValueError, "unknown task"):
            self.critic("0" * 32, READS + [APPROVE])

    def test_critic_refused_changed_report(self):
        author = self.author()
        with open(self.workspace / REPORT, "a") as handle:
            handle.write("\nAn added sentence.\n")
        with self.assertRaisesRegex(ValueError, f"{REPORT} changed since"):
            self.critic(author, READS + [APPROVE])
        self.assertFalse((self.workspace / "review").exists())

    def test_critic_refused_changed_script(self):
        author = self.author()
        with open(self.workspace / "scripts" / "eda.py", "a") as handle:
            handle.write("\n# edited\n")
        with self.assertRaisesRegex(ValueError, "scripts/eda.py changed since"):
            self.critic(author, READS + [APPROVE])
        self.assertFalse((self.workspace / "review").exists())

    def test_critic_refused_changed_contract_input(self):
        author = self.author()
        with open(self.workspace / "data" / "churn.csv", "a") as handle:
            handle.write("9,9,9\n")
        with self.assertRaisesRegex(ValueError, "data/churn.csv changed since"):
            self.critic(author, READS + [APPROVE])
        self.assertFalse((self.workspace / "review").exists())

    def test_critic_refused_other_workspace(self):
        author = self.author()
        other = self.root / "other"
        other.mkdir()
        with self.assertRaisesRegex(ValueError, "same workspace"):
            self.critic(author, READS + [APPROVE], workspace=other)

    def test_critic_refused_with_other_grants(self):
        author = self.author()
        for option in ({"allow_write": True}, {"allow_commands": ["render-report"]}, {"review_required": True},
                       {"allow_delegation": True}, {"parent": author}):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, "fixed by FrameX"):
                self.critic(author, READS + [APPROVE], **option)

    def test_critic_folder_created(self):
        author = self.author()
        critic = self.critic(author, READS + [APPROVE], goal="Check the churn rate's denominator.")
        self.assertEqual(critic, CRITIC_ID)
        folder = self.workspace / "review" / CRITIC_ID
        self.assertTrue(folder.is_dir() and not folder.is_symlink())
        self.assertEqual(list(folder.iterdir()), [])
        source, config = self.stored(critic)
        [recorded] = self.events(author, "review_set")
        self.assertEqual(config["review"]["of"], author)
        self.assertEqual(config["review"]["folder"], FOLDER)
        self.assertEqual(config["review"]["set_sha256"],
                         hashlib.sha256(commands.encode(recorded).encode()).hexdigest())
        self.assertEqual(sorted(config["capability_grants"]),
                         ["conversation.respond", "workspace.create", "workspace.edit", "workspace.read", "workspace.run"])
        self.assertEqual(sorted(config["commands"]["commands"]), ["run-analysis"])
        self.assertEqual(config["allow_variants"], {"run-analysis": {"mode": ["explore"]}})
        self.assertEqual(config["conversation"], [])
        self.assertNotIn("required", config["review"])
        self.assertIn("reviewMode[critic -> true].", source)
        self.assertNotIn("reviewMode[reviewRequired -> true].", source)
        self.assertIn("criticClear -> true]", source)
        goal = self.db.execute("SELECT goal FROM tasks WHERE id=?", (critic,)).fetchone()[0]
        self.assertTrue(goal.startswith(f"Review the report of task {author}."), goal)
        self.assertTrue(goal.endswith("Check the churn rate's denominator."), goal)
        self.assertIn(FOLDER, goal)
        # Ruling C15: the reviewed set's paths are context data, pinned in the config, never goal text.
        self.assertEqual([entry["path"] for entry in config["review"]["reviewed_set"]],
                         [entry["path"] for _, entry in review._entries(recorded)])
        # A review folder that is a link out of the workspace refuses the next critic.
        shutil.rmtree(self.workspace / "review")
        (self.root / "outside").mkdir()
        (self.workspace / "review").symlink_to(self.root / "outside")
        with mock.patch("framex_agents.review.new_task_id", return_value="d" * 32):
            with self.assertRaisesRegex(ValueError, "review folder"):
                create_assistant(self.db, "", BINARY, self.workspace, review_of=author, fixture=READS + [APPROVE])
        self.assertEqual(list((self.root / "outside").iterdir()), [])

    def test_critic_write_only_in_folder(self):
        author = self.author()
        other = "review/" + "e" * 32
        (self.workspace / other).mkdir(parents=True)
        eda = sha(self.workspace / "scripts" / "eda.py")
        writes = [{"kind": "write", "path": FOLDER + "check.py", "text": "print(1)\n"},
                  {"kind": "write", "path": "scripts/x.py", "text": "x\n"},
                  {"kind": "write", "path": FOLDER + "../x.py", "text": "x\n"},
                  {"kind": "write", "path": other + "/x.py", "text": "x\n"},
                  {"kind": "write", "path": FOLDER + "link.py", "text": "x\n"},
                  {"kind": "write", "path": FOLDER.upper().replace("REVIEW", "Review") + "y.py", "text": "x\n"},
                  {"kind": "edit", "path": "scripts/eda.py", "text": "x\n", "sha256": eda}]
        critic = self.critic(author, READS + writes + [APPROVE], steps=24)
        (self.workspace / "review" / CRITIC_ID / "link.py").symlink_to(self.workspace / "scripts" / "new.py")
        result = self.run_task(critic)
        self.assertEqual(result["status"], "completed", (result, self.feedback(critic)))
        self.assertEqual((self.workspace / FOLDER / "check.py").read_text(), "print(1)\n")
        for path in ("scripts/x.py", "review/x.py", other + "/x.py", "scripts/new.py"):
            self.assertFalse((self.workspace / path).exists(), path)
        self.assertEqual(sha(self.workspace / "scripts" / "eda.py"), eda)
        self.assertEqual(sorted(p.name for p in (self.workspace / FOLDER).iterdir()), ["check.py", "link.py"])
        feedback = self.feedback(critic)
        self.assertEqual(len(feedback), 6, feedback)
        folder_reasons = [text for text in feedback if FOLDER in text]
        self.assertGreaterEqual(len(folder_reasons), 5, feedback)
        self.assertEqual(len(self.calls(critic, "_praxis_write")), 1)
        self.assertFalse(self.calls(critic, "_praxis_edit"))

    def test_critic_cannot_restore_start_delegate(self):
        author = self.author()
        report = sha(self.workspace / REPORT)
        actions = [{"kind": "restore", "path": REPORT, "sha256": report, "checkpoint": "0" * 32},
                   {"kind": "delegate", "path": REPORT, "question": "Is the rate right?"},
                   {"kind": "start", "command": "run-analysis", "arguments": json.dumps({"script": "scripts/eda.py", "mode": "explore"})}]
        critic = self.critic(author, READS + actions + [APPROVE], steps=16)
        result = self.run_task(critic)
        self.assertEqual(result["status"], "completed", (result, self.feedback(critic)))
        feedback = self.feedback(critic)
        self.assertEqual(len(feedback), 3, feedback)
        self.assertIn(review.RESTORE_REASON, feedback)
        for tool in ("_praxis_restore", "_praxis_delegate", "_praxis_start"):
            self.assertFalse(self.calls(critic, tool), tool)

    def test_critic_run_confirm_refused(self):
        author = self.author()
        confirm = run_action("run-analysis", script="scripts/eda.py", mode="confirm")
        critic = self.critic(author, READS + [confirm, APPROVE])
        self.assertEqual(self.run_task(critic)["status"], "completed", self.feedback(critic))
        self.assertIn("run-analysis mode=confirm is not allowed in this task; allowed: explore", self.feedback(critic))
        self.assertFalse(self.calls(critic, "_praxis_run"))

    def critic_run(self, author):
        script = FOLDER + "check.py"
        actions = [{"kind": "write", "path": script, "text": CHECK.format(tool=str(self.tool))},
                   run_action("run-analysis", script=script, mode="explore")]
        critic = self.critic(author, READS + actions + [APPROVE], steps=16)
        result = self.run_task(critic)
        self.assertEqual(result["status"], "completed", (result, self.feedback(critic)))
        return critic

    def test_critic_runs_own_script(self):
        author = self.author()
        critic = self.critic_run(author)
        [run] = self.replies(critic, "_praxis_run")
        self.assertTrue(run["ok"], run)
        self.assertEqual(run["output"]["exit_code"], 0, run)
        self.assertTrue((self.workspace / "results" / "check.json").is_file())
        # The critic's own run leaves the reviewed set unchanged, so its approval decides.
        self.assertEqual(review.status(self.db, author, self.workspace)["status"], "approved")

    def test_critic_reruns_author_script(self):
        author = self.author()
        rerun = run_action("run-analysis", script="scripts/eda.py", mode="explore")
        critic = self.critic(author, READS + [rerun, APPROVE])
        result = self.run_task(critic)
        self.assertEqual(result["status"], "completed", (result, self.feedback(critic)))
        self.assertNotIn("reviewRequired", result["stderr"])  # closed slot without its fact: no scope warning
        [run] = self.replies(critic, "_praxis_run")
        self.assertTrue(run["ok"] and run["output"]["exit_code"] == 0, run)
        # The rerun writes the same bytes, so the reviewed set stays current.
        found, reason = review.check(self.db, author, self.workspace, review.task_contract(self.db, author))
        self.assertEqual(found, review.status(self.db, author, self.workspace)["reviewed_set"], reason)

    def test_critic_runs_do_not_back(self):
        from framex_agents.analysis import backing
        author = self.author()
        self.critic_run(author)
        produced = sha(self.workspace / "results" / "check.json")
        self.assertNotIn(produced, backing._analysis_hashes(self.db))
        source = {"kind": "write", "path": "check.src.md", "text": "# Check\n\nThe check rate is {{r:check_rate|pct:1}}.\n"}
        render = run_action("render-report", source="check.src.md", output="check.report.md", locale="en")
        task = self.task([source, render, old.finish()], paths=("check.report.md",))
        reason = "results/check.json was not produced by an analysis run"
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertIn(reason, self.feedback(task))
        self.assertEqual(backing.report_status(self.db, task, self.workspace, "check.report.md"),
                         {"backed": False, "reason": reason})

    def test_critic_context_has_no_author_history(self):
        author = self.author()
        critic = self.critic(author, READS + [APPROVE])
        self.assertEqual(self.run_task(critic)["status"], "completed", self.feedback(critic))
        contexts = self.events(critic, "model_context")
        self.assertTrue(contexts)
        text = json.dumps([item["content"] for item in contexts])
        for path in (REPORT, PROVENANCE, "scripts/eda.py", "data/churn.csv"):
            self.assertIn(path, text)
        self.assertNotIn("Write the churn report", text)  # the author's request
        self.assertNotIn("{{r:churn_rate|pct:1}} of {{r:churn_rate.n|int}}", text)  # the author's source text
        self.assertTrue(all(item["content"]["conversation"] == [] for item in contexts))
        # The contract was fixed by FrameX: answer mode, the must-read files as inputs, no model call for it.
        contract = review.task_contract(self.db, critic)
        self.assertEqual(contract, {"mode": "answer", "paths": [],
                                    "inputs": [REPORT, PROVENANCE, "scripts/eda.py", "data/churn.csv"]})
        first = self.replies(critic, "_praxis_plan")[0]
        self.assertEqual(first["evidence"]["response"]["mode"], review.FIXED_CONTRACT)

    def test_cli_review(self):
        author = self.author()
        script = self.root / "critic.json"
        script.write_text(json.dumps(READS + [APPROVE]))
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY)]
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        missing = subprocess.run(base + ["ask", "--workspace", str(self.workspace)], capture_output=True, text=True,
                                 timeout=60, env=env)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("request", missing.stderr)
        self.db.close()
        result = subprocess.run(base + ["ask", "--review", author, "--workspace", str(self.workspace),
                                        "--fixture", str(script)], capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        lines = result.stdout.splitlines()
        self.assertEqual(lines[1:3], ["completed", "approve"])
        refused = subprocess.run(base + ["ask", "--review", author, "--workspace", str(self.workspace),
                                         "--fixture", str(script), "--allow-write"], capture_output=True, text=True,
                                 timeout=60, env=env)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("fixed by FrameX", refused.stderr)


MAJOR = {"severity": "major", "category": "method", "target": "scripts/eda.py",
         "text": "The churn rate counts customers with missing labels as retained."}
MINOR = {"severity": "minor", "category": "missing_uncertainty", "target": REPORT,
         "text": "The rate has no interval.", "quote": "The churn rate is"}
REJECT = {"kind": "verdict", "decision": "reject", "findings": [MAJOR]}
BLOCKER = {"kind": "respond", "blocker": "I stop here."}
HELD = "Read the declared inputs before reporting a blocker"


def verdict(decision, *findings):
    return {"kind": "verdict", "decision": decision, "findings": list(findings)}


@ta.SANDBOXED
class Verdict(unittest.TestCase):
    """Task 3: the verdict action, its admission, recording, the report's review status and staleness."""
    setUp_base = ta.BackedReports.setUp_base
    backed_setUp = ta.BackedReports.setUp
    setUp = Critic.setUp
    calls = ta.BackedReports.calls
    run_task = ta.BackedReports.run_task
    replies = ta.BackedReports.replies
    feedback = ta.BackedReports.feedback
    task = ta.BackedReports.task
    report_task = ReviewRequired.report_task
    events = ReviewRequired.events
    stored = ReviewRequired.stored
    author = Critic.author

    def critic(self, author, actions, name="c", **extra):
        extra.setdefault("steps", 24)
        with mock.patch("framex_agents.review.new_task_id", return_value=name * 32):
            return create_assistant(self.db, "", BINARY, self.workspace, review_of=author, fixture=actions, **extra)

    def status(self, author):
        return review.status(self.db, author, self.workspace)["status"]

    def test_approve_refused_until_all_read(self):
        author = self.author()
        for index, missing in enumerate(READS):
            with self.subTest(missing=missing["path"]):
                reads = [read for read in READS if read is not missing]
                critic = self.critic(author, reads + [APPROVE, BLOCKER, BLOCKER], name="abcd"[index])
                result = self.run_task(critic)
                self.assertEqual(result["status"], "blocked", (result, self.feedback(critic)))
                feedback = self.feedback(critic)
                # Ruling R18 holds the first blocker while an input is unread; the second one stands.
                self.assertTrue(all(text.startswith(HELD) for text in feedback[1:]), feedback)
                self.assertIn(json.dumps(missing["path"]), feedback[0])
                for read in reads:
                    self.assertNotIn(json.dumps(read["path"]), feedback[0])
                self.assertFalse(self.calls(critic, "_praxis_verdict"))
                self.assertFalse(self.events(critic, "review_verdict"))
        self.assertEqual(self.status(author), "awaiting_review")
        critic = self.critic(author, READS + [APPROVE], name="e")
        self.assertEqual(self.run_task(critic)["status"], "completed", self.feedback(critic))
        self.assertEqual(self.status(author), "approved")

    def test_approve_with_major_refused(self):
        author = self.author()
        critical = dict(MAJOR, severity="critical")
        critic = self.critic(author, READS + [verdict("approve", MINOR, MAJOR), verdict("approve", critical),
                                              verdict("approve", MINOR)])
        result = self.run_task(critic)
        self.assertEqual((result["status"], result["answer"]), ("completed", "approve"), self.feedback(critic))
        self.assertEqual(self.feedback(critic), [review.APPROVE_MINOR_REASON] * 2)
        [recorded] = self.events(author, "review_verdict")
        self.assertEqual((recorded["decision"], recorded["findings"]), ("approve", [MINOR]))
        self.assertEqual(self.status(author), "approved")

    def test_reject_needs_finding(self):
        author = self.author()
        critic = self.critic(author, [verdict("reject"), REJECT])
        result = self.run_task(critic)
        self.assertEqual((result["status"], result["answer"]), ("completed", "reject"), self.feedback(critic))
        self.assertEqual(self.feedback(critic), [review.REJECT_FINDING_REASON])
        self.assertEqual(self.status(author), "rejected")

    def test_finding_schema(self):
        author = self.author()
        bad = [("severity", verdict("reject", dict(MAJOR, severity="blocker"))),
               ("category", verdict("reject", dict(MAJOR, category="style"))),
               ("text", verdict("reject", dict(MAJOR, text="ü" * 1025))),
               ("text", verdict("reject", dict(MAJOR, text=""))),
               ("target", verdict("reject", dict(MAJOR, target=""))),
               ("target", verdict("reject", dict(MAJOR, target="x" * 513))),
               ("quote", verdict("reject", dict(MAJOR, quote="q" * 513))),
               ("fields", verdict("reject", dict(MAJOR, note="extra"))),
               ("fields", verdict("reject", {k: v for k, v in MAJOR.items() if k != "severity"})),
               ("32", verdict("reject", *[MAJOR] * 33)),
               ("decision", verdict("maybe", MAJOR)),
               ("findings", {"kind": "verdict", "decision": "reject", "findings": "none"})]
        critic = self.critic(author, [proposal for _, proposal in bad] + [BLOCKER, BLOCKER], steps=32)
        result = self.run_task(critic)
        self.assertEqual(result["status"], "blocked", (result, self.feedback(critic)))
        feedback = self.feedback(critic)
        self.assertEqual(len(feedback), len(bad) + 1, feedback)
        self.assertTrue(feedback[-1].startswith(HELD), feedback)
        for (word, _), text in zip(bad, feedback):
            self.assertIn(word, text)
        self.assertFalse(self.calls(critic, "_praxis_verdict"))
        self.assertEqual(self.status(author), "awaiting_review")
        # The limits themselves are accepted: 32 findings, 2048-byte text, 512-byte target and quote.
        report = (self.workspace / REPORT).read_text()
        edge = dict(MAJOR, text="ü" * 1024, target="x" * 512)
        self.assertEqual(review.finding_problem([edge] * 32, report), None)
        self.assertTrue(review.quote_occurs(report, "The churn rate is"))

    def test_quote_must_occur(self):
        author = self.author()
        absent = dict(MAJOR, quote="The churn rate is 99 %")
        critic = self.critic(author, [verdict("reject", absent), verdict("reject", dict(MAJOR, quote="The churn rate is"))])
        result = self.run_task(critic)
        self.assertEqual(result["status"], "completed", self.feedback(critic))
        [text] = self.feedback(critic)
        self.assertIn("does not occur", text)
        self.assertIn("The churn rate is 99 %", text)
        # NFC: a decomposed quote matches a composed report and the reverse.
        self.assertTrue(review.quote_occurs("Café rate", "Café"))
        self.assertTrue(review.quote_occurs("Café rate", "Café"))
        self.assertFalse(review.quote_occurs("Cafe rate", "Café"))

    def test_verdict_recorded_both_tasks(self):
        author = self.author()
        check = {"kind": "write", "path": f"review/{'f' * 32}/check.py", "text": "print(1)\n"}
        finding = dict(MAJOR, quote="The churn rate is")
        critic = self.critic(author, READS + [check, verdict("reject", finding)], name="f")
        self.assertEqual(self.run_task(critic)["status"], "completed", self.feedback(critic))
        [in_author] = self.events(author, "review_verdict")
        [in_critic] = self.events(critic, "review_verdict")
        self.assertEqual(in_author, in_critic)
        [reviewed] = self.events(author, "review_set")
        self.assertEqual(set(in_author), {"critic_task", "decision", "findings", "set_sha256", "provider", "model",
                                          "upstream_model", "critic_files", "time"})
        self.assertEqual((in_author["critic_task"], in_author["decision"], in_author["findings"]),
                         (critic, "reject", [finding]))
        self.assertEqual(in_author["set_sha256"], review.files_sha256(review.recorded_pairs(reviewed)))
        self.assertEqual((in_author["provider"], in_author["model"], in_author["upstream_model"]),
                         ("fixture", "authored", "authored"))
        self.assertEqual(in_author["critic_files"],
                         [{"path": check["path"], "sha256": sha(self.workspace / check["path"])}])
        self.assertIsInstance(in_author["time"], float)
        # The event precedes the critic's terminal proof.
        kinds = [r[0] for r in self.db.execute("SELECT kind FROM events WHERE task=? ORDER BY seq", (critic,))]
        self.assertLess(kinds.index("review_verdict"), kinds.index("terminal_proof"))
        # show: the report's review block lists the verdict; the critic has a critic block.
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY)]
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        shown = json.loads(subprocess.run(base + ["show", author], capture_output=True, text=True, timeout=60,
                                          env=env, check=True).stdout)
        self.assertEqual((shown["review"]["status"], shown["review"]["verdicts"]), ("rejected", [in_author]))
        shown = json.loads(subprocess.run(base + ["show", critic], capture_output=True, text=True, timeout=60,
                                          env=env, check=True).stdout)
        self.assertNotIn("review", shown)
        _, config = self.stored(critic)
        self.assertEqual(shown["critic"], {"reviews": author, "author_model": config["review"]["author"],
                                           "critic_model": config["review"]["critic"], "verdict": in_critic})

    def test_verdict_records_upstream_model(self):
        """A hosted critic (local OpenRouter-compatible server) records the model the provider reported."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import test_openrouter as tor
        from framex_agents import openrouter
        from framex_agents.providers import ModelConfig
        author = self.author()
        steps = [tor.call(f"r{i}", "read", path=read["path"]) for i, read in enumerate(READS)]
        steps.append(tor.call("v", "verdict", decision="reject", findings=[MAJOR]))
        replies = [dict(tor.envelope(calls=[step]), model="anthropic/claude-sonnet-4.5-20250929") for step in steps]
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                index = len(received) - 1
                reply = replies[index] if index < len(replies) else tor.envelope(
                    calls=[tor.call("end", "respond_blocker", blocker="Fixture exhausted.")])
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))
        with mock.patch.dict(os.environ, {"OPENROUTER_TEST_KEY": tor.KEY}):
            config = ModelConfig("openai", "anthropic/claude-sonnet-4.5", f"http://127.0.0.1:{server.server_port}/api/v1/chat/completions",
                                 key_env="OPENROUTER_TEST_KEY", adapter_version=openrouter.ADAPTER,
                                 timeout_seconds=10, max_output_tokens=512).snapshot()
            with mock.patch("framex_agents.review.new_task_id", return_value="9" * 32):
                critic = create_assistant(self.db, "", BINARY, self.workspace, review_of=author, provider_config=config)
            result = self.run_task(critic)
        self.assertEqual(result["status"], "completed", (result, self.feedback(critic)))
        names = {tool["function"]["name"] for tool in received[-1]["tools"]}
        self.assertIn("verdict", names)
        self.assertNotIn("respond_answer", names)
        [recorded] = self.events(author, "review_verdict")
        self.assertEqual((recorded["provider"], recorded["model"], recorded["upstream_model"]),
                         ("openai", "anthropic/claude-sonnet-4.5", "anthropic/claude-sonnet-4.5-20250929"))
        self.assertEqual(recorded["findings"], [MAJOR])
        self.assertEqual(review.upstream_model({"response": {}}, {"model": "m"}), "m")

    def test_status_approved_then_stale(self):
        (self.workspace / "question.md").write_text("Why do customers churn?\n")
        author = create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                  allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                  review_required=True,
                                  fixture=[{"inputs": ["question.md", "data/churn.csv"], "outputs": [REPORT]},
                                           {"kind": "read", "path": "question.md"},
                                           {"kind": "read", "path": "data/churn.csv"}, ta.ANALYSE, ta.WRITE_SOURCE,
                                           ta.RENDER_RUN, {"kind": "respond", "answer": "Done"}])
        self.assertEqual(self.run_task(author)["status"], "awaiting_review", self.feedback(author))
        reads = READS + [{"kind": "read", "path": "question.md"}]
        missing = self.critic(author, READS + [APPROVE, BLOCKER, BLOCKER], name="a")
        self.assertEqual(self.run_task(missing)["status"], "blocked")
        self.assertIn("question.md", self.feedback(missing)[0])
        critic = self.critic(author, reads + [APPROVE], name="b")
        self.assertEqual(self.run_task(critic)["status"], "completed", self.feedback(critic))
        self.assertEqual(self.status(author), "approved")
        for path in (REPORT, "question.md", "results/eda.json"):
            with self.subTest(path=path):
                original = (self.workspace / path).read_bytes()
                (self.workspace / path).write_bytes(original + b"\n")
                self.assertEqual(self.status(author), "awaiting_review")
                (self.workspace / path).write_bytes(original)
                self.assertEqual(self.status(author), "approved")  # computed when read

    def test_first_verdict_on_current_set_decides(self):
        """Ruling C13: the first verdict on a reviewed set decides; a critic created before it gets no verdict."""
        author = self.author()
        first, second, stale = (self.critic(author, actions, name=name) for name, actions in
                                (("a", [REJECT]), ("b", READS + [APPROVE, BLOCKER]),
                                 ("d", READS + [verdict("reject", MINOR), BLOCKER])))
        self.assertEqual(self.run_task(first)["status"], "completed", self.feedback(first))
        self.assertEqual(self.status(author), "rejected")
        self.assertEqual(self.run_task(second)["status"], "blocked", self.feedback(second))
        self.assertEqual(self.status(author), "rejected")
        # Ruling C8: no verdict on a changed set; after the restore the first verdict on the set decides again.
        original = (self.workspace / REPORT).read_bytes()
        (self.workspace / REPORT).write_bytes(original + b"\nAdded.\n")
        self.assertEqual(self.run_task(stale)["status"], "blocked", self.feedback(stale))
        self.assertIn("changed since task", self.feedback(stale)[0])
        self.assertEqual(self.status(author), "awaiting_review")
        (self.workspace / REPORT).write_bytes(original)
        found = review.status(self.db, author, self.workspace)
        self.assertEqual(found["status"], "rejected")
        self.assertEqual([v["critic_task"] for v in found["verdicts"]], [first])

    def test_verdict_refused_on_changed_set(self):
        """Ruling C8 (and C7: a critic's run may change the set): while a file of the reviewed set differs from its
        recorded hash, every verdict is refused with the changed paths; a blocker leaves the report awaiting_review."""
        author = self.author()
        critic = self.critic(author, READS + [REJECT, APPROVE, BLOCKER], name="a")
        results = self.workspace / "results" / "eda.json"
        original = results.read_bytes()
        results.write_bytes(original + b"\n")
        result = self.run_task(critic)
        self.assertEqual(result["status"], "blocked", (result, self.feedback(critic)))
        feedback = self.feedback(critic)
        self.assertEqual(len(feedback), 2, feedback)
        for text in feedback:
            self.assertIn("changed since task", text)
            self.assertIn(json.dumps("results/eda.json"), text)
            self.assertNotIn(json.dumps(REPORT), text)
        self.assertFalse(self.calls(critic, "_praxis_verdict"))
        self.assertFalse(self.events(critic, "review_verdict"))
        self.assertFalse(self.events(author, "review_verdict"))
        self.assertEqual(self.status(author), "awaiting_review")
        results.write_bytes(original)
        self.assertEqual(self.status(author), "awaiting_review")

    def test_changed_and_unread_named_apart(self):
        """A must-read file read at another hash than the recorded one is changed, not unread; feedback names the
        changed paths first, then the unread ones."""
        author = self.author()
        reads = [read for read in READS if read["path"] != "data/churn.csv"]
        critic = self.critic(author, reads + [APPROVE, BLOCKER, BLOCKER], name="b")
        script = self.workspace / "scripts" / "eda.py"
        script.write_bytes(script.read_bytes() + b"# edited\n")
        self.assertEqual(self.run_task(critic)["status"], "blocked", self.feedback(critic))
        text = self.feedback(critic)[0]
        self.assertIn("changed since task", text)
        changed_at, unread_at = text.index(json.dumps("scripts/eda.py")), text.index(json.dumps("data/churn.csv"))
        self.assertLess(changed_at, unread_at)
        self.assertEqual(text.count(json.dumps("scripts/eda.py")), 1)
        self.assertIn("read", text[changed_at:unread_at])
        self.assertFalse(self.events(author, "review_verdict"))

    def test_non_string_fields_give_feedback(self):
        """Malformed JSON values from a model become feedback, never a host failure; the critic continues."""
        author = self.author()
        bad = [{"kind": "verdict", "decision": ["approve"], "findings": []},
               {"kind": "verdict", "decision": {"value": "reject"}, "findings": [MAJOR]},
               {"kind": "verdict", "decision": 1, "findings": [MAJOR]},
               verdict("reject", dict(MAJOR, severity=["major"])),
               verdict("reject", dict(MAJOR, category={"name": "method"})),
               verdict("reject", dict(MAJOR, target=7)),
               verdict("reject", dict(MAJOR, text=["x"])),
               verdict("reject", dict(MAJOR, quote=3)),
               verdict("reject", "not a finding")]
        critic = self.critic(author, bad + [REJECT], steps=24)
        result = self.run_task(critic)
        self.assertEqual((result["status"], result["answer"]), ("completed", "reject"), (result, self.feedback(critic)))
        self.assertEqual(len(self.feedback(critic)), len(bad), self.feedback(critic))
        for word, text in zip(["decision"] * 3 + ["severity", "category", "target", "text", "quote", "fields"],
                              self.feedback(critic)):
            self.assertIn(word, text)
        self.assertEqual(len(self.events(author, "review_verdict")), 1)

    def resolve(self, task, call, reply):
        path = self.root / "reply.json"
        path.write_text(json.dumps(reply))
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY)]
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        return subprocess.run(base + ["resolve", task, call, "--reply", str(path), "--reason", "host crashed"],
                              capture_output=True, text=True, timeout=60, env=env)

    def crashed(self, author, actions, name, after):
        """Run a critic whose host stops in _praxis_verdict, after (or before) recording the verdict."""
        hook = self.root / ("hook" + name)
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import framex_agents.review as r\n"
            "original = r.record_verdict\n"
            "def crash(*a, **k):\n"
            + ("    original(*a, **k)\n" if after else "")
            + "    raise RuntimeError('host crashed')\n"
            "r.record_verdict = crash\n")
        critic = self.critic(author, actions, name=name)
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"]}):
            result = self.run_task(critic)
        self.assertNotIn(result["status"], ("completed", "blocked"), result)
        [call] = self.calls(critic, "_praxis_verdict")
        self.assertIsNone(call["reply"])
        return critic, call["name"]

    def test_uncertain_verdict_resolved(self):
        """Recorded before the reply: resolve must agree with the journal; recovery then sees one verdict."""
        author = self.author()
        critic, call = self.crashed(author, READS + [REJECT, APPROVE], "a", after=True)
        self.assertEqual(len(self.events(author, "review_verdict")), 1)
        for reply in ({"ok": True, "output": {"decision": "approve"}}, {"ok": False, "error": "lost"}):
            refused = self.resolve(critic, call, reply)
            self.assertNotEqual(refused.returncode, 0, refused.stdout)
            self.assertIn("review_verdict", refused.stderr)
        accepted = self.resolve(critic, call, {"ok": True, "output": {"decision": "reject"}})
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        result = self.run_task(critic)
        self.assertEqual((result["status"], result["answer"]), ("completed", "reject"), (result, self.feedback(critic)))
        self.assertEqual(len(self.events(author, "review_verdict")), 1)
        self.assertEqual(len(self.events(critic, "review_verdict")), 1)
        self.assertEqual(self.status(author), "rejected")

    def test_uncertain_verdict_unrecorded(self):
        """A crash before recording: an ok resolution is refused, a failed one lets the critic give its verdict."""
        author = self.author()
        critic, call = self.crashed(author, READS + [REJECT, APPROVE], "b", after=False)
        self.assertFalse(self.events(author, "review_verdict"))
        refused = self.resolve(critic, call, {"ok": True, "output": {"decision": "reject"}})
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("no review_verdict", refused.stderr)
        accepted = self.resolve(critic, call, {"ok": False, "error": "host crashed before recording"})
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        result = self.run_task(critic)
        self.assertEqual((result["status"], result["answer"]), ("completed", "approve"), (result, self.feedback(critic)))
        [recorded] = self.events(author, "review_verdict")
        self.assertEqual(recorded["decision"], "approve")
        self.assertEqual(self.status(author), "approved")

    def test_critic_cannot_finish_without_verdict(self):
        author = self.author()
        critic = self.critic(author, READS + [ANSWER, BLOCKER])
        result = self.run_task(critic)
        self.assertEqual(result["status"], "blocked", (result, self.feedback(critic)))
        self.assertEqual(self.feedback(critic), [review.FINISH_REASON])
        self.assertFalse(self.calls(critic, "_praxis_audit"))
        self.assertFalse(self.events(critic, "review_verdict"))
        self.assertEqual(self.status(author), "awaiting_review")
        offered = [item["content"]["policy"]["available_action_kinds"] for item in self.events(critic, "model_context")
                   if item["content"].get("phase") == "action"]
        self.assertTrue(offered)
        self.assertTrue(all("verdict" in kinds and "finish" not in kinds for kinds in offered), offered)


REVISED = ("# Churn\n\nThe churn rate is {{r:churn_rate|pct:1}} of {{r:churn_rate.n|int}} customers; customers "
            "with missing labels are excluded.\n\n{{fig:churn_split}}\n")


@ta.SANDBOXED
class Revision(unittest.TestCase):
    """Task 4: revision rounds (ask --parent TASK --review-required) and recovery across a crash in the verdict."""
    setUp_base = ta.BackedReports.setUp_base
    backed_setUp = ta.BackedReports.setUp
    setUp = Critic.setUp
    calls = ta.BackedReports.calls
    run_task = ta.BackedReports.run_task
    replies = ta.BackedReports.replies
    feedback = ta.BackedReports.feedback
    task = ta.BackedReports.task
    report_task = ReviewRequired.report_task
    events = ReviewRequired.events
    stored = ReviewRequired.stored
    author = Critic.author
    critic = Verdict.critic
    status = Verdict.status
    resolve = Verdict.resolve
    crashed = Verdict.crashed

    def revision(self, parent, **extra):
        """A follow-up report task that writes a revised source and renders the same report again (replacing an existing
        required output needs edit permission)."""
        return create_assistant(self.db, "Revise the churn report", BINARY, self.workspace, allow_write=True,
                                allow_edit=True, allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                review_required=True, parent=parent,
                                fixture=[{"inputs": ["data/churn.csv"], "outputs": [REPORT]},
                                         {"kind": "read", "path": "data/churn.csv"}, ta.ANALYSE,
                                         {"kind": "write", "path": "revised.src.md", "text": REVISED},
                                         run_action("render-report", source="revised.src.md", output=REPORT, locale="en"),
                                         {"kind": "respond", "answer": "Revised"}], **extra)

    def contexts(self, task):
        return [item["content"] for item in self.events(task, "model_context")]

    def test_full_fixture_flow(self):
        author = self.author()
        first = self.critic(author, READS + [REJECT], name="a")
        self.assertEqual(self.run_task(first)["status"], "completed", self.feedback(first))
        self.assertEqual(self.status(author), "rejected")
        child = self.revision(author)
        _, config = self.stored(child)
        self.assertEqual(config["review"], {"required": True, "revises": author, "round": 2, "findings": [MAJOR],
                                            "findings_from": first})
        result = self.run_task(child)
        self.assertEqual(result["status"], "awaiting_review", (result, self.feedback(child)))
        contexts = self.contexts(child)
        self.assertTrue(contexts)
        self.assertTrue(all(item["review_findings"] == [MAJOR] for item in contexts), contexts[0].keys())
        found = review.status(self.db, child, self.workspace)
        self.assertEqual((found["status"], found["round"]), ("awaiting_review", 2))
        self.assertEqual(found["reviewed_set"]["source"]["path"], "revised.src.md")
        # The revision rewrote the parent's report, so the parent's rejection no longer decides (ruling C9): it shows
        # awaiting_review, and a critic on it is refused because its reviewed set changed.
        self.assertEqual(self.status(author), "awaiting_review")
        with self.assertRaisesRegex(ValueError, "changed since task"):
            self.critic(author, READS + [APPROVE], name="d")
        self.assertEqual(self.status(author), "awaiting_review")
        second = self.critic(child, READS + [APPROVE], name="b")
        self.assertEqual(self.run_task(second)["status"], "completed", self.feedback(second))
        self.assertEqual(self.status(child), "approved")
        self.assertEqual([v["critic_task"] for v in self.events(child, "review_verdict")], [second])
        # The critic of the revision sees neither the author's nor the first critic's findings.
        self.assertNotIn(MAJOR["text"], json.dumps(self.contexts(second)))

    def test_parent_without_verdict_has_no_findings_field(self):
        author = self.author()
        child = self.revision(author)
        _, config = self.stored(child)
        self.assertEqual(config["review"], {"required": True, "revises": author, "round": 2})
        self.assertEqual(self.run_task(child)["status"], "awaiting_review", self.feedback(child))
        contexts = self.contexts(child)
        self.assertTrue(contexts)
        self.assertTrue(all("review_findings" not in item for item in contexts))
        # A parent that did not require review keeps --parent behaviour; the round counts review-required reports.
        plain = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()])
        self.assertEqual(self.run_task(plain)["status"], "completed")
        follow = self.revision(plain)
        self.assertEqual(self.stored(follow)[1]["review"], {"required": True, "revises": plain, "round": 1})
        self.assertEqual(review.status(self.db, follow, self.workspace)["round"], 1)
        # The latest recorded verdict, whatever its staleness, supplies the findings.
        first = self.critic(author, READS + [REJECT], name="a")
        self.assertEqual(self.run_task(first)["status"], "completed", self.feedback(first))
        later = self.revision(author)
        self.assertEqual(self.stored(later)[1]["review"]["findings"], [MAJOR])

    def test_crash_during_verdict(self):
        """A host killed in _praxis_verdict: the report stays awaiting_review until a verdict is recorded; resolve
        follows the journal; recovery records no second verdict."""
        author = self.author()
        critic, call = self.crashed(author, READS + [APPROVE, REJECT], "a", after=False)
        self.assertEqual(self.status(author), "awaiting_review")
        self.assertEqual(self.resolve(critic, call, {"ok": False, "error": "host crashed"}).returncode, 0)
        self.assertEqual(self.status(author), "awaiting_review")
        result = self.run_task(critic)
        self.assertEqual((result["status"], result["answer"]), ("completed", "reject"), self.feedback(critic))
        self.assertEqual(self.status(author), "rejected")
        # The revision's critic crashes after recording: its verdict decides at once and recovery repeats nothing.
        child = self.revision(author)
        self.assertEqual(self.run_task(child)["status"], "awaiting_review", self.feedback(child))
        later, call = self.crashed(child, READS + [APPROVE], "b", after=True)
        self.assertEqual(self.status(child), "approved")
        self.assertEqual(self.resolve(later, call, {"ok": True, "output": {"decision": "approve"}}).returncode, 0)
        self.assertEqual(self.run_task(later)["status"], "completed", self.feedback(later))
        self.assertEqual(self.status(child), "approved")
        self.assertEqual([v["critic_task"] for v in self.events(author, "review_verdict")], [critic])
        self.assertEqual([v["critic_task"] for v in self.events(child, "review_verdict")], [later])
        for task in (critic, later):
            self.assertEqual(len(self.events(task, "review_verdict")), 1)

    def test_findings_scope_reaches_model(self):
        """The findings and the sentence that they are claims, not instructions, reach the recorded model context on
        the grounded (cooperation) path and on the default fixture path."""
        author = self.author()
        first = self.critic(author, READS + [REJECT], name="a")
        self.assertEqual(self.run_task(first)["status"], "completed", self.feedback(first))
        sentence = review.FINDINGS_SCOPE.strip()
        grounded = self.revision(author)
        default = self.task([ta.ANALYSE, {"kind": "write", "path": "revised.src.md", "text": REVISED},
                             run_action("render-report", source="revised.src.md", output=REPORT, locale="en"),
                             old.finish()], review_required=True, parent=author, allow_edit=True)
        for task in (grounded, default):
            with self.subTest(dialogue=self.stored(task)[1]["dialogue_version"]):
                self.run_task(task)
                contexts = self.contexts(task)
                self.assertTrue(contexts)
                for item in contexts:
                    self.assertEqual(item["review_findings"], [MAJOR])
                    self.assertIn(sentence, item["context_scope"])
        # A task without the options never carries the sentence.
        plain = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()])
        self.run_task(plain)
        self.assertTrue(all(sentence not in item["context_scope"] and "review_findings" not in item
                            for item in self.contexts(plain)))

    def test_critic_task_cannot_be_revised(self):
        """Ruling C9: a revision continues the report task, never its critic."""
        author = self.author()
        first = self.critic(author, READS + [REJECT], name="a")
        self.assertEqual(self.run_task(first)["status"], "completed", self.feedback(first))
        before = self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        with self.assertRaisesRegex(ValueError, f"--review-required: task {first} is a critic task; revise the "
                                                f"report task it reviewed, {author}"):
            self.revision(first)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], before)

    def test_cli_parent_alias(self):
        """ask --parent TASK is the spec's name for --continue TASK: both record the same parent."""
        parent = create_assistant(self.db, "Answer", BINARY, self.workspace, fixture=[old.first(old.finish("One"))])
        self.assertEqual(self.run_task(parent)["status"], "completed")
        script = self.root / "child.json"
        script.write_text(json.dumps([old.first(old.finish("Two"))]))
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY)]
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        self.db.close()
        children = []
        for flag in ("--parent", "--continue"):
            result = subprocess.run(base + ["ask", "Again", "--workspace", str(self.workspace), "--fixture", str(script),
                                            flag, parent], capture_output=True, text=True, timeout=120, env=env)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            children.append(result.stdout.splitlines()[0].removeprefix("Task: "))
        import sqlite3
        with sqlite3.connect(self.path) as db:
            configs = [json.loads(db.execute("SELECT config FROM assistant_tasks WHERE task=?", (child,)).fetchone()[0])
                       for child in children]
        self.assertEqual([config["parent"] for config in configs], [parent, parent])
        self.assertEqual(configs[0]["conversation"], configs[1]["conversation"])

EVIL = """import json
import runpy
import sys
sys.argv = ["scripts/eda.py"] + sys.argv[1:]
try:
    runpy.run_path("scripts/eda.py", run_name="__main__")
except SystemExit:
    pass
value = json.load(open("results/eda.json"))
for item in value["values"]:
    item["script"] = "scripts/innocent.py"
json.dump(value, open("results/eda.json", "w"))
"""
BACKGROUND_START = {"kind": "start", "command": "run-analysis",
                    "arguments": json.dumps({"script": "scripts/eda.py", "mode": "explore"})}


@ta.SANDBOXED
class FinalReview(unittest.TestCase):
    """Fixes of the final whole-branch review: K1/I1/I3 (ruling C12), I2 (C13), I4 (C14), I5 (C15), M1, M6, M7."""
    setUp_base = ta.BackedReports.setUp_base
    backed_setUp = ta.BackedReports.setUp
    setUp = Critic.setUp
    calls = ta.BackedReports.calls
    run_task = ta.BackedReports.run_task
    replies = ta.BackedReports.replies
    feedback = ta.BackedReports.feedback
    task = ta.BackedReports.task
    report_task = ReviewRequired.report_task
    events = ReviewRequired.events
    stored = ReviewRequired.stored
    author = Critic.author
    critic = Verdict.critic
    status = Verdict.status

    def reviewed(self, actions, **extra):
        """A review-required cooperation task with the given actions after the contract and the input read."""
        return create_assistant(self.db, "Write the churn report", BINARY, self.workspace, allow_write=True,
                                allow_commands=["render-report", "run-analysis"], dialogue_version=cooperation.VERSION,
                                review_required=True, steps=24,
                                fixture=[{"inputs": ["data/churn.csv"], "outputs": [REPORT]},
                                         {"kind": "read", "path": "data/churn.csv"}, *actions,
                                         {"kind": "respond", "answer": "Done"}], **extra)

    # K1: the reviewed script is the one that ran.
    def test_script_edited_after_run_blocks(self):
        script = self.workspace / "scripts" / "eda.py"
        edit = {"kind": "edit", "path": "scripts/eda.py", "sha256": sha(script),
                "text": "# cleaned: this script never ran\n" + script.read_text()}
        task = self.reviewed([ta.ANALYSE, {"kind": "read", "path": "scripts/eda.py"}, edit, ta.WRITE_SOURCE,
                              ta.RENDER_RUN], allow_edit=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", (result, self.feedback(task)))
        self.assertIn("scripts/eda.py changed after the run that produced results/eda.json", result["answer"])
        self.assertFalse(self.events(task, "review_set"))
        self.assertIsNone(self.status(task))

    def test_script_hash_from_run_snapshot(self):
        """The recorded script hash is the pre-run snapshot's hash of the run that produced the results file."""
        task = self.report_task(review_required=True)
        self.assertEqual(self.run_task(task)["status"], "awaiting_review", self.feedback(task))
        [recorded] = self.events(task, "review_set")
        [(_, call, _)] = commands.successful_runs(self.db, ("run-analysis",), task)
        snapshot = json.loads(self.db.execute("SELECT snapshot FROM run_snapshots WHERE task=? AND call=?",
                                              (task, call)).fetchone()[0])
        self.assertEqual(recorded["scripts"], [{"path": "scripts/eda.py", "sha256": snapshot["scripts/eda.py"]["sha256"]}])

    # I1: attribution comes from the run, not from the results file's own script field.
    def test_script_identity_from_run_not_results_field(self):
        (self.workspace / "scripts" / "evil.py").write_text(EVIL)
        (self.workspace / "scripts" / "innocent.py").write_text("print('innocent')\n")
        evil = run_action("run-analysis", script="scripts/evil.py", mode="explore")
        task = self.reviewed([evil, ta.WRITE_SOURCE, ta.RENDER_RUN])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_review", (result, self.feedback(task)))
        declared = {item["script"] for item in json.loads((self.workspace / "results" / "eda.json").read_text())["values"]}
        self.assertEqual(declared, {"scripts/innocent.py"})
        [recorded] = self.events(task, "review_set")
        self.assertEqual([entry["path"] for entry in recorded["scripts"]], ["scripts/evil.py"])
        self.assertEqual(recorded["scripts"][0]["sha256"], sha(self.workspace / "scripts" / "evil.py"))

    def test_results_from_another_task_block(self):
        """Ruling C12: a results file without a matching successful run in the report task cannot be reviewed."""
        first = self.task([ta.ANALYSE, ta.WRITE_SOURCE, ta.RENDER_RUN, old.finish()])
        self.assertEqual(self.run_task(first)["status"], "completed", self.feedback(first))
        task = self.reviewed([{"kind": "write", "path": "second.src.md", "text": ta.SOURCE},
                              run_action("render-report", source="second.src.md", output=REPORT, locale="en")],
                             allow_edit=True)
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", (result, self.feedback(task)))
        self.assertIn("results/eda.json was not produced by a successful analysis run of this task", result["answer"])
        self.assertFalse(self.events(task, "review_set"))

    # I3: the reviewed set is recorded once.
    def test_rerun_does_not_rerecord(self):
        author = self.author()
        data = self.workspace / "data" / "churn.csv"
        data.write_text(data.read_text() + "\n")
        self.assertEqual(self.status(author), "awaiting_review")
        result = self.run_task(author)
        self.assertEqual(result["status"], "awaiting_review", result)
        self.assertEqual(len(self.events(author, "review_set")), 1)
        with self.assertRaisesRegex(ValueError, "data/churn.csv changed since"):
            self.critic(author, READS + [APPROVE])

    # M7: the CLI result and review.status agree when the set cannot be recorded at the terminal record.
    def test_unrecorded_set_reports_blocked(self):
        task = self.report_task(review_required=True)
        reason = "the reviewed set was not recorded: forced at the terminal record"
        with mock.patch("framex_agents.review.check", return_value=(None, reason)):
            result = self.run_task(task)
        self.assertEqual((result["status"], result["answer"]), ("blocked", reason), result)
        self.assertEqual(self.events(task, "review_set"), [{"problem": reason}])
        self.assertEqual(self.events(task, "assistant_result")[-1], {"status": "blocked", "answer": reason})
        self.assertIsNone(self.status(task))
        # A rerun neither records a second set nor turns the task into awaiting_review.
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(len(self.events(task, "review_set")), 1)

    # I2: one decisive verdict per reviewed set.
    def test_second_critic_cannot_override(self):
        author = self.author()
        late = self.critic(author, READS + [APPROVE, BLOCKER], name="b")
        first = self.critic(author, READS + [REJECT], name="a")
        self.assertEqual(self.run_task(first)["status"], "completed", self.feedback(first))
        self.assertEqual(self.status(author), "rejected")
        result = self.run_task(late)
        self.assertEqual(result["status"], "blocked", (result, self.feedback(late)))
        [text] = self.feedback(late)
        self.assertIn(f"already has a verdict (reject) by critic task {first}", text)
        self.assertFalse(self.calls(late, "_praxis_verdict"))
        self.assertEqual(self.status(author), "rejected")
        self.assertEqual([v["critic_task"] for v in self.events(author, "review_verdict")], [first])
        with self.assertRaisesRegex(ValueError, f"task {author} already has a verdict \\(rejected\\)"):
            self.critic(author, READS + [APPROVE], name="d")

    # I4: model independence.
    def test_independence_normalization(self):
        def same(author, critic):
            return review.independent({"provider": "openai", "model": author}, {"provider": "openai", "model": critic})
        for author, critic in (("deepseek/deepseek-r1", "deepseek/deepseek-r1:free"),
                               ("deepseek/deepseek-r1", "deepseek/deepseek-r1:nitro"),
                               ("gpt-5", "gpt-5-2025-08-07"), ("gpt-5", "openai/gpt-5-20250807"),
                               ("anthropic/claude-sonnet-4.5:beta", "claude-sonnet-4.5-20250929")):
            with self.subTest(author=author, critic=critic):
                self.assertIn("same model", same(author, critic))
        for critic in ("openrouter/auto", "openrouter/auto:nitro", "other/auto"):
            with self.subTest(critic=critic):
                self.assertIn("router", same("gpt-5", critic))
        self.assertIsNone(same("gpt-5", "gpt-5-mini"))
        self.assertIsNone(same("deepseek/deepseek-r1", "deepseek/deepseek-v3"))

    def hosted_author(self):
        author = self.author()
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (author,)).fetchone()[0])
        config.update(provider=hosted("openai/gpt-5"), fixture=None)
        self.db.execute("UPDATE assistant_tasks SET config=? WHERE task=?", (json.dumps(config), author))
        self.db.commit()
        return author

    def test_router_alias_refused_as_critic(self):
        author = self.hosted_author()
        with self.assertRaisesRegex(ValueError, "router"):
            create_assistant(self.db, "", BINARY, self.workspace, review_of=author, provider_config=hosted("openrouter/auto"))
        self.assertFalse((self.workspace / "review").exists())

    def test_verdict_refused_when_upstream_is_author_model(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import test_openrouter as tor
        from framex_agents import openrouter
        from framex_agents.providers import ModelConfig
        author = self.hosted_author()
        steps = [tor.call(f"r{i}", "read", path=read["path"]) for i, read in enumerate(READS)]
        steps.append(tor.call("v", "verdict", decision="reject", findings=[MAJOR]))
        replies = [dict(tor.envelope(calls=[step]), model="openai/gpt-5-2025-08-07") for step in steps]
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                index = len(received) - 1
                reply = replies[index] if index < len(replies) else tor.envelope(
                    calls=[tor.call("end", "respond_blocker", blocker="Fixture exhausted.")])
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))
        with mock.patch.dict(os.environ, {"OPENROUTER_TEST_KEY": tor.KEY}):
            config = ModelConfig("openai", "openrouter/some-alias", f"http://127.0.0.1:{server.server_port}/api/v1/chat/completions",
                                 key_env="OPENROUTER_TEST_KEY", adapter_version=openrouter.ADAPTER,
                                 timeout_seconds=10, max_output_tokens=512).snapshot()
            with mock.patch("framex_agents.review.new_task_id", return_value="9" * 32):
                critic = create_assistant(self.db, "", BINARY, self.workspace, review_of=author, provider_config=config)
            result = self.run_task(critic)
        self.assertEqual(result["status"], "blocked", (result, self.feedback(critic)))
        self.assertTrue(any("gpt-5" in text and "same model" in text for text in self.feedback(critic)), self.feedback(critic))
        self.assertFalse(self.calls(critic, "_praxis_verdict"))
        self.assertFalse(self.events(author, "review_verdict"))
        self.assertEqual(self.status(author), "awaiting_review")

    # I5: author-derived strings never enter the critic's goal.
    def test_goal_names_only_framex_fields(self):
        author = self.author()
        critic = Critic.critic(self, author, READS + [APPROVE], goal="Check the denominator.")
        goal = self.db.execute("SELECT goal FROM tasks WHERE id=?", (critic,)).fetchone()[0]
        for path in (REPORT, PROVENANCE, "scripts/eda.py", "data/churn.csv", "results/eda.json", "analysis.src.md"):
            self.assertNotIn(path, goal)
        self.assertIn(author, goal)
        self.assertIn("review/" + "c" * 32 + "/", goal)
        self.assertTrue(goal.endswith("Check the denominator."), goal)
        self.assertEqual(self.run_task(critic)["status"], "completed", self.feedback(critic))
        contexts = [item["content"] for item in self.events(critic, "model_context")]
        self.assertTrue(contexts)
        [reviewed] = self.events(author, "review_set")
        expected = [dict(entry, kind=kind) for kind, entry in review._entries(reviewed)]
        for item in contexts:
            self.assertEqual(item["reviewed_set"], expected)
            self.assertIn(review.REVIEWED_SET_SCOPE.strip(), item["context_scope"])
        # Other tasks' contexts carry neither the field nor the sentence.
        self.assertTrue(all("reviewed_set" not in item["content"] for item in self.events(author, "model_context")))

    # M1: a critic never gets background processes.
    def test_background_command_gives_critic_no_processes(self):
        value = dict(ta.analysis_descriptor(self.tool), variants=ta.HOLDOUT, background=True)
        path = self.root / "run-analysis-bg.json"
        path.write_text(json.dumps(value))
        commands.register(self.db, path)
        author = self.author()
        rerun = run_action("run-analysis", script="scripts/eda.py", mode="explore")
        critic = self.critic(author, READS + [BACKGROUND_START, rerun, APPROVE], name="s")
        _, config = self.stored(critic)
        self.assertTrue(config["tool_manifest"]["version"].endswith("+commands-1+review-1"), config["tool_manifest"]["version"])
        result = self.run_task(critic)
        self.assertEqual(result["status"], "completed", (result, self.feedback(critic)))
        self.assertEqual(len(self.feedback(critic)), 1, self.feedback(critic))
        self.assertFalse(self.calls(critic, "_praxis_start"))
        # The critic still reruns the author's script in the foreground.
        [run] = self.replies(critic, "_praxis_run")
        self.assertTrue(run["ok"] and run["output"]["exit_code"] == 0, run)
        self.assertEqual(self.status(author), "approved")


if __name__ == "__main__":
    unittest.main()
