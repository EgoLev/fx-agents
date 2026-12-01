"""Finite schedules, native timing decisions, durable notifications and recovery."""
import concurrent.futures
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_service as service_contract
from framex import Client
from framex_agents.runtime import run
from framex_agents.schedules import POLICY, iso, timestamp, timing
from framex_agents.service import Conflict, Service

BINARY = ROOT / ".venv/bin/framex"


class ScheduleTests(unittest.TestCase):
    close = service_contract.ServiceTests.close
    http = service_contract.ServiceTests.http
    request = service_contract.ServiceTests.request
    provider = service_contract.ServiceTests.provider

    def setUp(self):
        service_contract.ServiceTests.setUp(self)
        self.now = timestamp("2026-09-26T12:00:00Z")

    def open(self, fixtures=None, **options):
        self.service = Service(self.path, BINARY, self.config, clock=lambda: self.now,
                               fixtures=fixtures if fixtures is not None else {"Hello": service_contract.answer()}, **options)
        return self.service

    def payload(self, *, request="Hello", key="timer", delay=0, count=1, grace=120, notify="changes", **options):
        return {"idempotency_key": key, "request": request, "options": options, "notify": notify,
                "timing": {"at": iso(self.now + delay * 1000000), "count": count,
                           "interval_seconds": 60 if count > 1 else 0, "grace_seconds": grace}}

    def status(self, receipt):
        return self.service.scheduler.status("alice", receipt["schedule"])

    def notifications(self):
        return self.service.scheduler.notifications("alice")["notifications"]

    def test_timing_requires_offset_and_finite_explicit_recurrence(self):
        self.assertEqual(timestamp("2026-09-26T14:00:00+02:00"), self.now)
        self.assertEqual(timestamp(iso(self.now + 123456)), self.now + 123456)
        for raw in ("2026-09-26T12:00:00", "tomorrow", "2026-09-26", "2026-09-26T12:00:60Z", "2026-09-26T12:00:00+00:60"):
            with self.assertRaises(ValueError):
                timestamp(raw)
        for changes in ({"count": 0}, {"count": 33}, {"count": True}, {"count": 2},
                        {"count": 2, "interval_seconds": 1}, {"interval_seconds": 60}, {"grace_seconds": 0},
                        {"grace_seconds": True}, {"cron": "* * * * *"}, {"count": 32, "interval_seconds": 2592000}):
            with self.assertRaises(ValueError):
                timing({"at": iso(self.now), **changes})

    def test_absent_clock_is_unknown_and_cannot_issue_work(self):
        source = POLICY.read_text() + '\nschedule[timer#active -> true].\nprior[timer#state -> "none"; timer#uncertain -> false].\nentry[timer#state -> "pending"; timer#due -> 10; timer#expires -> 20; timer#compatible -> true; timer#queueSpace -> true; timer#workspaceClear -> true; timer#admissionSpace -> true].\n'
        with Client(BINARY) as client:
            client.load(source)
            self.assertEqual(client.query('entry[timer#next -> ?Next]').get("bindings", []), [])
            client.load(source + "clock[timer#now -> 10].\n")
            self.assertIn("issued", str(client.query('entry[timer#next -> ?Next]')))

    def test_due_time_creates_one_native_task_and_supplies_trigger_context(self):
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload(delay=60))
        self.assertFalse(svc.work_once())
        self.assertEqual(self.status(accepted)["occurrences"][0]["state"], "pending")
        self.now += 60000000
        self.assertTrue(svc.work_once())
        state = self.status(accepted)["occurrences"][0]
        self.assertEqual(state["outcome"]["workflow_status"], "completed")
        self.assertFalse(svc.work_once())
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            context = json.loads(db.execute("SELECT payload FROM events WHERE kind='model_context'").fetchone()[0])["content"]
            self.assertEqual(context["trigger"]["schedule"], accepted["schedule"])
            self.assertEqual(context["trigger"]["due_at"], iso(self.now))
            evidence = json.loads(db.execute("SELECT payload FROM schedule_events WHERE kind='issued'").fetchone()[0])
            self.assertIn("Derived by rule", evidence["proofs"]["next"])

    def test_concurrent_schedule_delivery_is_idempotent(self):
        svc = self.open()
        payload = self.payload()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: svc.scheduler.create("alice", payload), range(4)))
        self.assertEqual(len({r["schedule"] for r in replies}), 1)
        self.assertEqual(sum(not r["duplicate"] for r in replies), 1)
        with self.assertRaises(Conflict):
            svc.scheduler.create("alice", payload | {"request": "Changed"})
        svc.work_once()
        self.assertFalse(svc.work_once())
        self.assertEqual(len(self.notifications()), 1)

    def test_restart_keeps_fixture_and_delivery_without_duplicate_effects(self):
        svc = self.open({"Hello": service_contract.answer("ORIGINAL")})
        payload = self.payload(delay=60)
        accepted = svc.scheduler.create("alice", payload)
        self.close()
        self.now += 60000000
        svc = self.open({"Hello": service_contract.answer("CHANGED")})
        self.assertTrue(svc.scheduler.create("alice", payload)["duplicate"])
        svc.work_once()
        notification = self.notifications()[0]["id"]
        self.assertEqual(svc.scheduler.notification("alice", notification)["payload"]["outcome"]["answer"], "ORIGINAL")
        state = self.status(accepted)
        self.close()
        svc = self.open()
        self.assertFalse(svc.work_once())
        self.assertEqual(self.status(accepted), state)
        self.assertEqual(self.notifications()[0]["id"], notification)

    def test_expiry_boundary_skips_work_and_clock_rollback_cannot_revive_it(self):
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload(grace=1))
        self.now += 1000000
        self.assertFalse(svc.work_once())
        self.assertEqual(self.status(accepted)["occurrences"][0]["state"], "expired")
        self.now -= 1000000
        self.assertFalse(svc.work_once())
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        notice = svc.scheduler.notification("alice", self.notifications()[0]["id"])
        self.assertEqual(notice["payload"]["outcome"]["execution_status"], "expired")

    def test_expiry_is_rechecked_after_queue_admission_before_task_creation(self):
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload(grace=1))
        original = svc.enqueue
        def slow_admission(*args, **kwargs):
            result = original(*args, **kwargs)
            self.now += 1000000
            return result
        with patch.object(svc, "enqueue", slow_admission):
            self.assertFalse(svc.work_once())
        occurrence = self.status(accepted)["occurrences"][0]
        message = svc.status("alice", occurrence["message"])
        self.assertEqual(message["execution_status"], "expired")
        self.assertIsNone(message["task"])
        self.assertTrue(message["control_evidence"]["native"]["schedule"]["proofs"]["gate"])

    def test_repeating_observations_notify_only_on_exact_change(self):
        fixture = [service_contract.first({"kind": "read", "path": "notes.txt"}), {"kind": "finish", "text": "Inspected"}]
        svc = self.open({"Hello": fixture})
        accepted = svc.scheduler.create("alice", self.payload(count=3))
        svc.work_once()
        self.now += 60000000
        svc.work_once()
        self.assertEqual(len(self.notifications()), 1)
        (self.workspace / "notes.txt").write_text("Changed source; same final answer")
        self.now += 60000000
        svc.work_once()
        states = self.status(accepted)["occurrences"]
        self.assertEqual([s["notified"] for s in states], [1, 0, 1])
        self.assertEqual(len(self.notifications()), 2)
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 3)
            proof = json.loads(db.execute("SELECT payload FROM schedule_events WHERE kind='notification_decision' AND number=2").fetchone()[0])
            self.assertIn("false", proof["native"]["proofs"]["notify"])

    def test_slow_task_preparation_cannot_commit_an_expired_attempt(self):
        import framex_agents.service as module
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload(grace=1))
        original = module.create_assistant
        def prepare(*args, **kwargs):
            task = original(*args, **kwargs)
            self.now += 1000000
            return task
        with patch("framex_agents.service.create_assistant", prepare):
            self.assertFalse(svc.work_once())
        self.assertEqual(self.status(accepted)["occurrences"][0]["outcome"]["execution_status"], "expired")
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_attempts").fetchone()[0], 0)

    def test_search_changes_are_observations_even_with_an_unchanged_answer(self):
        self.config["alice"]["allow_retrieval"] = True
        fixture = [service_contract.first({"kind": "find_files", "query": "changed"}),
                   {"kind": "finish", "text": "Search inspected"}]
        svc = self.open({"Hello": fixture})
        accepted = svc.scheduler.create("alice", self.payload(count=3, allow_retrieval=True))
        svc.work_once()
        self.now += 60000000
        svc.work_once()
        (self.workspace / "notes.txt").write_text("Changed evidence")
        self.now += 60000000
        svc.work_once()
        self.assertEqual([s["notified"] for s in self.status(accepted)["occurrences"]], [1, 0, 1])

    def test_admission_proof_retains_the_post_preparation_clock(self):
        import framex_agents.service as module
        svc = self.open()
        svc.scheduler.create("alice", self.payload(grace=1))
        original = module.create_assistant
        def prepare(*args, **kwargs):
            task = original(*args, **kwargs)
            self.now += 500000
            return task
        with patch("framex_agents.service.create_assistant", prepare):
            self.assertTrue(svc.work_once())
        with svc.connect() as db:
            transitions = [json.loads(r[0]) for r in db.execute("SELECT payload FROM service_events WHERE kind='transition'")]
        admission = next(r for r in transitions if r["to"] == "running")
        self.assertIn(f"clock[timer#now -> {self.now}]", admission["native"]["schedule"]["program"])

    def test_conversation_inventory_is_frozen_but_changed_evidence_notifies(self):
        self.config["alice"]["allow_session_retrieval"] = True
        fixture = [service_contract.first({"kind": "find_conversations", "query": "history"}),
                   {"kind": "finish", "text": "Historical search inspected"}]
        svc = self.open({"Hello": fixture, "Old history": service_contract.answer("Historical source")})
        source = svc.submit("alice", {"idempotency_key": "old", "request": "Old history"})
        svc.work_once()
        accepted = svc.scheduler.create("alice", self.payload(count=3, allow_session_retrieval=True))
        svc.work_once()
        self.now += 60000000
        svc.work_once()
        # Simulate source unavailability; the original lookup receipt survives.
        with svc.connect() as db, db:
            db.execute("UPDATE service_messages SET result=NULL WHERE id=?", (source["message"],))
        self.now += 60000000
        svc.work_once()
        self.assertEqual([s["notified"] for s in self.status(accepted)["occurrences"]], [1, 0, 1])
        with svc.connect() as db:
            scopes = [json.loads(row[0])["session_retrieval"]["selection"] for row in db.execute(
                "SELECT a.config FROM assistant_tasks a JOIN service_messages m ON m.task=a.task JOIN schedule_occurrences o ON o.message=m.id")]
            self.assertEqual(scopes[0], scopes[1])
            self.assertEqual(scopes[1], scopes[2])

    def test_always_mode_keeps_identical_notifications_and_ack_is_durable(self):
        svc = self.open()
        svc.scheduler.create("alice", self.payload(count=2, notify="always"))
        svc.work_once()
        self.now += 60000000
        svc.work_once()
        self.assertEqual(len(self.notifications()), 2)
        identifier = self.notifications()[0]["id"]
        self.assertEqual(svc.scheduler.notification("alice", identifier)["delivery_status"], "pending")
        first = svc.scheduler.notification("alice", identifier, acknowledge=True)
        self.now += 1
        self.assertEqual(svc.scheduler.notification("alice", identifier, acknowledge=True), first)
        self.close()
        svc = self.open()
        self.assertEqual(len(self.notifications()), 1)
        self.assertEqual(svc.scheduler.notification("alice", identifier), first)

    def test_cancel_pending_and_issued_work_is_atomic_and_grants_no_restart(self):
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload(count=2))
        claimed = svc.claim()
        self.assertIsNotNone(claimed)
        svc.scheduler.cancel("alice", accepted["schedule"])
        svc.scheduler.cancel("alice", accepted["schedule"])
        with svc.connect() as db:
            with self.assertRaisesRegex(ValueError, "stopped"):
                run(db, self.path, claimed[1], BINARY)
        self.close()
        svc = self.open()
        self.assertFalse(svc.work_once())
        self.assertFalse(self.status(accepted)["active"])
        self.assertEqual(self.status(accepted)["occurrences"][1]["state"], "cancelled")
        self.assertEqual(self.notifications(), [])

    def test_full_queue_waits_then_runs_without_losing_the_occurrence(self):
        svc = self.open(queue_limit=1)
        svc.submit("alice", {"idempotency_key": "ordinary", "request": "Hello"})
        accepted = svc.scheduler.create("alice", self.payload())
        svc.work_once()
        self.assertIn("execution queue is full", self.status(accepted)["occurrences"][0]["waiting"])
        self.assertTrue(svc.work_once())
        self.assertEqual(self.status(accepted)["occurrences"][0]["state"], "finished")

    def test_occurrence_and_message_admission_roll_back_together(self):
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload())
        original = svc.enqueue
        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated admission failure")
        with patch.object(svc, "enqueue", fail):
            with self.assertRaisesRegex(RuntimeError, "admission failure"):
                svc.work_once()
        self.assertEqual(self.status(accepted)["occurrences"][0]["state"], "pending")
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_messages").fetchone()[0], 0)
        self.assertTrue(svc.work_once())
        self.assertFalse(svc.work_once())

    def test_result_and_notification_rollback_preserves_effect_and_recovers_once(self):
        fixture = [service_contract.first({"kind": "write", "path": "once.txt", "text": "Created once"}, ["once.txt"]),
                   {"kind": "finish", "text": "Created"}]
        svc = self.open({"Hello": fixture})
        accepted = svc.scheduler.create("alice", self.payload(allow_write=True))
        original = svc.scheduler.outcome
        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated notification commit failure")
        with patch.object(svc.scheduler, "outcome", fail):
            with self.assertRaisesRegex(RuntimeError, "notification commit failure"):
                svc.work_once()
        stamp = (self.workspace / "once.txt").stat().st_mtime_ns
        self.assertEqual(self.notifications(), [])
        self.close()
        svc = self.open()
        self.assertFalse(svc.work_once())
        self.assertEqual((self.workspace / "once.txt").stat().st_mtime_ns, stamp)
        self.assertEqual(len(self.notifications()), 1)
        self.assertEqual(self.status(accepted)["occurrences"][0]["outcome"]["execution_status"], "stopped")
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_attempts").fetchone()[0], 1)

    def test_revoked_authority_rejects_unstarted_occurrences(self):
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload(allow_write=True))
        self.close()
        self.config["alice"]["allow_write"] = False
        svc = self.open()
        self.assertFalse(svc.work_once())
        self.assertEqual(self.status(accepted)["occurrences"][0]["state"], "rejected")
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_uncertain_predecessor_fences_repetition_but_not_independent_owner(self):
        svc = self.open()
        accepted = svc.scheduler.create("alice", self.payload(count=2))
        message, task, *_ = svc.claim()
        with svc.connect() as db:
            with db:
                db.execute("INSERT INTO calls VALUES(?,?,?,NULL,?)", (task, "uncertain", json.dumps({"tool": "_praxis_write", "parameters": {"path": "unknown.txt", "text": "maybe"}}), 0))
        self.close()
        self.now += 60000000
        svc = self.open()
        svc.work_once()
        occurrence = self.status(accepted)["occurrences"][1]
        self.assertEqual(occurrence["state"], "pending")
        self.assertIn("workspace has an unresolved action", occurrence["waiting"])
        self.assertIn("previous occurrence has not reached a safe boundary", occurrence["waiting"])
        self.assertEqual(svc.status("alice", message)["execution_status"], "needs_resolution")

    def test_http_boundary_polling_and_acknowledgement(self):
        svc = self.open()
        base = self.http()
        payload = self.payload()
        code, accepted = self.request(base, "/v1/schedules", payload)
        self.assertEqual(code, 202)
        self.assertEqual(self.request(base, "/v1/schedules", payload)[0], 200)
        path = "/v1/schedules/" + accepted["schedule"]
        self.assertEqual(self.request(base, "/v1/schedules/" + "0" * 32)[0], 404)
        self.assertEqual(self.request(base, "/v1/schedules/" + "0" * 32 + "/cancel", {})[0], 404)
        self.assertEqual(self.request(base, "/v1/schedules", payload | {"actor": "alice"})[0], 400)
        self.assertEqual(self.request(base, "/v1/schedules", self.payload(key="bad", allow_edit=True))[0], 403)
        svc.work_once()
        notice = self.request(base, "/v1/notifications")[1]["notifications"][0]["id"]
        route = "/v1/notifications/" + notice
        self.assertEqual(self.request(base, "/v1/notifications/" + "0" * 32)[0], 404)
        self.assertEqual(self.request(base, "/v1/notifications/" + "0" * 32 + "/ack", {})[0], 404)
        self.assertEqual(self.request(base, route)[1]["delivery_status"], "pending")
        self.assertEqual(len(self.request(base, "/v1/notifications")[1]["notifications"]), 1)
        self.assertEqual(self.request(base, route + "/ack", {})[1]["delivery_status"], "acknowledged")
        self.assertEqual(self.request(base, "/v1/notifications")[1]["notifications"], [])

    def test_http_cancel_during_model_call_fences_next_action_and_future_occurrences(self):
        received, release = self.provider()
        self.service = Service(self.path, BINARY, self.config, clock=lambda: self.now)
        svc = self.service
        base = self.http()
        _, accepted = self.request(base, "/v1/schedules", self.payload(request="Write old.txt", count=2, allow_write=True))
        svc.start()
        self.assertTrue(received.wait(8))
        path = "/v1/schedules/" + accepted["schedule"]
        self.assertEqual(self.request(base, path + "/cancel", {})[0], 200)
        def ended():
            state = self.status(accepted)["occurrences"][0]
            return state if state["outcome"] else None
        state = service_contract.wait_for(ended)
        release.set()
        self.assertEqual(state["outcome"]["execution_status"], "needs_resolution")
        self.assertFalse((self.workspace / "old.txt").exists())
        self.assertEqual(self.status(accepted)["occurrences"][1]["state"], "cancelled")
        self.assertEqual(self.notifications(), [])


if __name__ == "__main__":
    unittest.main()
