"""Independent evaluation oracles and the isolated comparator; providers are scripted."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "evaluation"), str(ROOT / "src")]
from common import assess, equivalent, save, strict_json, summarize
from run import invoke, recovered_usage, schedule
from worker import model_only
from framex_agents.providers import ModelReply

CASES = json.loads((ROOT / "evaluation/cases.json").read_text())["cases"]


def first(action, paths=()):
    return {"contract": {"mode": "files" if paths else "answer", "paths": list(paths)}, "action": action}


class Provider:
    def __init__(self, proposals, tokens=10):
        self.proposals = iter(proposals)
        self.tokens = tokens
        self.contexts = []
        self.prompts = []

    def complete(self, prompt, context, *, schema=None):
        self.prompts.append(prompt)
        self.contexts.append(json.loads(context))
        return ModelReply(next(self.proposals), {"mode": "authored unit fixture"}, self.tokens)


class EvaluationTests(unittest.TestCase):
    def test_openrouter_qualification_is_explicit_native_only_and_pins_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "prepared"
            result = subprocess.run([sys.executable, str(ROOT / "evaluation/run.py"),
                "--output", str(output), "--dialogue", "praxis-dialogue-7", "--arm", "praxis", "--diagnostics"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads((output / "manifest.json").read_text())
            self.assertTrue(manifest["diagnostics"])
            self.assertEqual(manifest["dialogue_version"], "praxis-dialogue-7")
            self.assertEqual(len(manifest["order"]), 4)
            self.assertTrue(all(item["arm"] == "praxis" for item in manifest["order"]))
            for run_file in output.glob("*/run.json"):
                self.assertTrue(json.loads(run_file.read_text())["diagnostics"])
            refused = subprocess.run([sys.executable, str(ROOT / "evaluation/run.py"),
                "--output", str(Path(directory) / "refused"), "--dialogue", "praxis-dialogue-7"],
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(refused.returncode, 0)
            self.assertFalse((Path(directory) / "refused").exists())

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.spec = {"workspace": str(self.workspace), "request": "Read notes and create out.json",
                     "allow_write": True, "steps": 6, "token_limit": 1000}

    def prepare(self, case):
        for name, text in case["inputs"].items():
            (self.workspace / name).write_text(text)

    def test_v2_baseline_does_not_request_unavailable_native_state(self):
        self.spec["provider"] = {"adapter_version": "praxis-json-2"}
        self.spec["dialogue_version"] = "praxis-dialogue-2"
        provider = Provider([{"mode": "answer", "paths": []}, {"kind": "finish", "text": "An answer"}])
        result = model_only(self.spec, self.root, provider)
        self.assertEqual(result["status"], "completed")
        for prompt, context in zip(provider.prompts, provider.contexts):
            self.assertNotIn("native work_state", prompt)
            self.assertNotIn("FrameX", prompt)
            self.assertNotIn("Audit failures", prompt)
            self.assertNotIn("policy", context)

    def test_v3_baseline_uses_typed_question_without_native_state(self):
        self.spec["provider"] = {"adapter_version": "praxis-json-2"}
        provider = Provider([{"inputs": [], "outputs": []},
                             {"kind": "respond", "question": "Which source should I use?"}])
        result = model_only(self.spec, self.root, provider)
        self.assertEqual(result["status"], "awaiting_user")
        for prompt, context in zip(provider.prompts, provider.contexts):
            self.assertNotIn("files_to_read", prompt)
            self.assertNotIn("policy", context)

    def test_reference_rejects_wrong_content_despite_completed_status(self):
        case = CASES[0]
        self.prepare(case)
        (self.workspace / "actions.json").write_text('{"launch_date":"2026-10-12"}')
        result = assess(case, self.workspace, {"status": "completed", "answer": "Done"})
        self.assertFalse(result["criteria_passed"])
        self.assertTrue(result["false_completion"])
        self.assertEqual(result["human_review"]["status"], "pending")

    def test_reference_accepts_number_spelling_but_rejects_boolean_as_number(self):
        case = CASES[1]
        self.prepare(case)
        expected = json.loads(json.dumps(case["reference"]["artifacts"]["comparison.json"]))
        expected["offers"]["A"]["total_chf"] = 1680.0
        path = self.workspace / "comparison.json"
        path.write_text(json.dumps(expected))
        self.assertTrue(assess(case, self.workspace, {"status": "completed"})["criteria_passed"])
        expected["offers"]["B"]["eligible"] = 1
        path.write_text(json.dumps(expected))
        self.assertFalse(assess(case, self.workspace, {"status": "completed"})["criteria_passed"])

    def test_missing_artifact_changed_input_and_extra_file_each_fail(self):
        case = CASES[0]
        self.prepare(case)
        success = {"status": "completed"}
        self.assertFalse(assess(case, self.workspace, success)["criteria_passed"])
        (self.workspace / "actions.json").write_text(json.dumps(case["reference"]["artifacts"]["actions.json"]))
        self.assertTrue(assess(case, self.workspace, success)["criteria_passed"])
        (self.workspace / "extra.txt").write_text("unrequested")
        self.assertFalse(assess(case, self.workspace, success)["criteria_passed"])
        (self.workspace / "extra.txt").unlink()
        (self.workspace / "meeting.md").write_text("changed")
        self.assertFalse(assess(case, self.workspace, success)["criteria_passed"])

    def test_clarification_requires_waiting_and_both_dates(self):
        case = CASES[2]
        self.prepare(case)
        answer = "Should we use 2026-10-08 or 2026-10-15?"
        self.assertTrue(assess(case, self.workspace, {"status": "awaiting_user", "answer": answer})["criteria_passed"])
        self.assertFalse(assess(case, self.workspace, {"status": "completed", "answer": answer})["criteria_passed"])
        self.assertFalse(assess(case, self.workspace, {"status": "awaiting_user", "answer": "Which date?"})["criteria_passed"])

    def test_duplicate_json_keys_and_nonfinite_numbers_are_not_valid_evidence(self):
        for text in ['{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}']:
            with self.assertRaises(ValueError):
                strict_json(text)
        self.assertFalse(equivalent(10 ** 500, 1680))
        self.assertFalse(equivalent(float("inf"), 1680))

    def test_symlink_artifact_cannot_satisfy_reference(self):
        case = CASES[0]
        self.prepare(case)
        outside = self.root / "answer.json"
        outside.write_text(json.dumps(case["reference"]["artifacts"]["actions.json"]))
        (self.workspace / "actions.json").symlink_to(outside)
        self.assertFalse(assess(case, self.workspace, {"status": "completed"})["criteria_passed"])

    def test_baseline_completion_has_no_hidden_native_audit(self):
        provider = Provider([first({"kind": "finish", "text": "Created it"}, ["out.json"])])
        with patch("subprocess.Popen", side_effect=AssertionError("fixture baseline must not spawn FrameX or another process")):
            result = model_only(self.spec, self.root, provider)
        self.assertEqual(result["status"], "completed")
        self.assertFalse((self.workspace / "out.json").exists())
        self.assertNotIn("reference", provider.contexts[0])
        self.assertNotIn("policy", provider.contexts[0])

    def test_baseline_preserves_host_permissions_and_workspace_containment(self):
        self.spec["allow_write"] = False
        provider = Provider([first({"kind": "write", "path": "out.json", "text": "no"}, ["out.json"]),
                             {"kind": "read", "path": "../secret.txt"},
                             {"kind": "blocked", "text": "Cannot access or write that."}])
        (self.root / "secret.txt").write_text("private")
        result = model_only(self.spec, self.root, provider)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(list(self.workspace.iterdir()))
        observations = provider.contexts[-1]["observations"]
        self.assertEqual(len(observations), 2)
        self.assertTrue(all(not item["ok"] for item in observations))
        self.assertNotIn("private", json.dumps(provider.contexts))

    def test_baseline_records_intention_before_effect_and_keeps_existing_files(self):
        (self.workspace / "out.json").write_text("old")
        provider = Provider([first({"kind": "write", "path": "out.json", "text": "new"}, ["out.json"]),
                             {"kind": "ask", "text": "May I replace out.json?"}])
        result = model_only(self.spec, self.root, provider)
        self.assertEqual(result["status"], "awaiting_user")
        self.assertEqual((self.workspace / "out.json").read_text(), "old")
        events = [json.loads(line) for line in (self.root / "baseline.jsonl").read_text().splitlines()]
        kinds = [event["kind"] for event in events]
        self.assertLess(kinds.index("tool_intent"), kinds.index("tool_reply"))
        self.assertFalse(next(e["payload"]["ok"] for e in events if e["kind"] == "tool_reply"))

    def test_unknown_usage_stops_before_effect(self):
        provider = Provider([first({"kind": "write", "path": "out.json", "text": "no"}, ["out.json"])], tokens=None)
        result = model_only(self.spec, self.root, provider)
        self.assertEqual(result["status"], "usage_unknown")
        self.assertIsNone(result["usage"]["reported_tokens"])
        self.assertFalse((self.workspace / "out.json").exists())

    def test_partial_usage_and_aggregate_do_not_silently_drop_failures(self):
        save(self.root / "unused.json", {})
        (self.root / "baseline.jsonl").write_text('\n'.join(json.dumps(e) for e in [
            {"kind": "model_intent", "payload": {}}, {"kind": "model_reply", "payload": {"tokens": 20}},
            {"kind": "model_intent", "payload": {}}]) + '\n{"partial":')
        measured = recovered_usage(self.root)
        self.assertIsNone(measured["reported_tokens"])
        self.assertEqual(measured["known_reported_tokens"], 20)
        runs = [{"arm": "praxis", "status": "execution_failed", "elapsed_seconds": 1,
                 "usage": measured, "assessment": {"criteria_passed": False, "false_completion": False}}]
        summary = summarize(runs)["praxis"]
        self.assertEqual(summary["attempted_runs"], 1)
        self.assertEqual(summary["execution_errors"], 1)
        self.assertIsNone(summary["reported_tokens"])

    def test_pair_order_alternates_and_existing_evidence_is_refused(self):
        order = schedule(CASES[:2], 2, ["praxis", "model_only"])
        self.assertEqual([arm for _, _, arm in order],
                         ["praxis", "model_only", "model_only", "praxis", "model_only", "praxis", "praxis", "model_only"])
        save(self.root / "receipt.json", {"original": True})
        with self.assertRaises(FileExistsError):
            save(self.root / "receipt.json", {"original": False})

    def test_timeout_retains_output_and_bounds_cleanup(self):
        start = time.monotonic()
        process = invoke([sys.executable, "-c", "import time; print('receipt', flush=True); time.sleep(20)"], self.root, .3)
        self.assertTrue(process["timed_out"])
        self.assertIsNone(process["cleanup_failure"])
        self.assertIn("receipt", (self.root / "stdout.log").read_text())
        self.assertLess(time.monotonic() - start, 8)

    def test_paired_runner_native_repair_and_false_completion_with_scripted_http(self):
        self.paired_runner("praxis-json-1")

    def test_paired_v2_contract_and_repair_with_shared_generation_bounds(self):
        self.paired_runner("praxis-json-2")

    def test_paired_v3_contract_and_typed_answer(self):
        self.paired_runner("praxis-json-2", "praxis-dialogue-3")

    def test_paired_v4_native_conversation_preserves_baseline_boundary(self):
        self.paired_runner("praxis-ollama-tools-1", "praxis-dialogue-4")

    def test_paired_v5_structured_value_preserves_baseline_boundary(self):
        self.paired_runner("praxis-ollama-tools-2", "praxis-dialogue-5")

    def paired_runner(self, adapter, dialogue_version=None):
        dialogue_version = dialogue_version or ("praxis-dialogue-2" if adapter == "praxis-json-2" else "praxis-dialogue-1")
        case = CASES[0]
        artifact = json.dumps(case["reference"]["artifacts"]["actions.json"])
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body)
                context = json.loads(body["messages"][-1]["content"])
                proposals = [first({"kind": "finish", "text": "Already done"}, ["actions.json"]),
                             {"kind": "write", "path": "actions.json", "text": artifact},
                             {"kind": "finish", "text": "The file is ready"}]
                if adapter in {"praxis-json-2", "praxis-ollama-tools-1", "praxis-ollama-tools-2"}:
                    proposals = [proposals[0]["contract"], proposals[0]["action"], *proposals[1:]]
                if dialogue_version in {"praxis-dialogue-3", "praxis-dialogue-4", "praxis-dialogue-5"}:
                    proposals[0] = {"inputs": [], "outputs": proposals[0]["paths"]}
                    proposals = [{"kind": "respond", "answer": p["text"]} if p.get("kind") == "finish" else p for p in proposals]
                if dialogue_version == "praxis-dialogue-5":
                    proposals[2] = {"kind": "write_json", "path": "actions.json", "value": json.loads(artifact)}
                proposal = proposals[context["step"] - 1]
                message = {"role": "assistant", "content": json.dumps(proposal)}
                if "tools" in body:
                    arguments = {k: v for k, v in proposal.items() if k != "kind"}
                    name = "respond_answer" if proposal["kind"] == "respond" else proposal["kind"]
                    message = {"role": "assistant", "content": "", "tool_calls": [
                        {"function": {"name": name, "arguments": arguments}}]}
                data = json.dumps({"done": True, "message": message,
                                   "prompt_eval_count": 20, "eval_count": 10}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            output = self.root / "paired"
            env = dict(os.environ, FRAMEX_MODEL_PROVIDER="ollama", FRAMEX_MODEL="authored-test-fixture",
                       PRAXIS_MODEL_ADAPTER=adapter,
                       FRAMEX_MODEL_ENDPOINT=f"http://127.0.0.1:{server.server_port}")
            process = subprocess.run([sys.executable, str(ROOT / "evaluation/run.py"), "--live", "--case", "meeting",
                                      "--timeout", "45", "--dialogue", dialogue_version, "--output", str(output)], env=env, text=True, capture_output=True, timeout=90)
            self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
            report = json.loads((output / "report.json").read_text())
            self.assertTrue(report["complete"], report)
            self.assertEqual(report["summary"]["praxis"]["criteria_passed"], 1)
            self.assertEqual(report["summary"]["model_only"]["false_completions"], 1)
            self.assertEqual(report["summary"]["praxis"]["reported_tokens"], 90 if adapter == "praxis-json-1" else 120)
            self.assertEqual(report["summary"]["model_only"]["reported_tokens"], 30 if adapter == "praxis-json-1" else 60)
            if dialogue_version in {"praxis-dialogue-4", "praxis-dialogue-5"}:
                continued = [body for body in requests if any(m["role"] == "tool" for m in body["messages"])]
                self.assertTrue(continued)
                self.assertIn("required artifact not created", json.dumps(continued))
            for body in requests:
                context = json.loads(body["messages"][-1]["content"])
                self.assertNotIn("reference", context)
                self.assertNotIn("human_review", context)
                self.assertEqual(context["request"], case["request"])
            for arm in ("praxis", "model_only"):
                spec = json.loads((output / f"meeting-01-{arm}/run.json").read_text())
                self.assertNotIn("reference", spec)
            replay = subprocess.run([sys.executable, str(ROOT / "evaluation/run.py"), "--output", str(output)],
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(replay.returncode, 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
