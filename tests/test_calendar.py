"""Calendar observations, native gates and restart behavior; no provider calls."""
import copy
import json
from unittest.mock import patch
import unittest

import test_schedules as support
from framex_agents import calendar
from framex_agents.schedules import iso, timestamp, timing
from framex_agents.service import Conflict


def civil(start="2026-10-24T09:00", **changes):
    return {"kind": "calendar", "local_start": start, "timezone": "Europe/Zurich",
            "frequency": "daily", "count": 3, "ambiguous": "earlier", "nonexistent": "skip",
            "grace_seconds": 3600, **changes}


class ConversionTests(unittest.TestCase):
    def test_zurich_same_wall_time_across_spring_and_autumn(self):
        for start, gap in (("2026-03-28T09:00", 23), ("2026-10-24T09:00", 25)):
            plan = calendar.resolve(civil(start))
            rows = plan["occurrences"]
            self.assertEqual(timestamp(rows[1]["due_at"]) - timestamp(rows[0]["due_at"]), gap * 3600000000)
            self.assertTrue(all("T09:00:00" in row["local_at"] for row in rows))
            self.assertEqual(timing(civil(start))[1][1], timestamp(rows[1]["due_at"]))

    def test_missing_hour_skipped_without_replacement_or_utc_invention(self):
        plan = calendar.resolve(civil("2026-03-28T02:30"))
        self.assertEqual([r["number"] for r in plan["occurrences"]], [1, 2])
        self.assertEqual(plan["skipped"], [{"local_at": "2026-03-29T02:30", "reason": "nonexistent_local_time"}])
        self.assertTrue(plan["occurrences"][-1]["local_at"].startswith("2026-03-30"))
        with self.assertRaisesRegex(calendar.CalendarError, "fällt"):
            calendar.resolve(civil("2026-03-29T02:30", frequency="once", count=1))

    def test_fold_selects_exactly_one_of_two_offsets(self):
        a = calendar.resolve(civil("2026-10-25T02:30", frequency="once", count=1))
        b = calendar.resolve(civil("2026-10-25T02:30", frequency="once", count=1, ambiguous="later"))
        self.assertEqual(a["occurrences"][0]["due_at"], "2026-10-25T00:30:00Z")
        self.assertEqual(b["occurrences"][0]["due_at"], "2026-10-25T01:30:00Z")
        self.assertTrue(a["occurrences"][0]["ambiguous"])
        self.assertNotEqual(a["sha256"], b["sha256"])

    def test_half_hour_dst_and_skipped_civil_day(self):
        value = civil("2026-04-05T01:45", timezone="Australia/Lord_Howe", frequency="once", count=1)
        first = timing(value)[0][1]
        second = timing(value | {"ambiguous": "later"})[0][1]
        self.assertEqual(second - first, 1800000000)
        plan = calendar.resolve(civil("2011-12-29T09:00", timezone="Pacific/Apia"))
        self.assertEqual(plan["skipped"][0]["local_at"], "2011-12-30T09:00")

    def test_weekly_weekday_and_utc_zone_are_independent_of_host_timezone(self):
        value = civil("2026-10-21T09:00", frequency="weekly", timezone="UTC")
        rows = calendar.resolve(value)["occurrences"]
        self.assertEqual([r["due_at"] for r in rows], ["2026-10-21T09:00:00Z", "2026-10-28T09:00:00Z", "2026-11-04T09:00:00Z"])
        with patch.dict("os.environ", {"TZ": "America/New_York"}):
            self.assertEqual(calendar.resolve(value)["occurrences"], rows)

    def test_bounds_types_and_paths_fail_closed(self):
        changes = [{"count": x} for x in (True, 0, 33, "4", None)]
        changes += [{"grace_seconds": x} for x in (True, 0, 86401)]
        changes += [{"timezone": x} for x in ("../etc/passwd", "/etc/passwd", "Europe/..", "NoSuch/Zone", None)]
        changes += [{"local_start": x} for x in ("2026-10-24", "2026-02-30T09:00", "2026-10-24T09:00Z", "0001-01-01T00:00", "1969-01-01T12:00", "9999-12-31T12:00")]
        changes += [{"frequency": "monthly"}, {"frequency": "once"}, {"ambiguous": "both"}, {"nonexistent": "guess"}, {"unknown": 1}]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(calendar.CalendarError):
                calendar.resolve(civil(**change))

    def test_version_receipt_fingerprints_input_and_timezone_bytes(self):
        value = civil()
        original = copy.deepcopy(value)
        one = calendar.resolve(value)
        self.assertEqual(value, original)
        self.assertEqual(one, calendar.resolve(value))
        self.assertEqual(len(one["zone_sha256"]), 64)
        tz, _ = calendar.zone(value["timezone"])
        with patch.object(calendar, "zone", return_value=(tz, "a" * 64)):
            two = calendar.resolve(value)
        self.assertEqual(one["occurrences"], two["occurrences"])
        self.assertNotEqual(one["sha256"], two["sha256"])


class CalendarExecutionTests(unittest.TestCase):
    setUp = support.ScheduleTests.setUp
    tearDown = support.ScheduleTests.tearDown
    open = support.ScheduleTests.open
    close = support.ScheduleTests.close
    status = support.ScheduleTests.status
    notifications = support.ScheduleTests.notifications

    def plan(self, value, **changes):
        preview = calendar.resolve(value)
        return {"idempotency_key": "calendar-test", "request": "Hello", "timing": value,
                "timing_sha256": preview["sha256"], "notify": "always", **changes}

    def test_unknown_capacity_cannot_authorize_an_occurrence(self):
        from framex import Client
        from framex_agents.schedules import POLICY
        source = POLICY.read_text() + '''
        schedule[timer#active -> true].
        clock[timer#now -> 10].
        prior[timer#state -> "none"; timer#uncertain -> false].
        entry[timer#state -> "pending"; timer#due -> 10; timer#expires -> 20;
            timer#compatible -> true; timer#queueSpace -> true; timer#workspaceClear -> true].
        '''
        with Client(support.BINARY) as client:
            client.load(source)
            self.assertEqual(client.query('entry[timer#next -> ?Next]').get("bindings", []), [])
            client.load(source + 'entry[timer#admissionSpace -> true].')
            self.assertIn("issued", str(client.query('entry[timer#next -> ?Next]')))

    def test_restart_uses_persisted_dates_without_timezone_reinterpretation(self):
        self.now = timestamp("2026-10-24T00:00:00Z")
        svc = self.open()
        payload = self.plan(civil())
        accepted = svc.scheduler.create("alice", payload)
        before = self.status(accepted)
        self.close()
        svc = self.open()
        with patch.object(calendar, "resolve", side_effect=AssertionError("must not reinterpret")):
            self.assertTrue(svc.scheduler.create("alice", payload)["duplicate"])
            self.now = timestamp("2026-10-24T07:00:00Z")
            self.assertTrue(svc.work_once())
        self.assertEqual(self.status(accepted)["occurrences"][1]["due_at"], before["occurrences"][1]["due_at"])
        self.assertFalse(svc.work_once())
        self.close()
        svc = self.open()
        self.now = timestamp("2026-10-25T08:00:00Z")
        self.assertTrue(svc.work_once())
        self.assertFalse(svc.work_once())
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
            snapshot = json.loads(db.execute("SELECT snapshot FROM schedule_jobs").fetchone()[0])
            self.assertEqual(snapshot["schedule_timing"]["sha256"], payload["timing_sha256"])

    def test_missed_windows_expire_after_restart_without_burst_or_duplicate(self):
        svc = self.open()
        receipt = svc.scheduler.create("alice", self.plan(civil("2026-09-27T09:00")))
        self.close()
        self.now = timestamp("2026-09-29T07:30:00Z")
        svc = self.open()
        self.assertFalse(svc.work_once())
        self.assertFalse(svc.work_once())
        self.assertTrue(svc.work_once())
        self.assertFalse(svc.work_once())
        self.assertEqual([e["state"] for e in self.status(receipt)["occurrences"]], ["expired", "expired", "finished"])
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_stale_preview_rejected_atomically_and_cancel_survives_restart(self):
        svc = self.open()
        value = self.plan(civil())
        with self.assertRaises(Conflict):
            svc.scheduler.create("alice", value | {"timing_sha256": "0" * 64})
        self.assertEqual(svc.scheduler.listing("alice")["schedules"], [])
        receipt = svc.scheduler.create("alice", value)
        svc.scheduler.cancel("alice", receipt["schedule"])
        self.close()
        svc = self.open()
        self.now = timestamp("2026-10-25T08:00:00Z")
        self.assertFalse(svc.work_once())
        self.assertTrue(all(x["state"] == "cancelled" for x in self.status(receipt)["occurrences"]))


if __name__ == "__main__":
    unittest.main()
