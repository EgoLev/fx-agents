"""Owner-scoped activity pages over actual native schedule outcomes."""
import json
import unittest

import test_schedules as support
import test_web as web
from framex_agents.web import ActivityViews
from framex_agents.schedules import iso


class ActivityTests(unittest.TestCase):
    setUp = support.ScheduleTests.setUp
    close = support.ScheduleTests.close
    open = support.ScheduleTests.open
    payload = support.ScheduleTests.payload
    request = web.WebTests.request
    http = web.WebTests.http

    def test_schedule_projection_retains_grants_timing_and_native_links(self):
        svc = self.open()
        views = ActivityViews(svc)
        original = self.payload(count=2, allow_write=True)
        receipt = svc.scheduler.create('alice', original)
        before = views.schedule('alice', receipt['schedule'])
        self.assertEqual(before['options'], original['options'])
        self.assertEqual(before['timing'], original['timing'])
        self.assertIsNone(before['occurrences'][0]['conversation'])
        self.assertIsNone(before['occurrences'][0]['notification'])
        svc.work_once()
        after = views.schedule('alice', receipt['schedule'])
        entry = after['occurrences'][0]
        self.assertEqual(entry['outcome']['workflow_status'], 'completed')
        self.assertEqual(svc.conversation('alice', entry['conversation'])['tail'], entry['message'])
        self.assertEqual(svc.scheduler.notification('alice', entry['notification'])['delivery_status'], 'pending')
        self.assertEqual(after['occurrences'][1]['state'], 'pending')
        base = self.http()
        self.assertEqual(self.request(base, '/v1/ui/schedules/' + receipt['schedule'])[1], after)
        self.assertEqual(self.request(base, '/v1/ui/schedules/' + '0' * 32)[0], 404)
        for secret in ('snapshot', 'runtime_hash', 'provider', str(self.workspace)):
            self.assertNotIn(secret, json.dumps(after))

    def test_schedule_pagination_uses_owned_cursor_and_breaks_timestamp_ties(self):
        svc = self.open()
        receipts = []
        for n in range(35):
            item = svc.scheduler.create('alice', self.payload(key=f'job-{n}', delay=600))
            receipts.append(item['schedule'])
            svc.scheduler.cancel('alice', item['schedule'])
        base = self.http()
        first = self.request(base, '/v1/ui/schedules')[1]
        second = self.request(base, '/v1/ui/schedules/before/' + first['next_before'])[1]
        self.assertEqual(len(first['schedules']), 32)
        self.assertEqual(len(second['schedules']), 3)
        self.assertIsNone(second['next_before'])
        self.assertEqual([r['schedule'] for r in first['schedules'] + second['schedules']], sorted(receipts, reverse=True))
        self.assertTrue(all(r['unsettled'] == 0 and not r['active'] for r in first['schedules']))
        self.assertEqual(self.request(base, '/v1/ui/schedules/before/' + '0' * 32)[0], 404)

    def test_notification_pages_keep_pending_and_acknowledged_separate(self):
        svc = self.open()
        # Native expiry creates real notices without model calls. Equal times
        # exercise the identifier tie-breaker; no synthetic SQL state injection.
        ids = []
        for n in range(35):
            item = svc.scheduler.create('alice', self.payload(key=f'expired-{n}', delay=-2, grace=1))
            svc.work_once()
            notice = ActivityViews(svc).schedule('alice', item['schedule'])['occurrences'][0]['notification']
            ids.append(notice)
        base = self.http()
        first = self.request(base, '/v1/ui/notifications/pending')[1]
        self.assertEqual(first['pending_count'], 35)
        second = self.request(base, '/v1/ui/notifications/pending/before/' + first['next_before'])[1]
        self.assertEqual([n['notification'] for n in first['notifications'] + second['notifications']], sorted(ids, reverse=True))
        self.assertIsNone(second['next_before'])
        for identifier in ids[:2]:
            self.request(base, '/v1/notifications/' + identifier + '/ack', {})
        acknowledged = self.request(base, '/v1/ui/notifications/acknowledged')[1]
        self.assertEqual(acknowledged['pending_count'], 33)
        self.assertEqual({n['notification'] for n in acknowledged['notifications']}, set(ids[:2]))
        self.assertTrue(all(n['execution_status'] == 'expired' and n['workflow_status'] is None for n in acknowledged['notifications']))
        # A cursor remains usable after that entry is acknowledged.
        cursor = first['next_before']
        svc.scheduler.notification('alice', cursor, acknowledge=True)
        self.assertEqual(self.request(base, '/v1/ui/notifications/pending/before/' + cursor)[0], 200)

    def test_reading_activity_neither_acknowledges_nor_repeats_a_task(self):
        svc = self.open()
        receipt = svc.scheduler.create('alice', self.payload())
        svc.work_once()
        views = ActivityViews(svc)
        notice = views.schedule('alice', receipt['schedule'])['occurrences'][0]['notification']
        base = self.http()
        for _ in range(3):
            self.request(base, '/v1/ui/schedules')
            self.request(base, '/v1/ui/schedules/' + receipt['schedule'])
            self.request(base, '/v1/ui/notifications/pending')
            result = self.request(base, '/v1/notifications/' + notice)[1]
            self.assertEqual(result['delivery_status'], 'pending')
        self.assertEqual(result['payload']['outcome']['answer'], 'Recorded answer')
        self.assertEqual(result['payload']['due_at'], iso(self.now))
        with svc.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM schedule_events WHERE kind='notification_acknowledged'").fetchone()[0], 0)
        self.assertFalse(svc.work_once())


if __name__ == '__main__':
    unittest.main()
