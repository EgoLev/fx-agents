"""Provisional LLM judges stay separate from human review; providers are scripted."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "evaluation"), str(HERE)]
import judge  # noqa: E402
from framex_agents.providers import ModelReply  # noqa: E402


class Scripted:
    def __init__(self, replies):
        self.replies, self.contexts = list(replies), []

    def complete(self, prompt, context, *, schema=None):
        self.contexts.append(context)
        value = self.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return ModelReply(value, {"usage": {"cost": 0.001}}, 100)


def runs(directory, model="openai/test-model", answers=("Which date: 2026-10-08 or 2026-10-15?", "Done.")):
    root = Path(directory)
    model_dir = root / "m"
    model_dir.mkdir(parents=True)
    case = {"id": "conflicting_dates", "request": "Ask me which date.", "inputs": {"a.md": "2026-10-08"},
            "reference": {"human_review": "Does it really ask?"}}
    (model_dir / "suite.json").write_text(json.dumps({"cases": [case]}))
    (model_dir / "manifest.json").write_text(json.dumps({"provider": {"model": model}}))
    for trial, answer in enumerate(answers, 1):
        run = model_dir / f"conflicting_dates-0{trial}-praxis"
        (run / "workspace").mkdir(parents=True)
        (run / "workspace" / "a.md").write_text("2026-10-08")
        if trial == 2:
            (run / "workspace" / "out.json").write_text("{}")
        (run / "assessment.json").write_text(json.dumps({
            "case": "conflicting_dates", "trial": trial, "status": "awaiting_user", "answer": answer,
            "assessment": {"criteria_passed": True, "checks": [{"name": "SECRET-AUTOMATIC", "passed": True}],
                           "human_review": {"status": "pending", "reviewer": None, "judgment": None,
                                            "instruction": "Does it really ask?"}}}))
    return root


class JudgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = runs(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_judge_sees_the_worksheet_material_but_not_the_automatic_result(self):
        provider = Scripted([{"judgment": "ok", "reason": "asks"}, {"judgment": "not_ok", "reason": "no question"}])
        judge.judge(self.root, "anthropic/judge", live=True, provider=provider)
        self.assertEqual(len(provider.contexts), 2)
        for context in provider.contexts:
            self.assertNotIn("SECRET-AUTOMATIC", context)
            self.assertNotIn("criteria_passed", context)
            self.assertIn("Does it really ask?", context)
        self.assertIn("out.json", provider.contexts[1])
        self.assertNotIn('"a.md": "2026-10-08"', provider.contexts[0].split('"created_files"')[1])

    def test_verdicts_go_to_a_new_separate_file_and_never_touch_human_review(self):
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        path, record = judge.judge(self.root, "anthropic/judge", live=True,
                                   provider=Scripted([{"judgment": "ok", "reason": "a"}, {"judgment": "ok", "reason": "b"}]))
        self.assertEqual(path.name, "judgments-llm-1.json")
        self.assertEqual(record["status"], judge.STATUS)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        path2, _ = judge.judge(self.root, "google/judge", live=True,
                               provider=Scripted([{"judgment": "ok", "reason": "a"}, {"judgment": "ok", "reason": "b"}]))
        self.assertEqual(path2.name, "judgments-llm-2.json")
        self.assertEqual(json.loads(path.read_text())["judge"]["model"], "anthropic/judge")

    def test_invalid_replies_and_failed_calls_are_not_verdicts_and_cost_stays_unknown(self):
        _, record = judge.judge(self.root, "anthropic/judge", live=True,
                                provider=Scripted([{"judgment": "maybe", "reason": "?"}, TimeoutError()]))
        self.assertEqual([j["status"] for j in record["judgments"]], ["invalid_reply", "call_failed"])
        self.assertEqual(record["summary"]["judged"], 0)
        self.assertIsNone(record["summary"]["provider_reported_usd"])

    def test_a_model_under_test_cannot_judge_itself(self):
        with self.assertRaises(ValueError):
            judge.judge(self.root, "openai/test-model", live=True, provider=Scripted([]))

    def test_dry_run_writes_nothing(self):
        path, record = judge.judge(self.root, "anthropic/judge", live=False)
        self.assertIsNone(path)
        self.assertEqual(record["summary"]["attempts"], 2)
        self.assertEqual(list(self.root.glob("judgments-llm-*.json")), [])

    def test_calibration_compares_only_named_human_judgments(self):
        judge.worksheet(self.root)
        self.assertNotIn("SECRET-AUTOMATIC", (self.root / "WORKSHEET.md").read_text())
        judge.judge(self.root, "anthropic/judge", live=True,
                    provider=Scripted([{"judgment": "ok", "reason": "a"}, {"judgment": "ok", "reason": "b"}]))
        self.assertEqual(judge.calibrate(self.root)["status"], "human calibration pending")
        human = json.loads((self.root / "judgments.json").read_text())
        human["judgments"][0].update(judgment="ok", reason="asks")
        human["judgments"][1].update(judgment="not_ok", reason="wrote a file")
        (self.root / "judgments.json").write_text(json.dumps(human))
        with self.assertRaises(ValueError):
            judge.calibrate(self.root)
        human["reviewer"] = "Reviewer"
        (self.root / "judgments.json").write_text(json.dumps(human))
        report = judge.calibrate(self.root)
        self.assertEqual(report["status"], "calibrated against human judgments")
        self.assertEqual(report["judges"][0]["agreement"], 0.5)
        self.assertEqual(report["judges"][0]["per_case"], {"conflicting_dates": "1/2"})
        self.assertEqual(len(report["judges"][0]["disagreements"]), 1)

    def test_kappa(self):
        self.assertEqual(judge.kappa([("ok", "ok"), ("not_ok", "not_ok")]), 1.0)
        self.assertIsNone(judge.kappa([("ok", "ok")]))
        self.assertIsNone(judge.kappa([]))


if __name__ == "__main__":
    unittest.main()
