"""Native draft/approval/execution against an isolated HTTP service with real effects."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch
import test_assistant as old
import test_service as service_support
from framex_agents import mcp, mcp_write
from framex_agents.assistant import create_assistant
from framex_agents.runtime import handle
from framex_agents.service import Conflict, NotFound
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402
_sys.path.insert(0, str(_Path(__file__).resolve().parent / "helpers"))  # fake MCP servers for the tests
from mcp_write_fixture import ACTION, Fixture, KEY


class NativeTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def peer(self, mode="json"):
        peer = Fixture(mode); self.addCleanup(peer.close)
        env = patch.dict(os.environ, {"MCP_WRITE_TEST_TOKEN": KEY}); env.start(); self.addCleanup(env.stop)
        return peer

    def draft(self, peer, actions=None, **kwargs):
        task = create_assistant(self.db, "Prepare a test note", old.BINARY, self.workspace,
            allow_mcp_write=True, mcp_write_binding=peer.binding(), fixture=actions or [old.first(ACTION)], **kwargs)
        result = self.run_task(task)
        return task, result

    def execute(self, peer):
        draft, result = self.draft(peer)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertFalse(peer.requests)
        proposal = json.loads(json.loads(self.calls(draft, "_praxis_mcp_prepare")[0]["reply"])["output"]["proposal"])
        task = mcp_write.create_execution(self.db, old.BINARY, self.workspace, {
            "binding": peer.binding(), "proposal": proposal, "policy": mcp_write.EXECUTION.read_text(), "source_message": "synthetic-source"})
        return task, self.run_task(task)

    def test_native_prepare_stops_without_network_or_false_completion(self):
        peer = self.peer()
        task, result = self.draft(peer, [old.first(old.finish("Already sent")), ACTION, old.finish("Already sent")])
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertEqual(len(self.calls(task, "_praxis_plan")), 2)
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 1)
        self.assertFalse(peer.requests)
        self.assertEqual(self.run_task(task)["status"], "awaiting_user")

    def test_old_read_registration_and_read_grants_cannot_write(self):
        peer = self.peer()
        with self.assertRaises(ValueError): mcp.validate(peer.binding())
        binding = peer.binding(); binding["version"] = mcp.HTTP_VERSION
        with self.assertRaises(ValueError): mcp.validate(binding)
        task = create_assistant(self.db, "No grants", old.BINARY, self.workspace,
            fixture=[old.first(ACTION), old.first({"kind": "blocked", "text": "No permission"})])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(self.calls(task, "_praxis_mcp_prepare")); self.assertFalse(peer.requests)

    def test_closed_arguments_and_fixed_destination_are_native_gated(self):
        peer = self.peer()
        bad = ACTION | {"arguments": '{"text":"x","collection":"other"}'}
        task, result = self.draft(peer, [old.first(bad), ACTION])
        self.assertEqual(result["status"], "awaiting_user")
        self.assertEqual(len(self.calls(task, "_praxis_mcp_prepare")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_feedback")), 1)
        self.assertFalse(peer.requests)

    def test_execution_json_and_sse_receipt_before_ack_and_replay(self):
        for mode in ("json", "sse"):
            peer = self.peer(mode); task, result = self.execute(peer)
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(len(peer.entries), 1); self.assertEqual(len(peer.calls), 1)
            self.assertFalse(self.calls(task, "_praxis_plan"))
            self.assertEqual(self.run_task(task)["status"], "completed"); self.assertEqual(len(peer.calls), 1)
            events = [(r["kind"], json.loads(r["payload"])) for r in self.db.execute("SELECT * FROM events WHERE task=? ORDER BY seq", (task,))]
            capture = next(i for i, (k, v) in enumerate(events) if k == "mcp_write_exchange" and v["exchange"].get("phase"))
            reply = next(i for i, (k, _) in enumerate(events) if k == "result")
            self.assertLess(capture, reply); self.assertNotIn(KEY, json.dumps(events))

    def test_explicit_not_applied_and_predispatch_refusals_are_settled(self):
        for mode in ("not_applied", "drift", "auth"):
            peer = self.peer(mode); task, result = self.execute(peer)
            self.assertEqual(result["status"], "blocked", result)
            self.assertIsNotNone(self.calls(task, "_praxis_mcp_commit")[0]["reply"])
            self.assertFalse(peer.entries)

    def test_actual_effect_with_lost_or_untrustworthy_ack_remains_uncertain(self):
        for mode in ("lost", "prose", "wrong_hash", "wrong_id", "no_resource", "tool_error", "call_auth"):
            peer = self.peer(mode); task, result = self.execute(peer)
            self.assertNotEqual(result["status"], "completed", result)
            self.assertEqual(len(peer.entries), 1)
            self.assertIsNone(self.calls(task, "_praxis_mcp_commit")[0]["reply"])
            with self.assertRaisesRegex(ValueError, "uncertain"): self.run_task(task)
            self.assertEqual(len(peer.calls), 1)

    def test_registration_reserves_receipt_fields_and_rejects_stdio(self):
        peer = self.peer()
        for key in mcp_write.RESERVED:
            binding = peer.binding(); binding["servers"][0]["tools"][0]["fixedArguments"][key] = "forged"
            with self.assertRaises(ValueError): mcp_write.validate(binding)
        binding = peer.binding(); binding["servers"][0]["transport"] = "stdio"
        with self.assertRaises(ValueError): mcp_write.validate(binding)

    def test_draft_task_has_no_commit_capability_even_with_a_known_hash(self):
        peer = self.peer(); task, _ = self.draft(peer)
        proposal = json.loads(json.loads(self.calls(task, "_praxis_mcp_prepare")[0]["reply"])["output"]["proposal"])
        reply = handle(self.db, task, {"id": 100, "call": "forgedCommit", "tool": "_praxis_mcp_commit",
                                      "parameters": {"proposal_sha256": proposal["sha256"]}})
        self.assertFalse(reply["ok"]); self.assertFalse(peer.requests)

    def test_native_completion_requires_the_approved_fingerprint(self):
        from framex import Client
        from framex.tools import decode
        for actual, expected in (("other", []), ("selected", ["completed"])):
            with Client(old.BINARY) as client:
                client.load(mcp_write.EXECUTION.read_text() + '\napproval[write#approved -> true; write#proposal -> "selected"].\n'
                    + 'commitWrite[tool#status -> "succeeded"; result("status") -> "applied"; result("proposal_sha256") -> "' + actual + '"].\n')
                states = [decode(r["State"]) for r in client.query('workflow[status -> ?State]').get('bindings', [])]
                self.assertEqual(states, expected)


class ApprovalTests(unittest.TestCase):
    setUp = service_support.ServiceTests.setUp
    close = service_support.ServiceTests.close
    open = service_support.ServiceTests.open

    def boot(self, mode="json"):
        peer = Fixture(mode); self.addCleanup(peer.close)
        env = patch.dict(os.environ, {"MCP_WRITE_TEST_TOKEN": KEY}); env.start(); self.addCleanup(env.stop)
        self.config["alice"]["mcp_writes"] = peer.binding()
        self.fixtures = {"Prepare": [old.first(ACTION)], "Hello": service_support.answer()}
        self.open(self.fixtures)
        accepted = self.service.submit("alice", {"idempotency_key": "draft", "request": "Prepare", "options": {"allow_mcp_write": True}})
        self.assertTrue(self.service.work_once())
        view = self.service.writes.view("alice", accepted["message"])
        self.assertIsNotNone(view["proposal"], self.service.status("alice", accepted["message"]))
        return peer, accepted, {"proposal_sha256": view["proposal"]["sha256"]}

    def test_atomic_double_approval_replay_restart_and_followup_without_grants(self):
        peer, draft, approval = self.boot()
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.service.writes.approve("alice", draft["message"], approval), range(2)))
        self.assertEqual(len({r["message"] for r in results}), 1)
        self.assertEqual(sorted(r["duplicate"] for r in results), [False, True])
        self.close(); self.open(self.fixtures)
        self.assertTrue(self.service.work_once())
        result = self.service.writes.view("alice", draft["message"])["execution"]
        self.assertEqual(result["workflow_status"], "completed", result)
        self.assertEqual(result["receipt"]["resource_id"], "note-1"); self.assertEqual(len(peer.calls), 1)
        self.assertTrue(self.service.writes.approve("alice", draft["message"], approval)["duplicate"])
        self.assertFalse(self.service.work_once()); self.assertEqual(len(peer.calls), 1)
        next_turn = self.service.submit("alice", {"idempotency_key": "next", "request": "Hello",
            "conversation": draft["conversation"], "after": result["message"]})
        self.assertTrue(self.service.work_once())
        self.assertEqual(self.service.status("alice", next_turn["message"])["workflow_status"], "completed")
        with self.service.connect() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM service_messages WHERE id=?", (next_turn["message"],)).fetchone()[0])
        self.assertFalse(snapshot["options"]["allow_mcp_write"])

    def test_owner_payload_hash_no_client_binding_and_stale_conversation(self):
        peer, draft, approval = self.boot()
        with self.assertRaises(Conflict): self.service.writes.approve("alice", draft["message"], {"proposal_sha256": "0" * 64})
        with self.assertRaises(ValueError): self.service.writes.approve("alice", draft["message"], approval | {"arguments": {"text": "changed"}})
        with self.assertRaises(ValueError): self.service.options("alice", {"mcp_write_binding": peer.binding()})
        self.service.submit("alice", {"idempotency_key": "later", "request": "Hello", "conversation": draft["conversation"], "after": draft["message"]})
        with self.assertRaisesRegex(Conflict, "fortgesetzt"): self.service.writes.approve("alice", draft["message"], approval)
        self.assertFalse(peer.requests)

    def test_changed_registration_runtime_and_queue_stop_refuse_effect(self):
        peer, draft, approval = self.boot()
        binding = deepcopy(self.service.principals["alice"]["mcp_writes"])
        self.service.principals["alice"]["mcp_writes"]["servers"][0]["tools"][0]["fixedArguments"]["collection"] = "changed"
        with self.assertRaisesRegex(Conflict, "geändert"): self.service.writes.approve("alice", draft["message"], approval)
        self.service.principals["alice"]["mcp_writes"] = binding
        approved = self.service.writes.approve("alice", draft["message"], approval)
        self.service.stop("alice", approved["message"])
        self.service.work_once()
        self.assertFalse(peer.requests)
        self.assertTrue(self.service.writes.approve("alice", draft["message"], approval)["duplicate"])

    def test_lost_remote_ack_survives_service_restart_and_no_new_write(self):
        peer, draft, approval = self.boot("lost")
        self.service.writes.approve("alice", draft["message"], approval)
        self.service.work_once()
        self.assertEqual(self.service.writes.view("alice", draft["message"])["execution"]["execution_status"], "needs_resolution")
        self.close(); self.open(self.fixtures)
        self.assertTrue(self.service.writes.approve("alice", draft["message"], approval)["duplicate"])
        self.assertFalse(self.service.work_once())
        self.assertEqual(len(peer.calls), 1); self.assertEqual(len(peer.entries), 1)
        self.assertTrue(self.service.writes.view("alice", draft["message"])["execution"]["uncertain"])

    def test_changed_scope_after_approval_rejects_queued_execution(self):
        peer, draft, approval = self.boot()
        accepted = self.service.writes.approve("alice", draft["message"], approval)
        self.service.principals["alice"]["mcp_writes"]["servers"][0]["tools"][0]["description"] = "New operation"
        self.assertFalse(self.service.work_once())
        self.assertEqual(self.service.status("alice", accepted["message"])["execution_status"], "rejected")
        self.assertTrue(self.service.writes.approve("alice", draft["message"], approval)["duplicate"])
        self.assertFalse(peer.requests)

    def test_altered_durable_proposal_is_not_reviewable_or_approvable(self):
        peer, draft, approval = self.boot()
        with self.service.connect() as db, db:
            row = self.service.owned(db, "alice", draft["message"])
            call = next(c for c in db.execute("SELECT * FROM calls WHERE task=?", (row["task"],))
                        if json.loads(c["request"])["tool"] == "_praxis_mcp_prepare")
            reply = json.loads(call["reply"]); proposal = json.loads(reply["output"]["proposal"])
            proposal["arguments"]["text"] = "Modified after the model proposal"
            proposal["arguments_sha256"] = mcp.fingerprint(proposal["arguments"])
            proposal["sha256"] = mcp.fingerprint({k: v for k, v in proposal.items() if k != "sha256"})
            reply["output"] = {"proposal": json.dumps(proposal), "sha256": proposal["sha256"]}
            db.execute("UPDATE calls SET reply=? WHERE task=? AND name=?", (json.dumps(reply), row["task"], call["name"]))
        with self.assertRaises(Conflict): self.service.writes.view("alice", draft["message"])
        with self.assertRaises(Conflict): self.service.writes.approve("alice", draft["message"], {"proposal_sha256": proposal["sha256"]})
        self.assertFalse(peer.requests)


if __name__ == "__main__": unittest.main()
