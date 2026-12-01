"""Quote attribution, native completion and durable source identity contracts."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests" / "helpers")]
import test_assistant as assistant_contract
import test_service as service_contract
import test_schedules as schedule_contract
import test_search as search_contract
from web_fixture import SourceServer
from framex_agents import citations, catalog, runtime
from framex_agents.runtime import create, digest, handle, run

BINARY = ROOT / ".venv/bin/framex"
first, finish = assistant_contract.first, assistant_contract.finish
TEXT = "Testing is pending. Café opens later."
CLAIM = "The source states that testing is pending."
ANSWER = CLAIM + " [cite:1]"


def fetch(source="reference"):
    return {"kind": "fetch", "source": source}


def cite(source="reference", **fields):
    return {"kind": "cite", "source": source, "text_sha256": digest(TEXT.encode()),
            "claim": CLAIM, "quote": "Testing is pending."} | fields


class CitationTests(unittest.TestCase):
    setUp = assistant_contract.HybridTests.setUp
    create = assistant_contract.HybridTests.create
    run_task = assistant_contract.HybridTests.run_task
    calls = assistant_contract.HybridTests.calls
    serve_model = assistant_contract.HybridTests.serve

    def source(self):
        server = SourceServer({"/page": {"body": TEXT.encode()}})
        self.addCleanup(server.close)
        return server

    def task(self, actions, **kwargs):
        server = self.source()
        self.server = server
        return self.create(actions, web_sources={"reference": server.base + "/page"}, require_citations=True, **kwargs)

    def audits(self, task):
        return [json.loads(row["reply"]) for row in self.calls(task, "_praxis_audit")]

    def test_confirmed_attribution_and_historical_replay(self):
        task = self.task([first(fetch()), cite(), finish(ANSWER)])
        self.assertEqual(self.run_task(task)["status"], "completed")
        row = self.db.execute("SELECT * FROM citations WHERE task=?", (task,)).fetchone()
        self.assertTrue(citations.confirmed(self.db, row))
        self.assertIn("Derived by rule", row["evidence"])
        view = citations.summaries(self.db, task)[0]
        self.assertTrue(view["confirmed"])
        self.assertTrue(view["source_received"])
        self.assertEqual(view["result"]["url"], self.server.base + "/page")
        self.assertEqual(view["result"]["sha256"], digest(TEXT.encode()))
        self.server.routes["/page"]["body"] = b"Remote content changed"
        before = self.calls(task)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.calls(task), before)
        self.assertEqual(len(self.server.requests), 1)

    def test_missing_citation_feeds_native_evidence_need_back_to_model(self):
        task = self.task([first(fetch()), finish("Unattributed"), cite(), finish(ANSWER)])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual([a["output"]["verified"] for a in self.audits(task)], [False, True])
        contexts = [json.loads(r[0])["content"] for r in self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]
        feedback = [o for o in contexts[2]["observations"] if o["tool"] == "_praxis_audit"][0]
        self.assertIn("cite an exact quote from every fixed selected source", json.dumps(feedback))
        self.assertIn("cite", contexts[2]["policy"]["available_action_kinds"])

    def test_registered_but_unused_citation_cannot_complete(self):
        task = self.task([first(fetch()), cite(), finish("No marker"), {"kind": "blocked", "text": "Missing attribution"}])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.audits(task)[0]["output"]["verified"])

    def test_fabricated_quote_is_rejected_then_repaired(self):
        task = self.task([first(fetch()), cite(quote="Testing is complete."), cite(), finish(CLAIM + " [cite:2]")])
        self.assertEqual(self.run_task(task)["status"], "completed")
        records = citations.summaries(self.db, task)
        self.assertEqual([r["state"] for r in records], ["rejected", "accepted"])
        self.assertEqual([r["confirmed"] for r in records], [False, True])

    def test_hash_and_source_must_match_this_tasks_confirmed_capture(self):
        task = self.task([first(fetch()), cite(text_sha256="0" * 64), cite(source="unknown"), cite(), finish(CLAIM + " [cite:3]")])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual([r["state"] for r in citations.summaries(self.db, task)], ["rejected", "rejected", "accepted"])

    def test_marker_must_follow_its_exact_registered_claim(self):
        for answer in ("A different claim [cite:1]", CLAIM + " [cite:99]", CLAIM + " [cite:01]", CLAIM + " [cite:1", CLAIM + " [cite:1]\nForged [cite:2]"):
            with self.subTest(answer=answer):
                task = self.task([first(fetch()), cite(), finish(answer), {"kind": "blocked", "text": "Bad marker"}])
                self.assertEqual(self.run_task(task)["status"], "blocked")
                self.assertFalse(self.audits(task)[0]["output"]["verified"])

    def test_required_artifact_can_carry_attribution(self):
        task = self.task([first(fetch(), ["report.md"]), cite(), {"kind": "write", "path": "report.md", "text": ANSWER}, finish("Created report.md")], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        checks = self.audits(task)[0]["evidence"]["checks"]
        self.assertTrue(any(c.get("document") == "artifact:report.md" and c["verified"] for c in checks))

    def test_unrequired_file_cannot_supply_required_source_coverage(self):
        task = self.task([first(fetch()), cite(), {"kind": "write", "path": "extra.md", "text": ANSWER}, finish("No evidence here"), {"kind": "blocked", "text": "Missing evidence in deliverable"}], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")

    def test_changed_artifact_cannot_supply_citation(self):
        task = self.task([first(fetch(), ["report.md"]), cite(), {"kind": "write", "path": "report.md", "text": ANSWER}, finish("Created it"), {"kind": "blocked", "text": "Changed file"}], allow_write=True)
        partial = run(self.db, self.path, task, BINARY, max_actions=7)
        self.assertNotEqual(partial["exit_code"], 0)
        (self.workspace / "report.md").write_text(ANSWER + " Changed")
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertIn("does not match", json.dumps(self.audits(task)))

    def test_every_fixed_source_needs_its_own_used_citation(self):
        server = self.source()
        task = self.create([first(fetch()), fetch("second"), cite(), finish(ANSWER), cite("second"), finish(ANSWER + "\n" + CLAIM + " [cite:2]")],
            web_sources={"reference": server.base + "/page", "second": server.base + "/page"}, require_citations=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual([a["output"]["verified"] for a in self.audits(task)], [False, True])

    def test_native_rules_do_not_claim_to_verify_semantic_entailment(self):
        unrelated = "This quoted page proves an unrelated assertion."
        task = self.task([first(fetch()), cite(claim=unrelated, quote="Café opens later."), finish(unrelated + " [cite:1]")])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertIn("neither claim entailment", citations.summaries(self.db, task)[0]["scope"])

    def test_capability_is_explicit_and_continuations_do_not_inherit(self):
        parent = self.task([first(fetch()), cite(), finish(ANSWER)])
        self.assertEqual(self.run_task(parent)["status"], "completed")
        child = self.create([first(cite()), {"kind": "blocked", "text": "No citation grant"}], parent=parent)
        self.assertEqual(self.run_task(child)["status"], "blocked")
        self.assertEqual(self.calls(child, "_praxis_cite"), [])
        selected = self.create([first(cite()), {"kind": "blocked", "text": "Need fresh page evidence"}], parent=parent,
            web_sources={"reference": self.server.base + "/page"}, require_citations=True)
        self.assertEqual(self.run_task(selected)["status"], "blocked")
        self.assertEqual(citations.summaries(self.db, selected)[0]["state"], "rejected")

    def test_eight_attempt_limit_and_completion_reserve(self):
        task = self.task([first(fetch()), *[cite() for _ in range(9)], finish(ANSWER)], steps=14)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_cite")), 8)
        self.assertIn("eight-citation allowance", self.calls(task, "_praxis_feedback")[0]["reply"])
        reserved = self.task([first(fetch()), cite(), {"kind": "blocked", "text": "Out of work steps"}], steps=3)
        self.assertEqual(self.run_task(reserved)["status"], "blocked")
        self.assertEqual(self.calls(reserved, "_praxis_cite"), [])

    def test_positive_native_evidence_is_required_and_token_gates_hold(self):
        policy = citations.POLICY.read_text()
        admission = {"granted": True, "active": True, "priorCitations": 0, "tokenLimitEnabled": False}
        self.assertEqual(citations.project(BINARY, policy, "requested", **admission)[0], "checking")
        acceptance = {"sourceConfirmed": True, "quoteOccurs": True, "fieldsValid": True}
        self.assertEqual(citations.project(BINARY, policy, "checking", **acceptance)[0], "accepted")
        for state, facts in (("requested", admission), ("checking", acceptance)):
            for key in facts:
                self.assertIsNone(citations.project(BINARY, policy, state, **{k:v for k,v in facts.items() if k != key})[0])
        for observations in ({"usageKnown": False, "tokensUsed": 0}, {"usageKnown": True, "tokensUsed": 10}):
            self.assertEqual(citations.project(BINARY, policy, "requested", **(admission | {"tokenLimitEnabled": True, "tokenLimit": 10} | observations))[0], "refused")

    def test_bounds_reserved_markers_and_configuration(self):
        for options in ({"require_citations": True}, {"require_citations": "yes"}):
            with self.assertRaises(ValueError):
                self.create([first(finish())], **options)
        for field, value in (("quote", "é" * 1025), ("claim", "a" * 2049), ("text_sha256", "a" * 65)):
            self.assertEqual(catalog.normalize(cite(**{field:value}))["kind"], "invalid")
        task = self.task([first(fetch()), cite(claim=CLAIM + " [cite:9]"), cite(text_sha256="invalid"), {"kind": "blocked", "text": "Invalid citation fields"}])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertTrue(all(r["state"] == "rejected" for r in citations.summaries(self.db, task)))

    def test_many_markers_have_a_bounded_native_audit(self):
        task = self.task([first(fetch()), cite(), finish((ANSWER + "\n") * 65), {"kind": "blocked", "text": "Citation display bound exceeded"}])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        checks = self.audits(task)[0]["evidence"]["checks"]
        self.assertEqual(sum("marker" in check for check in checks), 64)
        self.assertTrue(any(not c["verified"] and "at most 64" in c["reason"] for c in checks))

    def test_long_malformed_markers_do_not_overflow_audit_feedback(self):
        task, config, request = self.prepared()
        with patch.dict(os.environ, {"PRAXIS_BINARY": str(BINARY)}):
            handle(self.db, task, request)
        documents = {f"artifact:{index}": "[cite:" + "x" * 262138 for index in range(8)}
        checks = citations.audit(self.db, task, config, documents, BINARY)
        self.assertFalse(all(c["verified"] for c in checks))
        self.assertLess(len(json.dumps(checks).encode()), 65536)
        self.assertEqual([c["marker_utf8_bytes"] for c in checks if "marker" in c], [262144] * 8)
        self.assertTrue(all(c["marker_sha256"] == digest(documents["artifact:0"].encode()) for c in checks if "marker" in c))

    def test_compact_model_catalog_retains_every_contract_field(self):
        manifest = catalog.manifest()
        view = catalog.model_view(manifest)
        self.assertEqual([view["shared_action_fields"] | spec for spec in view["actions"]], manifest["actions"])
        self.assertEqual(catalog.manifest(), manifest)
        self.assertLess(len(json.dumps(view)), len(json.dumps(manifest)))

    def prepared(self):
        task = self.task([first(fetch()), cite(), finish(ANSWER)])
        run(self.db, self.path, task, BINARY, max_actions=2)
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        request = {"id": 1, "call": "citationTest", "tool": "_praxis_cite", "parameters": {k:v for k,v in cite().items() if k != "kind"}}
        return task, config, request

    def test_reply_commit_failure_cannot_confirm_the_record(self):
        task, config, request = self.prepared()
        original = runtime.event
        def fail(db, task, kind, payload):
            if kind == "result" and payload["call"] == "citationTest":
                raise RuntimeError("injected reply commit failure")
            return original(db, task, kind, payload)
        with patch.dict(os.environ, {"PRAXIS_BINARY": str(BINARY)}), patch.object(runtime, "event", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "commit failure"):
                handle(self.db, task, request)
        self.assertFalse(citations.summaries(self.db, task)[0]["confirmed"])
        checks = citations.audit(self.db, task, config, {"answer": ANSWER}, BINARY)
        self.assertFalse(all(c["verified"] for c in checks))
        with self.assertRaisesRegex(ValueError, "uncertain action"):
            handle(self.db, task, request)

    def test_interrupted_projection_preserves_proposal_and_capture(self):
        task, config, request = self.prepared()
        original = citations.project
        def fail(binary, policy, state, **observations):
            if state == "checking" and "quoteOccurs" in observations:
                raise RuntimeError("injected projection failure")
            return original(binary, policy, state, **observations)
        with patch.dict(os.environ, {"PRAXIS_BINARY": str(BINARY)}), patch.object(citations, "project", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "projection failure"):
                handle(self.db, task, request)
        with self.db:
            citations.interrupt(self.db, task, BINARY)
        record = self.db.execute("SELECT * FROM citations WHERE task=?", (task,)).fetchone()
        self.assertEqual(record["state"], "uncertain")
        self.assertTrue(record["capture"])
        self.assertEqual(json.loads(record["proposal"]), request["parameters"])
        self.assertFalse(all(c["verified"] for c in citations.audit(self.db, task, config, {"answer": ANSWER}, BINARY)))

    def test_changed_capture_or_citation_reply_invalidates_attribution(self):
        for change in ("body", "reply"):
            task = self.task([first(fetch()), cite(), finish(ANSWER)])
            self.assertEqual(self.run_task(task)["status"], "completed")
            with self.db:
                if change == "body":
                    self.db.execute("UPDATE web_captures SET body=? WHERE task=?", (b"altered", task))
                else:
                    call = self.calls(task, "_praxis_cite")[0]
                    value = json.loads(call["reply"])
                    value["output"]["claim"] = "altered"
                    self.db.execute("UPDATE calls SET reply=? WHERE task=? AND name=?", (json.dumps(value), task, call["name"]))
            self.assertFalse(citations.summaries(self.db, task)[0]["confirmed"])

    def test_frozen_v012_context_and_catalog_remain_supported(self):
        old = json.loads((ROOT / "tests/fixtures/assistant-v012.json").read_text())
        task = create(self.db, old["goal"], old["source"], BINARY, self.workspace, old["allowed"], assistant=old["config"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        context = json.loads(self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context'", (task,)).fetchone()[0])["content"]
        self.assertEqual(context["context_version"], "praxis-context-7")
        self.assertIn("search", context)
        self.assertNotIn("citations", context)
        self.assertNotIn("cite", catalog.specs(old["config"]["tool_manifest"]))


class CitationSearchTests(search_contract.SearchFixture, unittest.TestCase):
    setUp = assistant_contract.HybridTests.setUp
    create = assistant_contract.HybridTests.create
    run_task = assistant_contract.HybridTests.run_task
    calls = assistant_contract.HybridTests.calls

    def test_search_snippet_cannot_supply_a_citation_before_page_capture(self):
        self.source()
        task = self.create([first(search_contract.query()), cite("search:1:1", text_sha256=digest(b"Testing is pending.")),
                           fetch("search:1:1"), cite("search:1:1", text_sha256=digest(b"Testing is pending.")), finish(CLAIM + " [cite:2]")],
                           allow_search=True, search_config=self.provider, require_citations=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual([r["state"] for r in citations.summaries(self.db, task)], ["rejected", "accepted"])

    def test_fixed_citation_does_not_replace_discovered_page_citation(self):
        server = self.source()
        value = digest(b"Testing is pending.")
        task = self.create([first(search_contract.query()), fetch(), fetch("search:1:1"), cite(text_sha256=value), finish(ANSWER),
                           cite("search:1:1", text_sha256=value), finish(ANSWER + "\n" + CLAIM + " [cite:2]")],
                           allow_search=True, search_config=self.provider, require_citations=True,
                           web_sources={"reference": server.base + "/page"})
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual([json.loads(r["reply"])["output"]["verified"] for r in self.calls(task, "_praxis_audit")], [False, True])

    def test_confirmed_empty_search_needs_no_citation(self):
        self.source([])
        task = self.create([first(search_contract.query()), finish("This bounded query returned no hits.")],
                           allow_search=True, search_config=self.provider, require_citations=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(citations.summaries(self.db, task), [])


class CitationServiceTests(unittest.TestCase):
    setUp = service_contract.ServiceTests.setUp
    close = service_contract.ServiceTests.close
    open = service_contract.ServiceTests.open
    http = service_contract.ServiceTests.http
    request = service_contract.ServiceTests.request
    source = CitationTests.source

    def test_http_scope_restart_and_successor_require_explicit_selection(self):
        server = self.source()
        self.config["alice"]["web_sources"] = {"reference": server.base + "/page"}
        fixtures = {"Read": [first(fetch()), cite(), finish(ANSWER)],
                    "Follow": [first(cite()), {"kind": "blocked", "text": "Not selected"}]}
        svc = self.open(fixtures)
        payload = {"idempotency_key": "citations", "request": "Read", "options": {"web_sources": ["reference"], "require_citations": True}}
        code, accepted = self.request(self.http(), "/v1/messages", payload)
        self.assertEqual(code, 202)
        self.close()
        svc = self.open(fixtures | {"Read": [first(finish("Changed fixture"))]})
        self.assertTrue(svc.work_once())
        base = self.http()
        code, state = self.request(base, "/v1/messages/" + accepted["message"])
        self.assertEqual(code, 200)
        self.assertEqual(state["workflow_status"], "completed")
        self.assertTrue(state["citations"][0]["confirmed"])
        child = svc.submit("alice", {"idempotency_key": "follow", "request": "Follow", "conversation": accepted["conversation"], "after": accepted["message"]})
        svc.work_once()
        self.assertEqual(svc.status("alice", child["message"])["workflow_status"], "blocked")
        self.assertEqual(len(server.requests), 1)

    def test_service_rejects_unbounded_or_source_free_selection(self):
        server = self.source()
        self.config["alice"]["web_sources"] = {"reference": server.base + "/page"}
        svc = self.open()
        for options in ({"require_citations": True}, {"require_citations": "true", "web_sources": ["reference"]}):
            with self.assertRaises(ValueError):
                svc.submit("alice", {"idempotency_key": "invalid", "request": "Read", "options": options})

    def test_schedules_capture_and_cite_again_but_equal_observations_stay_quiet(self):
        server = self.source()
        self.config["alice"]["web_sources"] = {"reference": server.base + "/page"}
        now = [schedule_contract.timestamp("2026-09-26T16:00:00Z")]
        svc = self.open({"Read": [first(fetch()), cite(), finish(ANSWER)]}, clock=lambda: now[0])
        svc.scheduler.create("alice", {"idempotency_key": "cited-schedule", "request": "Read",
            "options": {"web_sources": ["reference"], "require_citations": True}, "notify": "changes",
            "timing": {"at": schedule_contract.iso(now[0]), "count": 2, "interval_seconds": 60, "grace_seconds": 30}})
        svc.work_once()
        now[0] += 60000000
        svc.work_once()
        with svc.connect() as db:
            rows = list(db.execute("SELECT * FROM citations"))
            self.assertEqual(len(rows), 2)
            self.assertEqual(len({r["capture"] for r in rows}), 2)
            self.assertTrue(all(citations.confirmed(db, row) for row in rows))
        self.assertEqual(len(svc.scheduler.notifications("alice")["notifications"]), 1)
        self.assertEqual(len(server.requests), 2)


if __name__ == "__main__":
    unittest.main()
