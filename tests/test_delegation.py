"""Bounded advisory delegation: native gates, evidence scope, usage and interruption."""
import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as assistant_contract
import test_service as service_contract
from framex_agents import delegation
from framex_agents.assistant import create_assistant, normalize
from framex_agents.runtime import create, encode, handle, run
from framex_agents.service import Service

BINARY = ROOT / ".venv/bin/framex"
first, finish = assistant_contract.first, assistant_contract.finish


def delegate(path="notes.txt", question="What evidence is still missing?"):
    return {"kind": "delegate", "path": path, "question": question}


def review(quote="Original research notes", answer="The notes do not establish that testing finished."):
    return {"answer": answer, "quote": quote}


def proposals(last=None):
    return [first({"kind": "read", "path": "notes.txt"}), delegate(), last or finish("The review is advisory.")]


class DelegationTests(unittest.TestCase):
    setUp = assistant_contract.HybridTests.setUp
    create = assistant_contract.HybridTests.create
    run_task = assistant_contract.HybridTests.run_task
    calls = assistant_contract.HybridTests.calls
    serve = assistant_contract.HybridTests.serve

    def children(self, task):
        return [dict(r) for r in self.db.execute("SELECT * FROM delegation_children WHERE task=? ORDER BY rowid", (task,))]

    def test_read_delegate_create_audit_and_historical_replay(self):
        actions = [first({"kind": "read", "path": "notes.txt"}, ["report.txt"]), delegate(),
                   {"kind": "write", "path": "report.txt", "text": "A reviewed draft; testing remains unproven."}, finish()]
        task = self.create(actions, allow_write=True, allow_delegation=True, review_fixture=[review()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        child = self.children(task)[0]
        self.assertEqual(child["state"], "reviewed")
        context = json.loads(child["context"])
        self.assertEqual(context["capabilities"], [])
        self.assertEqual(context["source"]["text"], "Original research notes")
        self.assertEqual(json.loads(child["result"])["sha256"], context["source"]["sha256"])
        self.assertEqual([r[0] for r in self.db.execute("SELECT kind FROM delegation_events ORDER BY seq")], ["running", "reviewed"])
        proof = self.db.execute("SELECT payload FROM delegation_events WHERE kind='reviewed'").fetchone()[0]
        self.assertIn("Derived by rule", proof)
        audit = json.loads(self.calls(task, "_praxis_audit")[0]["reply"])
        self.assertTrue(next(c for c in audit["evidence"]["checks"] if c.get("child"))["verified"])
        before = self.calls(task)
        mtime = (self.workspace / "report.txt").stat().st_mtime_ns
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.children(task), [child])
        self.assertEqual(before, self.calls(task))
        self.assertEqual(mtime, (self.workspace / "report.txt").stat().st_mtime_ns)

    def test_catalog_discovery_does_not_grant_delegation(self):
        task = self.create(proposals({"kind": "blocked", "text": "No review permission."}))
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(self.children(task), [])
        self.assertEqual(self.calls(task, "_praxis_delegate"), [])
        self.assertIn("not granted", self.calls(task, "_praxis_feedback")[0]["reply"])

    def test_missing_evidence_is_native_feedback_then_read_and_review(self):
        task = self.create([first(delegate()), {"kind": "read", "path": "notes.txt"}, delegate(), finish()],
                           allow_delegation=True, review_fixture=[review()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.children(task)), 1)
        self.assertIn("Read the selected file", self.calls(task, "_praxis_feedback")[0]["reply"])
        order = [json.loads(row["request"])["tool"] for row in self.calls(task)]
        self.assertLess(order.index("_praxis_read"), order.index("_praxis_delegate"))

    def test_two_review_limit_and_native_availability(self):
        task = self.create([*proposals()[:2], delegate(), delegate("never-read.txt"), finish()],
                           allow_delegation=True, review_fixture=[review(), review()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.children(task)), 2)
        self.assertEqual(len(self.calls(task, "_praxis_delegate")), 2)
        self.assertIn("two-review allowance", self.calls(task, "_praxis_feedback")[0]["reply"])
        contexts = [json.loads(r[0])["content"] for r in self.db.execute("SELECT payload FROM events WHERE kind='model_context' ORDER BY seq")]
        self.assertIn("delegate", contexts[0]["policy"]["available_action_kinds"])
        self.assertNotIn("delegate", contexts[3]["policy"]["available_action_kinds"])
        self.assertEqual(contexts[3]["delegation"]["remaining"], 0)

    def test_completion_reserve_refuses_review(self):
        task = self.create(proposals(), steps=3, allow_delegation=True, review_fixture=[review()])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.children(task), [])
        self.assertIn("Completion reserve", self.calls(task, "_praxis_feedback")[0]["reply"])

    def test_reviewer_success_prose_does_not_satisfy_parent_artifact_contract(self):
        task = self.create([first({"kind": "read", "path": "notes.txt"}, ["report.txt"]), delegate(), finish("The reviewer did it"),
                            {"kind": "blocked", "text": "The report has not been created."}],
                           allow_delegation=True, review_fixture=[review(answer="I created report.txt successfully.")])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(self.children(task)[0]["state"], "reviewed")
        self.assertFalse((self.workspace / "report.txt").exists())
        audit = json.loads(self.calls(task, "_praxis_audit")[0]["reply"])
        self.assertFalse(audit["output"]["verified"])

    def test_unmatched_quote_and_tool_shaped_response_are_advice_failures(self):
        for response in (review("unobserved quotation", "UNSUPPORTED ADVICE"), {"kind": "write", "path": "escape.txt", "text": "No"},
                         review() | {"permissions": ["workspace.create"]}):
            with self.subTest(response=response):
                task = self.create(proposals(), allow_delegation=True, review_fixture=[response])
                self.assertEqual(self.run_task(task)["status"], "completed")
                child = self.children(task)[0]
                self.assertEqual(child["state"], "invalid")
                self.assertEqual(json.loads(child["result"])["answer"], "")
                self.assertEqual(json.loads(child["response"])["proposal"], response)
                context = json.loads(self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq DESC LIMIT 1", (task,)).fetchone()[0])["content"]
                result = next(o for o in context["observations"] if o["tool"] == "_praxis_delegate")
                self.assertIn("not truth", result["epistemic_status"])
                self.assertEqual(result["reply"]["output"]["answer"], "")
        self.assertFalse((self.workspace / "escape.txt").exists())

    def test_large_source_is_refused_before_model_call_without_discarding_read(self):
        (self.workspace / "notes.txt").write_text("x" * 70000)
        task = self.create(proposals(), allow_delegation=True, review_fixture=[review("x")])
        self.assertEqual(self.run_task(task)["status"], "completed")
        child = self.children(task)[0]
        self.assertEqual(child["state"], "refused")
        self.assertIsNone(child["response"])
        self.assertEqual(child["usage_tokens"], 0)
        self.assertIn("omitted", json.loads(child["context"]))
        self.assertEqual(len(json.loads(self.calls(task, "_praxis_read")[0]["reply"])["output"]["text"]), 70000)

    def test_review_uses_pinned_observation_and_does_not_reread_changed_file(self):
        task = self.create(proposals(), allow_delegation=True, review_fixture=[review()])
        self.assertNotEqual(run(self.db, self.path, task, BINARY, max_actions=2)["exit_code"], 0)
        (self.workspace / "notes.txt").write_text("Changed after the observed read")
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(json.loads(self.children(task)[0]["context"])["source"]["text"], "Original research notes")
        self.assertEqual(len(self.calls(task, "_praxis_read")), 1)

    def test_continuation_selects_its_permission_again(self):
        parent = self.create([first({"kind": "ask", "text": "Which concern?"})], allow_delegation=True)
        self.assertEqual(self.run_task(parent)["status"], "awaiting_user")
        successor = self.create(proposals({"kind": "blocked", "text": "No delegation grant."}), parent=parent)
        self.assertEqual(self.run_task(successor)["status"], "blocked")
        self.assertEqual(self.children(successor), [])

    def test_child_response_is_retained_if_native_finalization_fails(self):
        task = self.create(proposals(), allow_delegation=True, review_fixture=[review()])
        run(self.db, self.path, task, BINARY, max_actions=2)
        request = {"id": "test", "call": "manualReview", "tool": "_praxis_delegate", "parameters": {"path": "notes.txt", "question": "What is known?"}}
        original = delegation.project
        def failure(*args, **kwargs):
            if kwargs.get("responseReceived"):
                raise RuntimeError("injected result projection failure")
            return original(*args, **kwargs)
        with patch.dict(os.environ, {"PRAXIS_BINARY": str(BINARY)}), patch.object(delegation, "project", failure), self.assertRaises(RuntimeError):
            handle(self.db, task, request)
        child = self.children(task)[0]
        self.assertEqual(child["state"], "running")
        self.assertIsNotNone(child["response"])
        with self.db:
            delegation.interrupt(self.db, task, BINARY)
        with self.assertRaisesRegex(ValueError, "uncertain"):
            handle(self.db, task, request)
        self.assertEqual(self.children(task)[0]["state"], "uncertain")
        self.assertFalse(delegation.audit(self.db, task, BINARY)[0]["verified"])
        self.assertEqual(len(self.children(task)), 1)

    def test_incomplete_native_admission_is_unknown(self):
        facts = dict(granted=True, parentActive=True, sourceKnown=True, contextFits=True,
                     priorChildren=0, tokenLimitEnabled=False)
        for missing in facts:
            with self.subTest(missing=missing):
                selected = {key: value for key, value in facts.items() if key != missing}
                self.assertIsNone(delegation.project(BINARY, delegation.POLICY.read_text(), "requested", **selected)[0])
        self.assertEqual(delegation.project(BINARY, delegation.POLICY.read_text(), "requested", **facts)[0], "running")

    def test_shape_and_fixture_permissions_are_bounded(self):
        self.assertEqual(normalize(delegate(question="x" * 2001))["kind"], "invalid")
        self.assertEqual(normalize(delegate() | {"tools": ["shell"]})["kind"], "invalid")
        for options in ({"allow_delegation": "yes"}, {"review_fixture": [review()]},
                        {"allow_delegation": True, "review_fixture": [review()] * 3}):
            with self.assertRaises(ValueError):
                self.create(proposals(), **options)

    def test_existing_v08_manifest_context_and_task_remain_replayable(self):
        legacy = json.loads((ROOT / "tests/fixtures/assistant-v08.json").read_text())
        task = create(self.db, "Answer briefly", legacy["source"], BINARY, self.workspace, legacy["allowed"], assistant=legacy["config"])
        self.assertEqual(self.run_task(task)["answer"], "Legacy 0.8 answer")
        self.assertEqual(self.run_task(task)["answer"], "Legacy 0.8 answer")
        self.assertEqual(self.children(task), [])
        context = json.loads(self.db.execute("SELECT payload FROM events WHERE kind='model_context'").fetchone()[0])["content"]
        self.assertEqual(context["context_version"], "praxis-context-3")
        self.assertNotIn("delegation", context)

    def test_real_http_child_context_is_scoped_and_usage_is_combined_once(self):
        received = self.serve([*proposals()[:2], review(), finish()], provider_metadata={"test": "original-provider-evidence"})
        task = create_assistant(self.db, "PARENT_PRIVATE_REQUEST", BINARY, self.workspace, allow_delegation=True,
                                history=[{"role": "user", "text": "OTHER_CONVERSATION_SECRET"}], token_limit=100)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(received), 4)
        child_context = json.loads(received[2]["messages"][1]["content"])
        self.assertEqual(set(child_context), {"version", "question", "source", "capabilities", "scope"})
        self.assertNotIn("PARENT_PRIVATE_REQUEST", json.dumps(child_context))
        self.assertNotIn("OTHER_CONVERSATION_SECRET", json.dumps(child_context))
        self.assertEqual(child_context["capabilities"], [])
        output = json.loads(self.calls(task, "_praxis_plan")[-1]["reply"])["output"]
        self.assertEqual(output["tokensUsed"], 40)
        child = self.children(task)[0]
        self.assertEqual(child["usage_tokens"], 10)
        self.assertEqual(json.loads(child["response"])["diagnostic"], {"test": "original-provider-evidence"})
        self.assertEqual(json.loads(received[-1]["messages"][1]["content"])["delegation"]["reported_tokens_including_reviews"], 30)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(received), 4)

    def test_child_usage_stops_parent_before_another_model_call(self):
        received = self.serve([*proposals()[:2], review(), finish()])
        task = self.create(None, allow_delegation=True, token_limit=30)
        self.assertEqual(self.run_task(task)["status"], "token_budget_exhausted")
        self.assertEqual(len(received), 3)
        self.assertEqual(self.calls(task, "_praxis_audit"), [])
        self.assertEqual(self.children(task)[0]["state"], "reviewed")

    def test_unknown_child_usage_stops_a_limited_parent_without_counting_zero(self):
        known = lambda payload: json.loads(payload["messages"][1]["content"]).get("version") != "praxis-review-1"
        received = self.serve([*proposals()[:2], review(), finish()], usage=known)
        task = self.create(None, allow_delegation=True, token_limit=100)
        self.assertEqual(self.run_task(task)["status"], "usage_unknown")
        self.assertEqual(len(received), 3)
        child = self.children(task)[0]
        self.assertIsNone(child["usage_tokens"])
        self.assertFalse(json.loads(child["result"])["usageKnown"])
        self.assertEqual(json.loads(child["result"])["tokensUsed"], 20)

    def test_unlimited_parent_retains_unknown_child_usage_in_its_next_context(self):
        known = lambda payload: json.loads(payload["messages"][1]["content"]).get("version") != "praxis-review-1"
        received = self.serve([*proposals()[:2], review(), finish()], usage=known)
        task = self.create(None, allow_delegation=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        context = json.loads(received[-1]["messages"][1]["content"])
        self.assertFalse(context["delegation"]["reported_usage_known"])
        self.assertEqual(len(received), 4)
        result = json.loads(self.calls(task, "_praxis_plan")[-1]["reply"])["output"]
        self.assertFalse(result["usageKnown"])
        self.assertEqual(result["tokensUsed"], 30)


class DelegationServiceTests(unittest.TestCase):
    setUp = service_contract.ServiceTests.setUp
    close = service_contract.ServiceTests.close
    http = service_contract.ServiceTests.http
    request = service_contract.ServiceTests.request
    serve_model = assistant_contract.HybridTests.serve

    def open(self, *, live=False, fixture_answer="ORIGINAL"):
        self.service = Service(self.path, BINARY, self.config,
            fixtures=None if live else {"Hello": proposals()},
            review_fixtures=None if live else {"Hello": [review("Known source", fixture_answer)]})
        return self.service

    def test_service_scope_frozen_review_fixture_and_permission_not_inherited(self):
        self.config["alice"]["allow_delegation"] = True
        svc = self.open()
        body = {"idempotency_key": "first", "request": "Hello", "options": {"allow_delegation": True}}
        accepted = svc.submit("alice", body)
        self.close()
        svc = self.open(fixture_answer="CHANGED")
        self.assertTrue(svc.work_once())
        state = svc.status("alice", accepted["message"])
        self.assertEqual(state["workflow_status"], "completed")
        self.assertEqual(state["delegations"][0]["result"]["answer"], "ORIGINAL")
        base = self.http()
        successor = svc.submit("alice", {"idempotency_key": "second", "request": "Hello", "conversation": accepted["conversation"], "after": accepted["message"]})
        svc.work_once()
        self.assertEqual(svc.status("alice", successor["message"])["delegations"], [])

    def test_http_stop_during_review_keeps_uncertainty_and_no_later_file_effect(self):
        self.config["alice"]["allow_delegation"] = True
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def block_review(payload):
            if json.loads(payload["messages"][1]["content"]).get("version") == "praxis-review-1":
                entered.set()
                release.wait(5)
        received = self.serve_model([*proposals()[:2], review("Known source"),
                                    {"kind": "write", "path": "after-stop.txt", "text": "No"}], on_request=block_review)
        svc = self.open(live=True)
        accepted = svc.submit("alice", {"idempotency_key": "stop", "request": "Hello", "options": {"allow_delegation": True, "allow_write": True}})
        base = self.http()
        svc.start()
        self.assertTrue(entered.wait(5))
        self.assertEqual(self.request(base, "/v1/messages/" + accepted["message"] + "/stop", {})[0], 200)
        state = service_contract.wait_for(lambda: (r if (r := svc.status("alice", accepted["message"]))["execution_status"] == "needs_resolution" else None))
        release.set()
        self.assertEqual(state["delegations"][0]["state"], "uncertain")
        self.assertEqual(state["uncertain_calls"][0]["tool"], "_praxis_delegate")
        self.assertFalse((self.workspace / "after-stop.txt").exists())
        self.assertEqual(len(received), 3)
        self.close()
        svc = self.open(live=True)
        self.assertFalse(svc.work_once())
        self.assertEqual(svc.status("alice", accepted["message"])["delegations"][0]["state"], "uncertain")
        self.assertEqual(len(received), 3)


if __name__ == "__main__":
    unittest.main()
