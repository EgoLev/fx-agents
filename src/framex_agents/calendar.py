"""Bounded civil-time conversion. Execution decisions remain in schedules.fx."""
from datetime import datetime, timedelta, timezone
import hashlib
from importlib import resources
from io import BytesIO
from pathlib import Path
import re
from zoneinfo import TZPATH, ZoneInfo

from .runtime import encode

VERSION = "praxis-calendar-1"


class CalendarError(ValueError):
    """Safe, user-facing input errors (never include filesystem/provider data)."""


def zone(key):
    if (not isinstance(key, str) or len(key) > 100 or
            not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", key)):
        raise CalendarError("Bitte eine bekannte Zeitzone wie Europe/Zurich auswählen.")
    # Construct from the exact bytes we fingerprint, bypassing ZoneInfo's cache.
    # No browser-supplied path can escape the timezone inventory.
    for base in TZPATH:
        path = Path(base) / key
        if path.is_file():
            data = path.read_bytes()
            break
    else:
        try:
            data = resources.files("tzdata.zoneinfo").joinpath(*key.split("/")).read_bytes()
        except (ModuleNotFoundError, FileNotFoundError, IsADirectoryError):
            raise CalendarError("Diese Zeitzone ist auf dem Server nicht verfügbar.") from None
    try:
        return ZoneInfo.from_file(BytesIO(data), key=key), hashlib.sha256(data).hexdigest()
    except ValueError:
        raise CalendarError("Diese Zeitzone ist auf dem Server nicht verfügbar.") from None


def resolve(value):
    from .schedules import timestamp, iso
    required = {"kind", "local_start", "timezone", "frequency", "count", "ambiguous", "nonexistent", "grace_seconds"}
    if not isinstance(value, dict) or set(value) != required or value["kind"] != "calendar":
        raise CalendarError("Kalenderplanung benötigt Datum, Uhrzeit, Zeitzone, Wiederholung und Zeitumstellungsregeln.")
    if not isinstance(value["local_start"], str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", value["local_start"]):
        raise CalendarError("Bitte Datum und Uhrzeit minutengenau angeben.")
    try:
        start = datetime.fromisoformat(value["local_start"])
    except ValueError:
        raise CalendarError("Dieses Datum oder diese Uhrzeit ist ungültig.") from None
    if not 1970 <= start.year <= 2100:
        raise CalendarError("Der Zeitplan muss zwischen 1970 und 2100 liegen.")
    frequency, count, grace = value["frequency"], value["count"], value["grace_seconds"]
    if frequency not in ("once", "daily", "weekly"):
        raise CalendarError("Bitte einmalig, täglich oder wöchentlich auswählen.")
    if type(count) is not int or not 1 <= count <= 32 or frequency == "once" and count != 1:
        raise CalendarError("Ein Zeitplan umfasst 1 bis 32 Termine; ein einmaliger Auftrag genau einen.")
    if type(grace) is not int or not 1 <= grace <= 86400:
        raise CalendarError("Das Nachholfenster muss zwischen einer Sekunde und 24 Stunden liegen.")
    if value["ambiguous"] not in ("earlier", "later") or value["nonexistent"] != "skip":
        raise CalendarError("Doppelte Uhrzeiten brauchen eine Auswahl; ausgefallene Uhrzeiten werden ausgelassen.")
    tz, zone_hash = zone(value["timezone"])
    rows, skipped = [], []
    for index in range(count):
        try:
            local = start + timedelta(days=index * (7 if frequency == "weekly" else 1))
        except OverflowError:
            raise CalendarError("Der Zeitplan muss zwischen 1970 und 2100 liegen.") from None
        candidates = {}
        for fold in (0, 1):
            aware = local.replace(tzinfo=tz, fold=fold)
            utc = aware.astimezone(timezone.utc)
            # Round-trip distinguishes missing wall times from real occurrences.
            if utc.astimezone(tz).replace(tzinfo=None) == local:
                candidates[utc] = aware
        if not candidates:
            skipped.append({"local_at": local.isoformat(timespec="minutes"), "reason": "nonexistent_local_time"})
            continue
        utc = sorted(candidates)[0 if value["ambiguous"] == "earlier" else -1]
        try:
            due = timestamp(utc.isoformat())
            expires = timestamp(iso(due + grace * 1000000))
        except (ValueError, OverflowError):
            raise CalendarError("Der Zeitplan muss zwischen 1970 und 2100 liegen.") from None
        rows.append({"number": len(rows) + 1, "local_at": candidates[utc].isoformat(),
                     "due_at": iso(due), "expires_at": iso(expires), "ambiguous": len(candidates) > 1})
    if not rows:
        raise CalendarError("Diese Uhrzeit fällt bei der Zeitumstellung aus. Bitte eine andere Uhrzeit wählen.")
    if timestamp(rows[-1]["expires_at"]) - timestamp(rows[0]["due_at"]) > 366 * 86400 * 1000000:
        raise CalendarError("Ein Zeitplan darf höchstens 366 Tage umfassen.")
    receipt = {"version": VERSION, "input": value, "zone_sha256": zone_hash,
               "occurrences": rows, "skipped": skipped}
    return receipt | {"sha256": hashlib.sha256(encode(receipt).encode()).hexdigest()}
