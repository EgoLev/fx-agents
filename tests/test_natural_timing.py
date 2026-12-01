"""German phrase conversion, native clarification and exact finite consent."""
import unittest
from copy import deepcopy

import test_service as support
from framex_agents.natural_timing import interpret, verify, POLICY
from framex_agents.calendar import CalendarError
from framex_agents.schedules import timestamp


class TimingTests(unittest.TestCase):
    def value(self, text):
        return {'text': text, 'timezone': 'Europe/Zurich', 'ambiguous': 'earlier', 'grace_seconds': 3600}

    def at(self, text, now='2026-10-01T12:00:00Z', **changes):
        return interpret(support.BINARY, self.value(text) | changes, timestamp(now))

    def test_day_relative_explicit_dates_and_weekday_are_exact_finite_previews(self):
        for text, expected, frequency, count in [('morgen um 10 Uhr', '2026-10-02T10:00', 'once', 1),
                ('am 05.10.2026 um 14:30', '2026-10-05T14:30', 'once', 1),
                ('jeden Montag um 09:00, 4 Termine', '2026-10-05T09:00', 'weekly', 4),
                ('täglich um 8 Uhr für 5 Termine', '2026-10-02T08:00', 'daily', 5)]:
            result = self.at(text)
            self.assertEqual(result['status'], 'preview', result)
            value = result['calendar']['input']
            self.assertEqual((value['local_start'], value['frequency'], value['count']), (expected, frequency, count))
            self.assertIn('Derived by rule', result['proof'])

    def test_missing_count_unsupported_and_contradictory_dates_never_preview(self):
        for text in ['jeden Montag um 9 Uhr', 'irgendwann nächste Woche', 'jeden Monat am Ersten',
                     'jeden Montag um 9 ab 06.10.2026, 4 Termine', 'morgen um 25 Uhr',
                     'heute um 9 Uhr', 'morgen um 10 Uhr, 4 Termine', 'täglich um 10, 100 Termine']:
            result = self.at(text)
            self.assertEqual(result['status'], 'clarify', (text, result))
            self.assertIsNone(result['calendar'])

    def test_dst_skip_and_explicit_second_fold(self):
        result = self.at('täglich um 02:30 ab 28.03.2026, 3 Termine', now='2026-03-01T00:00:00Z')
        self.assertEqual(len(result['calendar']['occurrences']), 2)
        self.assertEqual(len(result['calendar']['skipped']), 1)
        first = self.at('am 25.10.2026 um 02:30')
        second = self.at('am 25.10.2026 um 02:30', ambiguous='later')
        self.assertEqual(timestamp(second['calendar']['occurrences'][0]['due_at']) - timestamp(first['calendar']['occurrences'][0]['due_at']), 3600000000)

    def test_exact_recheck_and_expired_preview_refuse_activation(self):
        result = self.at('morgen um 10 Uhr')
        claim = {key: result[key] for key in ('input', 'reference_us', 'sha256')}
        self.assertEqual(verify(support.BINARY, claim, result['calendar'], result['reference_us'] + 1000000), result)
        with self.assertRaises(CalendarError):
            verify(support.BINARY, claim, result['calendar'], result['reference_us'] + 301000000)
        changed = deepcopy(claim); changed['input']['text'] = 'morgen um 11 Uhr'
        with self.assertRaises(CalendarError):
            verify(support.BINARY, changed, result['calendar'], result['reference_us'])

    def test_missing_native_observations_do_not_approve(self):
        from framex import Client
        with Client(support.BINARY) as client:
            client.load(POLICY.read_text() + '\ntiming[timing#understood -> true].')
            self.assertEqual(client.query('timing[timing#status -> "preview"]')['status'], 'unknown')


if __name__ == '__main__':
    unittest.main()
