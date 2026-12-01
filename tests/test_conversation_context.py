"""Fifty real native turns, restart, exact sources and no inherited authority."""
import json
import unittest
from unittest.mock import patch

import test_service as support
from framex_agents import conversation_context as context
from framex_agents.runtime import encode


class ContextTests(unittest.TestCase):
    setUp = support.ServiceTests.setUp
    close = support.ServiceTests.close
    open = support.ServiceTests.open
    submit = support.ServiceTests.submit

    def test_fifty_native_turns_restart_open_obligation_sources_and_fresh_grants(self):
        open_request = 'Keep this open: which room should we use?'
        fixtures = {open_request: [support.first({'kind': 'ask', 'text': 'Which room?'})]}
        requests = [open_request] + ['Turn ' + str(i) + ': ' + 'historical text ' * 70 for i in range(1, 49)] + ['Correction: the room is B-12, never A-11.']
        for request in requests[1:]:
            fixtures[request] = support.answer('Recorded explanation. ' * 70)
        self.open(fixtures)
        previous = None
        for index, request in enumerate(requests):
            payload = {'conversation': previous['conversation'], 'after': previous['message']} if previous else {}
            previous = self.submit(request, key='turn' + str(index), options={'allow_write': index == 0}, **payload)
            self.service.work_once()
            status = self.service.status('alice', previous['message'])
            self.assertEqual(status['execution_status'], 'finished', status)
            if index == 25:
                self.close(); self.open(fixtures)
        final = context.view(self.service, 'alice', previous['message'])
        self.assertEqual(len(final['sources']), 49)
        self.assertTrue(any(item['projection'] == 'excerpt' for item in final['sources']))
        self.assertEqual(final['sources'][0]['projection'], 'full')
        projected = context.model_view(final)
        self.assertLess(len(encode(projected).encode()), 6000)
        self.assertEqual(projected['record_sha256'], final['sha256'])
        self.assertEqual(projected['sources'][0][0], 'history:1')
        with self.service.connect() as db:
            config = json.loads(db.execute('SELECT config FROM assistant_tasks WHERE task=?', (status['task'],)).fetchone()[0])
            self.assertNotIn('workspace.create', config['capability_grants'])
            self.assertEqual(config['conversation'][0]['text'], open_request)
            self.assertLessEqual(len(encode(config['conversation']).encode()), 48000)
            counts = db.execute('SELECT COUNT(*) FROM calls').fetchone()[0]
        source_id = final['sources'][1]['message']
        source = context.view(self.service, 'alice', previous['message'], source_id)
        self.assertEqual(source['source']['request'], requests[1])
        self.close(); self.open(fixtures)
        self.assertEqual(context.view(self.service, 'alice', previous['message']), final)
        with self.service.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM calls').fetchone()[0], counts)
        from framex_agents.service import NotFound
        with self.assertRaises(NotFound):
            context.view(self.service, 'bob', previous['message'], source_id)

    def test_recent_correction_source_tamper_and_binding_tamper(self):
        self.open({'Old': support.answer('Old value'), 'Correction': support.answer('New value')})
        first = self.submit('Old'); self.service.work_once()
        second = self.submit('Correction', key='two', conversation=first['conversation'], after=first['message']); self.service.work_once()
        result = context.view(self.service, 'alice', second['message'])
        with self.service.connect() as db:
            db.execute('UPDATE service_messages SET result=? WHERE id=?', (encode({'status': 'completed', 'answer': 'Changed'}), first['message'])); db.commit()
        from framex_agents.service import Conflict
        with self.assertRaises(Conflict):
            context.view(self.service, 'alice', second['message'], first['message'])
        with self.assertRaises(ValueError):
            context.validate(result, [{'role': 'user', 'text': 'Invented'}])

    def test_open_obligations_cannot_be_silently_truncated_and_missing_facts_stay_unknown(self):
        from framex import Client
        with Client(support.BINARY) as client:
            client.load(context.POLICY.read_text() + '\nx[history#compact -> true; history#recent -> false].')
            self.assertEqual(client.query('x[history#projection -> "excerpt"]')['status'], 'unknown')
        self.open()
        accepted = self.submit(); self.service.work_once()
        with self.service.connect() as db:
            row = db.execute('SELECT seq FROM service_messages WHERE id=?', (accepted['message'],)).fetchone()
            large = {'message': accepted['message'], 'task': None, 'conversation': accepted['conversation'], 'seq': 1,
                     'request': 'X' * 48001, 'answer': '', 'workflow_status': 'awaiting_user', 'execution_status': 'finished',
                     'contract': {'mode': 'files', 'paths': ['pending.md']}, 'uncertain': False}
            with patch.object(context, 'source', return_value=large):
                with self.assertRaisesRegex(ValueError, 'no obligation'):
                    context.build(db, 'alice', accepted['conversation'], row[0] + 1, support.BINARY)


if __name__ == '__main__':
    unittest.main()
