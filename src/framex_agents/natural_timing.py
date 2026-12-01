"""A bounded German timing vocabulary, with native preview/clarification decisions.

No model call, effects, grants or semantic guesses. Unsupported phrases stay open.
Calendar conversion remains in the existing pinned timezone adapter.
"""
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re

from framex import Client
from framex.tools import decode, literal
from .calendar import CalendarError, resolve, zone
from .runtime import encode
from .schedules import timestamp

VERSION = 'praxis-natural-timing-1'
POLICY = Path(__file__).parent / 'policies/natural-timing.fx'
DAYS = ['montag', 'dienstag', 'mittwoch', 'donnerstag', 'freitag', 'samstag', 'sonntag']
DATE = r'(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})'
PHRASE = re.compile(r'(?P<start>heute|morgen|übermorgen|am ' + DATE + r'|täglich|jeden (?:' + '|'.join(DAYS) + r')) um '
                    r'(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?(?: uhr)?(?: ab (?P<date>' + DATE + r'))?'
                    r'(?:(?:, | )(?:für )?(?P<count>\d{1,3}) (?:termine|mal))?[.!]?')


def day(text):
    try:
        return datetime.strptime(text, '%d.%m.%Y' if '.' in text else '%Y-%m-%d').date()
    except ValueError:
        raise CalendarError('Dieses Datum ist ungültig. Bitte den ersten Termin vollständig angeben.') from None


def interpret(binary, value, reference_us):
    if (not isinstance(value, dict) or set(value) != {'text', 'timezone', 'ambiguous', 'grace_seconds'}
            or not isinstance(value['text'], str) or not 1 <= len(value['text'].encode()) <= 512
            or type(reference_us) is not int):
        raise CalendarError('Bitte eine kurze Zeitangabe mit Zeitzone eingeben.')
    tz, _ = zone(value['timezone'])
    now = datetime.fromtimestamp(reference_us / 1000000, timezone.utc).astimezone(tz)
    match = PHRASE.fullmatch(' '.join(value['text'].casefold().strip().split()))
    facts = {'understood': bool(match), 'complete': False, 'calendarValid': False, 'future': False}
    notice = 'Diese Zeitangabe wird noch nicht eindeutig verstanden. Zum Beispiel: „morgen um 10 Uhr“ oder „jeden Montag um 09:00, 4 Termine“. Alternativ die Datumsfelder verwenden.'
    calendar = None
    if match:
        start, count = match['start'], match['count']
        repeating = start == 'täglich' or start.startswith('jeden ')
        if repeating and count is None:
            notice = 'Wie viele Termine sollen es sein? Bitte 1 bis 32 Termine angeben; es wird kein unbegrenzter Zeitplan angelegt.'
        else:
            facts['complete'] = True
            try:
                count = int(count) if count else 1
                chosen = day(match['date']) if match['date'] else now.date()
                frequency = 'daily' if start == 'täglich' else 'weekly' if repeating else 'once'
                if repeating and start.startswith('jeden '):
                    weekday = DAYS.index(start.removeprefix('jeden '))
                    if match['date'] and chosen.weekday() != weekday:
                        raise CalendarError('Wochentag und Startdatum widersprechen sich. Bitte beides abgleichen.')
                    chosen += timedelta(days=(weekday - chosen.weekday()) % 7)
                if not repeating:
                    if match['date']:
                        raise CalendarError('Bei einem einzelnen Termin bitte nur ein Datum angeben.')
                    chosen = day(start.removeprefix('am ')) if start.startswith('am ') else now.date() + timedelta(days={'heute': 0, 'morgen': 1, 'übermorgen': 2}[start])
                local = datetime.combine(chosen, datetime.min.time()).replace(hour=int(match['hour']), minute=int(match['minute'] or 0))
                if repeating and not match['date'] and local <= now.replace(tzinfo=None):
                    local += timedelta(days=7 if frequency == 'weekly' else 1)
                timing = {'kind': 'calendar', 'local_start': local.isoformat(timespec='minutes'),
                          'timezone': value['timezone'], 'frequency': frequency, 'count': count,
                          'ambiguous': value['ambiguous'], 'nonexistent': 'skip', 'grace_seconds': value['grace_seconds']}
                calendar = resolve(timing)
                facts['calendarValid'] = True
                facts['future'] = timestamp(calendar['occurrences'][0]['due_at']) > reference_us
                notice = 'Bitte die konkreten Termine prüfen. Noch ist nichts aktiviert.' if facts['future'] else 'Der erste Termin liegt bereits in der Vergangenheit. Bitte einen zukünftigen Termin wählen.'
            except (ValueError, OverflowError) as exc:
                notice = str(exc) if isinstance(exc, CalendarError) else 'Uhrzeit oder Datum ist ungültig. Bitte die Eingabe prüfen.'
    program = POLICY.read_text() + '\ntiming[' + '; '.join(f'timing#{key} -> {literal(item)}' for key, item in facts.items()) + '].\n'
    with Client(binary, request_timeout=5) as client:
        client.load(program)
        rows = client.query('timing[timing#status -> ?Status]').get('bindings', [])
        status = decode(rows[0]['Status']) if len(rows) == 1 else 'unknown'
        proof = client.explain('timing[timing#status -> ' + literal(status) + ']')
    result = {'version': VERSION, 'input': value, 'reference_us': reference_us, 'status': status, 'notice': notice,
              'calendar': calendar if status == 'preview' else None, 'program': program, 'proof': proof,
              'scope': 'Bounded German phrases, no general language interpretation. Preview only; existing exact calendar consent is required.'}
    return result | {'sha256': hashlib.sha256(encode(result).encode()).hexdigest()}


def verify(binary, value, calendar, now_us):
    if not isinstance(value, dict) or set(value) != {'input', 'reference_us', 'sha256'}:
        raise CalendarError('Die Zeitangabe benötigt eine unveränderte Vorschau.')
    reference = value['reference_us']
    if type(reference) is not int or not 0 <= now_us - reference <= 300000000:
        raise CalendarError('Die Zeitvorschau ist älter als fünf Minuten. Bitte erneut anzeigen.')
    result = interpret(binary, value['input'], reference)
    if result['status'] != 'preview' or result['calendar'] != calendar or result['sha256'] != value['sha256']:
        raise CalendarError('Zeitangabe und angezeigte Termine passen nicht mehr zusammen. Bitte erneut anzeigen.')
    return result
