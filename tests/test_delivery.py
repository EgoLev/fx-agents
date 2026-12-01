"""Native delivery policy, durable outbox and real synthetic HTTP receiver failures."""
import concurrent.futures
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests" / "helpers")]
import test_schedules as schedule_contract
import test_service as service_contract
from framex import Client
from framex_agents import delivery_http
from framex_agents.delivery import POLICY, destinations
from framex_agents.runtime import encode
from framex_agents.service import Conflict
from receiver_fixture import Receiver

BINARY = ROOT / ".venv/bin/framex"


class DeliveryTests(unittest.TestCase):
    setUp = schedule_contract.ScheduleTests.setUp
    close = service_contract.ServiceTests.close
    open = schedule_contract.ScheduleTests.open
    payload = schedule_contract.ScheduleTests.payload
    http = service_contract.ServiceTests.http
    request = service_contract.ServiceTests.request

    def receiver(self, *modes):
        self.receiver_token = "synthetic-receiver-token-" + "x" * 32
        self.receiver_name = "PRAXIS_TEST_RECEIVER"
        env = patch.dict(os.environ, {self.receiver_name: self.receiver_token})
        env.start()
        self.addCleanup(env.stop)
        target = Receiver(self.root / "receiver.sqlite", self.receiver_token, modes)
        self.addCleanup(target.close)
        self.config["alice"]["destinations"] = {"audit": {"url": target.url, "token_env": self.receiver_name}}
        return target

    def queued(self, *, key="timer", request="Hello", **options):
        accepted = self.service.scheduler.create("alice", self.payload(key=key, request=request, **options) | {"delivery": "audit"})
        self.assertTrue(self.service.work_once())
        deliveries = self.service.delivery.listing("alice")["deliveries"]
        return accepted, deliveries[0]["id"]

    def status(self, identifier):
        return self.service.delivery.status("alice", identifier)

    def test_destination_validation_and_no_implicit_selection(self):
        for url in ("http://example.org/inbox", "file:///tmp/receiver", "https://u:secret@example.org", "https://example.org/?secret=x",
                    "https://example.org/#fragment", "https://example.org/\n", "http://localhost/inbox", "https://example.org:wrong"):
            with self.assertRaises(ValueError):
                destinations({"audit": {"url": url, "token_env": "PRAXIS_TOKEN"}})
        self.receiver()
        svc = self.open()
        for target in ("unknown", {"url": "https://example.org"}, None):
            with self.assertRaises(PermissionError):
                svc.scheduler.create("alice", self.payload() | {"delivery": target})
        svc.scheduler.create("alice", self.payload())
        svc.work_once()
        self.assertEqual(svc.delivery.listing("alice")["deliveries"], [])

    def test_missing_observations_cannot_authorize_native_delivery(self):
        source = POLICY.read_text() + '\nentry[delivery#state -> "pending"; delivery#cancelled -> false; delivery#attempts -> 0; delivery#created -> 10; delivery#compatible -> true; delivery#payloadFits -> true].\n'
        with Client(BINARY) as client:
            for additions in ("", "clock[delivery#now -> 10].", "entry[delivery#credentialAvailable -> true]."):
                client.load(source + additions)
                self.assertFalse(client.query("entry[delivery#next -> ?State]").get("bindings", []))
            client.load(source + "clock[delivery#now -> 10]. entry[delivery#credentialAvailable -> true].")
            self.assertIn("sending", str(client.query("entry[delivery#next -> ?State]")))

    def test_success_is_separate_from_inbox_ack_and_task_execution(self):
        target = self.receiver()
        svc = self.open()
        accepted, identifier = self.queued()
        self.assertTrue(svc.delivery.work_once())
        status = self.status(identifier)
        self.assertEqual(status["state"], "delivered")
        self.assertEqual(status["receipt"], {"id": identifier, "accepted": True})
        self.assertIn("Derived by rule", status["control_evidence"]["native"]["proof"])
        notice = svc.scheduler.notification("alice", status["notification"])
        self.assertEqual(notice["delivery_status"], "pending")
        self.assertEqual(notice["external_delivery"], {"id": identifier, "state": "delivered"})
        svc.scheduler.notification("alice", status["notification"], acknowledge=True)
        self.assertTrue(svc.scheduler.create("alice", self.payload() | {"delivery": "audit"})["duplicate"])
        self.close()
        svc = self.open()
        self.assertFalse(svc.delivery.work_once())
        self.assertEqual(self.status(identifier), status)
        self.assertEqual(len(target.evidence()["attempts"]), 1)
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_attempts").fetchone()[0], 1)
            text = "\n".join(db.iterdump())
            self.assertNotIn(self.receiver_token, text)
            context = db.execute("SELECT payload FROM events WHERE kind='model_context'").fetchone()[0]
            self.assertNotIn(target.url, context)

    def test_lost_ack_restarts_same_envelope_and_receiver_deduplicates(self):
        target = self.receiver("drop")
        svc = self.open()
        _, identifier = self.queued()
        self.assertTrue(svc.delivery.work_once())
        self.assertEqual(self.status(identifier)["state"], "retry")
        self.close()
        svc = self.open()
        self.now += 29999999
        self.assertFalse(svc.delivery.work_once())
        self.assertIn("retry time has not arrived", self.status(identifier)["waiting"])
        self.now += 1
        self.assertTrue(svc.delivery.work_once())
        self.assertEqual(self.status(identifier)["state"], "delivered")
        self.assertEqual(target.evidence(), {"accepted_ids": [identifier], "attempts": [{"id": identifier, "duplicate": False}, {"id": identifier, "duplicate": True}]})
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_three_uncertain_responses_exhaust_without_repeating_task(self):
        target = self.receiver("wrong", "error", "drop")
        svc = self.open()
        _, identifier = self.queued()
        for _ in range(3):
            self.assertTrue(svc.delivery.work_once())
            self.now += 30000000
        status = self.status(identifier)
        self.assertEqual(status["state"], "exhausted")
        self.assertEqual([a["outcome"] for a in status["attempts"]], ["unknown"] * 3)
        self.assertEqual(status["attempts"][0]["evidence"]["error"], "invalid_acknowledgement")
        self.assertFalse(svc.delivery.work_once())
        self.assertEqual(target.evidence()["accepted_ids"], [identifier])
        message = svc.scheduler.notification("alice", status["notification"])["payload"]["message"]
        self.assertEqual(svc.status("alice", message)["workflow_status"], "completed")

    def test_pending_cancellation_survives_restart_and_ack_does_not_cancel(self):
        target = self.receiver()
        svc = self.open()
        _, first = self.queued()
        _, second = self.queued(key="second")
        notice = self.status(second)["notification"]
        svc.scheduler.notification("alice", notice, acknowledge=True)
        self.assertEqual(svc.delivery.cancel("alice", first)["state"], "cancelled")
        self.close()
        svc = self.open()
        self.assertEqual(svc.delivery.cancel("alice", first)["state"], "cancelled")
        self.assertTrue(svc.delivery.work_once())
        self.assertEqual(self.status(second)["state"], "delivered")
        self.assertEqual(target.evidence()["accepted_ids"], [second])

    def test_cancellation_during_admitted_request_preserves_confirmed_receipt(self):
        target = self.receiver("block")
        svc = self.open()
        _, identifier = self.queued()
        base = self.http()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(svc.delivery.work_once)
            self.assertTrue(target.entered.wait(2))
            code, body = self.request(base, f"/v1/deliveries/{identifier}/cancel", {})
            self.assertEqual((code, body["state"], body["cancel_requested"]), (200, "sending", True))
            target.release.set()
            self.assertTrue(future.result(timeout=5))
        self.assertEqual(self.status(identifier)["state"], "delivered")
        self.assertFalse(svc.delivery.work_once())

    def test_interrupted_intent_recovers_as_unknown_with_same_id(self):
        target = self.receiver()
        svc = self.open()
        _, identifier = self.queued()
        claim = svc.delivery.claim()
        self.assertEqual(claim[0], identifier)
        # Receiver accepted, but supervisor has not persisted the acknowledgement.
        result = delivery_http.send(claim[2], claim[3], svc.lease.fileno())
        self.assertTrue(result["accepted"])
        self.close()
        svc = self.open()
        self.assertEqual(self.status(identifier)["state"], "retry")
        self.assertEqual(self.status(identifier)["attempts"][0]["outcome"], "unknown")
        self.now += 30000000
        svc.delivery.work_once()
        self.assertEqual(self.status(identifier)["state"], "delivered")
        self.assertTrue(target.evidence()["attempts"][1]["duplicate"])

    def test_cancelled_interrupted_intent_never_automatically_retries(self):
        target = self.receiver()
        svc = self.open()
        _, identifier = self.queued()
        svc.delivery.claim()
        self.assertEqual(svc.delivery.cancel("alice", identifier)["state"], "sending")
        self.close()
        svc = self.open()
        self.assertEqual(self.status(identifier)["state"], "cancelled")
        self.now += 60000000
        self.assertFalse(svc.delivery.work_once())
        self.assertEqual(target.evidence()["attempts"], [])

    def test_http_child_retains_database_lease_after_supervisor_closes(self):
        target = self.receiver("block")
        svc = self.open()
        _, identifier = self.queued()
        claim = svc.delivery.claim()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(delivery_http.send, claim[2], claim[3], svc.lease.fileno())
            self.assertTrue(target.entered.wait(2))
            self.close()
            with self.assertRaises(Conflict):
                self.open()
            target.release.set()
            self.assertTrue(future.result(timeout=5)["accepted"])
        svc = self.open()
        self.assertEqual(self.status(identifier)["state"], "retry")
        self.assertEqual(target.evidence()["accepted_ids"], [identifier])

    def test_changed_destination_rejects_instead_of_redirecting_pending_notice(self):
        target = self.receiver()
        svc = self.open()
        _, identifier = self.queued()
        self.close()
        self.config["alice"]["destinations"]["audit"]["url"] += "/changed"
        svc = self.open()
        self.assertFalse(svc.delivery.work_once())
        self.assertEqual(self.status(identifier)["state"], "rejected")
        self.assertEqual(target.evidence()["attempts"], [])

    def test_scope_and_source_pins_reject_before_a_network_attempt(self):
        target = self.receiver()
        svc = self.open()
        _, scope = self.queued()
        _, source = self.queued(key="source")
        with svc.connect() as db, db:
            pins = json.loads(db.execute("SELECT pins FROM notification_deliveries WHERE id=?", (source,)).fetchone()[0])
            pins["runtime_hash"] = "changed-source"
            db.execute("UPDATE notification_deliveries SET pins=? WHERE id=?", (encode(pins), source))
        svc.delivery.cancel("alice", scope)
        svc.delivery.work_once()
        self.assertEqual(self.status(source)["state"], "rejected")
        _, scope = self.queued(key="scope")
        self.close()
        self.config["alice"]["allow_write"] = False
        svc = self.open()
        svc.delivery.work_once()
        self.assertEqual(self.status(scope)["state"], "rejected")
        self.assertEqual(self.status(source)["state"], "rejected")
        self.assertEqual(target.evidence()["attempts"], [])

    def test_concurrent_claims_admit_only_one_attempt_for_a_notice(self):
        target = self.receiver()
        svc = self.open()
        _, identifier = self.queued()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: svc.delivery.work_once(), range(4)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(self.status(identifier)["attempts"]), 1)
        self.assertEqual(len(target.evidence()["attempts"]), 1)

    def test_absent_credential_waits_and_environment_rotation_is_not_a_new_grant(self):
        target = self.receiver()
        svc = self.open()
        _, identifier = self.queued()
        with patch.dict(os.environ, {self.receiver_name: ""}):
            self.assertFalse(svc.delivery.work_once())
        self.assertEqual(self.status(identifier)["attempts"], [])
        self.assertIn("receiver credential is unavailable", self.status(identifier)["waiting"])
        svc.delivery.work_once()
        self.assertEqual(self.status(identifier)["state"], "delivered")
        self.assertEqual(len(target.evidence()["attempts"]), 1)

    def test_result_inbox_and_outbox_roll_back_together_on_failure(self):
        self.receiver()
        svc = self.open()
        svc.scheduler.create("alice", self.payload() | {"delivery": "audit"})
        original = svc.delivery.enqueue
        def interrupted(*args):
            original(*args)
            raise OSError("injected after outbox insert")
        with patch.object(svc.delivery, "enqueue", interrupted), self.assertRaises(OSError):
            svc.work_once()
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM schedule_notifications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0], 0)
        self.close()
        svc = self.open()
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM schedule_notifications").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0], 1)

    def test_transport_refuses_redirect_oversized_reply_and_bounds_stalled_receiver(self):
        target = self.receiver("redirect", "large", "block")
        svc = self.open()
        _, identifier = self.queued()
        for _ in range(2):
            svc.delivery.work_once()
            self.now += 30000000
        started = time.monotonic()
        svc.delivery.work_once()
        self.assertLess(time.monotonic() - started, 5)
        status = self.status(identifier)
        self.assertEqual(status["state"], "exhausted")
        self.assertEqual(status["attempts"][1]["evidence"]["error"], "response_too_large")
        self.assertEqual(len(target.evidence()["attempts"]), 3)

    def test_oversized_notification_stays_local_without_rolling_back_the_result(self):
        target = self.receiver()
        svc = self.open({"Hello": service_contract.answer("x" * 65536)})
        _, identifier = self.queued()
        self.assertFalse(svc.delivery.work_once())
        self.assertEqual(self.status(identifier)["state"], "rejected")
        notice = svc.scheduler.notification("alice", self.status(identifier)["notification"])
        self.assertEqual(len(notice["payload"]["outcome"]["answer"]), 65536)
        self.assertEqual(notice["payload"]["outcome"]["workflow_status"], "completed")
        self.assertEqual(target.evidence()["attempts"], [])

    def test_explicit_selection_through_http(self):
        self.receiver()
        svc = self.open()
        base = self.http()
        self.assertEqual(self.request(base, "/v1/destinations")[1], {"destinations": ["audit"]})
        self.assertEqual(self.request(base, "/v1/schedules", self.payload() | {"delivery": "elsewhere"})[0], 403)
        _, identifier = self.queued()
        self.assertEqual(self.request(base, "/v1/deliveries/" + "0" * 32)[0], 404)
        self.assertEqual(self.request(base, "/v1/deliveries/" + "0" * 32 + "/cancel", {})[0], 404)
        self.assertEqual(self.request(base, f"/v1/deliveries/{identifier}/cancel", {"actor": "alice"})[0], 400)
        self.assertEqual(self.request(base, f"/v1/deliveries/{identifier}/cancel", {})[1]["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
