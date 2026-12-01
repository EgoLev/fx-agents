"""Finite persisted timers and a local acknowledged inbox, governed by FrameX."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid

from framex import Client
from framex.tools import decode, literal
from .runtime import encode

POLICY = Path(__file__).parent / "policies/schedules.fx"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
FINAL = {"finished", "stopped", "failed", "rejected", "expired", "needs_resolution"}


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
        raise ValueError("timestamps need an explicit UTC offset, seconds and at most six fractional digits")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    delta = parsed.astimezone(timezone.utc) - EPOCH
    result = (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
    if not 0 <= result <= 4102444800000000:
        raise ValueError("schedule timestamps must be between 1970 and 2100")
    return result


def iso(value):
    return (EPOCH + timedelta(microseconds=value)).isoformat().replace("+00:00", "Z")


def timing(value):
    if isinstance(value, dict) and value.get("kind") == "calendar":
        from .calendar import resolve
        return calendar_rows(resolve(value))
    if not isinstance(value, dict) or set(value) - {"at", "count", "interval_seconds", "grace_seconds"} or "at" not in value:
        raise ValueError("timing needs at; optionally count, interval_seconds and grace_seconds")
    at = timestamp(value["at"])
    count, interval, grace = value.get("count", 1), value.get("interval_seconds", 0), value.get("grace_seconds", 3600)
    if type(count) is not int or not 1 <= count <= 32:
        raise ValueError("a schedule has 1..32 occurrences")
    if type(interval) is not int or (count == 1 and interval != 0) or (count > 1 and not 60 <= interval <= 2592000):
        raise ValueError("repetition requires an interval of 60..2592000 seconds; a single occurrence uses zero")
    if type(grace) is not int or not 1 <= grace <= 86400:
        raise ValueError("grace_seconds must be 1..86400")
    rows = [(n + 1, at + n * interval * 1000000, at + (n * interval + grace) * 1000000) for n in range(count)]
    if rows[-1][2] > 4102444800000000 or rows[-1][2] - at > 366 * 86400 * 1000000:
        raise ValueError("schedule horizon must not exceed 366 days or year 2100")
    return rows


def calendar_rows(receipt):
    return [(item["number"], timestamp(item["due_at"]), timestamp(item["expires_at"]))
            for item in receipt["occurrences"]]


def install(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS schedule_jobs (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, delivery_key TEXT NOT NULL, payload TEXT NOT NULL,
        payload_hash TEXT NOT NULL, snapshot TEXT NOT NULL, policy TEXT NOT NULL, active INTEGER NOT NULL,
        last_fingerprint TEXT, created INTEGER NOT NULL, UNIQUE(owner,delivery_key));
      CREATE TABLE IF NOT EXISTS schedule_occurrences (
        schedule TEXT NOT NULL, number INTEGER NOT NULL, due INTEGER NOT NULL, expires INTEGER NOT NULL,
        state TEXT NOT NULL, message TEXT UNIQUE, waiting TEXT, outcome TEXT, fingerprint TEXT, notified INTEGER,
        PRIMARY KEY(schedule,number));
      CREATE TABLE IF NOT EXISTS schedule_events (
        seq INTEGER PRIMARY KEY, schedule TEXT NOT NULL, number INTEGER, kind TEXT NOT NULL,
        payload TEXT NOT NULL, created INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS schedule_notifications (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, schedule TEXT NOT NULL, number INTEGER NOT NULL,
        payload TEXT NOT NULL, evidence TEXT NOT NULL, created INTEGER NOT NULL, acknowledged INTEGER,
        UNIQUE(schedule,number));
    """)


def project(binary, job, entry, now, *, predecessor_state="none", predecessor_uncertain=False, **observations):
    fields = {"state": entry["state"], "due": entry["due"], "expires": entry["expires"],
              "compatible": True, "queueSpace": True, "workspaceClear": True, "admissionSpace": True,
              "hasOutcome": False, "previousKnown": job["last_fingerprint"] is not None,
              "previousFingerprint": job["last_fingerprint"] or "", "fingerprint": "", **observations}
    source = job["policy"] + "\nentry[" + "; ".join(f"timer#{k} -> {literal(v)}" for k, v in fields.items()) + "].\n"
    mode = json.loads(job["payload"]).get("notify", "changes")
    source += f'schedule[timer#active -> {literal(bool(job["active"]))}; timer#notifyMode -> {literal(mode)}].\n'
    source += f"clock[timer#now -> {now}].\n"
    source += f"prior[timer#state -> {literal(predecessor_state)}; timer#uncertain -> {literal(predecessor_uncertain)}].\n"
    result, proofs = {}, {}
    with Client(binary, request_timeout=5) as client:
        client.load(source)
        for field in ("gate", "next", "notify", "waiting"):
            values = [decode(r["Value"]) for r in client.query(f"entry[timer#{field} -> ?Value]").get("bindings", [])]
            if field != "waiting" and len(values) > 1:
                raise ValueError("ambiguous native scheduling decision")
            result[field] = sorted(values) if field == "waiting" else values[0] if values else None
            if field != "waiting" and values:
                proofs[field] = client.explain(f"entry[timer#{field} -> {literal(values[0])}]")
    return result, {"program": source, "program_sha256": hashlib.sha256(source.encode()).hexdigest(), "proofs": proofs}


class Scheduler:
    def __init__(self, service):
        self.service = service

    def event(self, db, job, number, kind, payload):
        db.execute("INSERT INTO schedule_events(schedule,number,kind,payload,created) VALUES(?,?,?,?,?)",
                   (job, number, kind, encode(payload), self.service.clock()))

    def owned(self, db, owner, identifier):
        from .service import NotFound
        row = db.execute("SELECT * FROM schedule_jobs WHERE id=? AND owner=?", (identifier, owner)).fetchone()
        if row is None:
            raise NotFound("unknown schedule")
        return row

    def create(self, owner, payload):
        from .service import Conflict, token_id, request_text
        if not isinstance(payload, dict) or set(payload) - {"idempotency_key", "request", "options", "timing", "notify", "delivery", "timing_sha256", "standing_grant", "timing_interpretation"}:
            raise ValueError("unsupported schedule fields")
        key = token_id(payload.get("idempotency_key"))
        request_text(payload.get("request"))
        if payload.get("notify", "changes") not in {"changes", "always"}:
            raise ValueError("notify must be changes or always")
        with self.service.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.service.closing.is_set():
                raise Conflict("service is shutting down")
            old = db.execute("SELECT * FROM schedule_jobs WHERE owner=? AND delivery_key=?", (owner, key)).fetchone()
            if old:
                if old["payload_hash"] != digest(payload):
                    raise Conflict("idempotency key already names a different schedule")
                return {"schedule": old["id"], "duplicate": True}
            # Replay must not reinterpret a previously admitted civil date with
            # changed timezone data, nor recheck an already consumed daily quota.
            raw = payload.get("timing")
            calendar = None
            if isinstance(raw, dict) and raw.get("kind") == "calendar":
                from .calendar import resolve
                calendar = resolve(raw)
                dates = calendar_rows(calendar)
            else:
                dates = timing(raw)
            if "timing_sha256" in payload and (calendar is None or payload["timing_sha256"] != calendar["sha256"]):
                raise Conflict("Die Termin-Vorschau hat sich geändert. Bitte neu anzeigen und freigeben.")
            count = db.execute("SELECT COUNT(*) FROM schedule_jobs j WHERE EXISTS (SELECT 1 FROM schedule_occurrences o WHERE o.schedule=j.id AND o.state IN ('pending','issued'))").fetchone()[0]
            if count >= 32:
                raise Conflict("32 outstanding schedules already exist")
            snapshot = self.service.schedule_snapshot(db, owner, payload, calendar)
            if "timing_interpretation" in payload:
                from .natural_timing import verify
                snapshot["schedule_interpretation"] = verify(self.service.binary, payload["timing_interpretation"], calendar, self.service.clock())
            if calendar is not None:
                snapshot["schedule_timing"] = calendar
            if "delivery" in payload:
                snapshot["delivery"] = self.service.delivery.bind(owner, payload["delivery"])
            identifier = uuid.uuid4().hex
            db.execute("INSERT INTO schedule_jobs VALUES(?,?,?,?,?,?,?,1,NULL,?)",
                       (identifier, owner, key, encode(payload), digest(payload), encode(snapshot), POLICY.read_text(), self.service.clock()))
            db.executemany("INSERT INTO schedule_occurrences VALUES(?,?,?,?, 'pending',NULL,NULL,NULL,NULL,NULL)",
                           [(identifier, *row) for row in dates])
            self.event(db, identifier, None, "accepted", {"owner": owner, "payload_sha256": digest(payload),
                       "occurrences": len(dates), "timing_sha256": calendar["sha256"] if calendar else None})
            db.commit()
        self.service.wake.set()
        return {"schedule": identifier, "duplicate": False}

    def status(self, owner, identifier):
        with self.service.connect() as db:
            job = self.owned(db, owner, identifier)
            entries = [dict(row) for row in db.execute("SELECT * FROM schedule_occurrences WHERE schedule=? ORDER BY number", (identifier,))]
            for item in entries:
                item["due_at"], item["expires_at"] = iso(item.pop("due")), iso(item.pop("expires"))
                item["waiting"] = json.loads(item["waiting"]) if item["waiting"] else []
                item["outcome"] = json.loads(item["outcome"]) if item["outcome"] else None
                # Large answers and full native evidence are read through the message/inbox routes.
                if item["outcome"]:
                    item["outcome"].pop("answer", None)
            return {"schedule": identifier, "active": bool(job["active"]), "request": json.loads(job["payload"])["request"],
                    "notify": json.loads(job["payload"]).get("notify", "changes"),
                    "delivery": json.loads(job["payload"]).get("delivery"), "occurrences": entries}

    def listing(self, owner):
        with self.service.connect() as db:
            rows = [dict(row) for row in db.execute("SELECT id,active,created FROM schedule_jobs WHERE owner=? ORDER BY created DESC,id DESC LIMIT 33", (owner,))]
        return {"schedules": rows[:32], "older_available": len(rows) > 32}

    def gate(self, db, message):
        entry = db.execute("SELECT * FROM schedule_occurrences WHERE message=?", (message,)).fetchone()
        if entry is None:
            return "ready", None
        job = db.execute("SELECT * FROM schedule_jobs WHERE id=?", (entry["schedule"],)).fetchone()
        result, evidence = project(self.service.binary, job, entry, self.service.clock())
        return result["gate"], evidence

    def tick(self, db, current_runtime, current_engine):
        # One pending occurrence per schedule per sweep bounds work and avoids
        # one blocked workspace monopolizing the candidate page.
        jobs = db.execute("SELECT * FROM schedule_jobs j WHERE EXISTS (SELECT 1 FROM schedule_occurrences o WHERE o.schedule=j.id AND o.state='pending') ORDER BY created,id LIMIT 32").fetchall()
        for job in jobs:
            entry = db.execute("SELECT * FROM schedule_occurrences WHERE schedule=? AND state='pending' ORDER BY number LIMIT 1", (job["id"],)).fetchone()
            snapshot = json.loads(job["snapshot"])
            previous = db.execute("SELECT o.message,o.state,m.state AS message_state,m.task FROM schedule_occurrences o LEFT JOIN service_messages m ON m.id=o.message WHERE o.schedule=? AND o.number<? ORDER BY o.number DESC LIMIT 1",
                                  (job["id"], entry["number"])).fetchone()
            from .service import uncertain
            previous_state = (previous["message_state"] if previous["message"] else previous["state"]) if previous else "none"
            space = db.execute("SELECT COUNT(*) FROM service_messages WHERE state IN ('queued','running','needs_resolution')").fetchone()[0] < self.service.queue_limit
            result, evidence = project(self.service.binary, job, entry, self.service.clock(),
                compatible=self.service.compatible(job["owner"], snapshot, current_runtime, current_engine), queueSpace=space,
                admissionSpace=self.service.admission_available(db, job["owner"]),
                workspaceClear=self.service.workspace_clear(db, snapshot["workspace"]), predecessor_state=previous_state,
                predecessor_uncertain=uncertain(db, previous["task"]) if previous else False)
            state = result["next"]
            if state == "issued":
                payload = {"idempotency_key": "timer-" + uuid.uuid4().hex,
                           "request": json.loads(job["payload"])["request"], "options": snapshot["options"]}
                snapshot["trigger"] = {"kind": "schedule", "schedule": job["id"], "occurrence": entry["number"],
                                       "due_at": iso(entry["due"]), "expires_at": iso(entry["expires"])}
                message = self.service.enqueue(db, job["owner"], payload, snapshot, channel="local-timer")
                db.execute("UPDATE schedule_occurrences SET state='issued',message=?,waiting=NULL WHERE schedule=? AND number=?",
                           (message["message"], job["id"], entry["number"]))
            elif state:
                db.execute("UPDATE schedule_occurrences SET state=?,waiting=NULL WHERE schedule=? AND number=?", (state, job["id"], entry["number"]))
                self.outcome(db, job, entry, {"execution_status": state, "workflow_status": None, "answer": ""}, [])
            elif entry["waiting"] != encode(result["waiting"]):
                db.execute("UPDATE schedule_occurrences SET waiting=? WHERE schedule=? AND number=?", (encode(result["waiting"]), job["id"], entry["number"]))
            if state:
                self.event(db, job["id"], entry["number"], state, evidence)

    def complete(self, db, message, state):
        if state not in FINAL:
            return
        entry = db.execute("SELECT * FROM schedule_occurrences WHERE message=?", (message,)).fetchone()
        if entry is None or entry["outcome"] is not None:
            return
        job = db.execute("SELECT * FROM schedule_jobs WHERE id=?", (entry["schedule"],)).fetchone()
        row = db.execute("SELECT * FROM service_messages WHERE id=?", (message,)).fetchone()
        result = json.loads(row["result"]) if row["result"] else {}
        outcome = {"execution_status": state, "workflow_status": result.get("status"), "answer": result.get("answer", "")}
        observations = []
        for call in db.execute("SELECT request,reply FROM calls WHERE task=? ORDER BY rowid", (row["task"],)):
            request = json.loads(call["request"])
            if request["tool"] in {"_praxis_read", "_praxis_list", "_praxis_stat", "_praxis_write", "_praxis_edit", "_praxis_restore", "_praxis_verify", "_praxis_fetch", "_praxis_search", "_praxis_cite", "_praxis_find_files", "_praxis_find_conversations"}:
                reply = json.loads(call["reply"]) if call["reply"] else None
                if reply and request["tool"] == "_praxis_cite" and reply.get("ok"):
                    # Capture IDs differ on every occurrence; text/raw hashes and
                    # the complete attribution remain part of exact comparison.
                    reply["output"].pop("capture", None)
                observations.append({"request": request, "reply": {k: reply[k] for k in ("ok", "output", "error") if k in reply} if reply else None})
        self.outcome(db, job, entry, outcome, observations)
        db.execute("UPDATE schedule_occurrences SET state='finished' WHERE schedule=? AND number=?", (entry["schedule"], entry["number"]))

    def outcome(self, db, job, entry, outcome, observations):
        fingerprint = digest({"outcome": outcome, "observations": observations})
        decision, evidence = project(self.service.binary, job, entry, self.service.clock(), hasOutcome=True, fingerprint=fingerprint)
        notify = decision["notify"]
        if type(notify) is not bool:
            raise ValueError("native notification decision is missing")
        db.execute("UPDATE schedule_occurrences SET outcome=?,fingerprint=?,notified=? WHERE schedule=? AND number=?",
                   (encode(outcome), fingerprint, int(notify), job["id"], entry["number"]))
        db.execute("UPDATE schedule_jobs SET last_fingerprint=? WHERE id=?", (fingerprint, job["id"]))
        self.event(db, job["id"], entry["number"], "notification_decision", {"notify": notify, "fingerprint": fingerprint, "native": evidence})
        if notify:
            identifier = digest({"schedule": job["id"], "occurrence": entry["number"]})[:32]
            payload = {"notification": identifier, "schedule": job["id"], "occurrence": entry["number"], "message": entry["message"],
                       "due_at": iso(entry["due"]), "observed_at": iso(self.service.clock()), "outcome": outcome,
                       "observation_sha256": fingerprint, "comparison": "exact outcome and workspace observation equality; not semantic relevance"}
            db.execute("INSERT INTO schedule_notifications VALUES(?,?,?,?,?,?,?,NULL)",
                       (identifier, job["owner"], job["id"], entry["number"], encode(payload), encode(evidence), self.service.clock()))
            self.service.delivery.enqueue(db, job["owner"], payload, json.loads(job["snapshot"]))

    def cancel(self, owner, identifier):
        with self.service.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self.owned(db, owner, identifier)
            if job["active"]:
                db.execute("UPDATE schedule_jobs SET active=0 WHERE id=?", (identifier,))
                self.event(db, identifier, None, "cancelled", {"owner": owner})
            job = self.owned(db, owner, identifier)
            for entry in db.execute("SELECT * FROM schedule_occurrences WHERE schedule=? AND state IN ('pending','issued') ORDER BY number", (identifier,)).fetchall():
                if entry["message"]:
                    self.service.stop_in(db, owner, entry["message"], "Authenticated schedule cancellation")
                else:
                    result, evidence = project(self.service.binary, job, entry, self.service.clock())
                    if result["next"] != "cancelled":
                        raise ValueError("native cancellation was not derived")
                    db.execute("UPDATE schedule_occurrences SET state='cancelled',waiting=NULL WHERE schedule=? AND number=?", (identifier, entry["number"]))
                    self.event(db, identifier, entry["number"], "cancelled", evidence)
            db.commit()
        self.service.wake.set()
        return {"schedule": identifier, "active": False, "scope": "future occurrences cancelled; new intents of active messages fenced; admitted effects can remain uncertain"}

    def notifications(self, owner):
        with self.service.connect() as db:
            rows = db.execute("SELECT id,schedule,number,created FROM schedule_notifications WHERE owner=? AND acknowledged IS NULL ORDER BY created,id LIMIT 33", (owner,)).fetchall()
        return {"notifications": [dict(row) for row in rows[:32]], "more_pending": len(rows) > 32}

    def notification(self, owner, identifier, *, acknowledge=False):
        from .service import NotFound
        with self.service.connect() as db:
            if acknowledge:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM schedule_notifications WHERE id=? AND owner=?", (identifier, owner)).fetchone()
            if row is None:
                raise NotFound("unknown notification")
            if acknowledge and row["acknowledged"] is None:
                db.execute("UPDATE schedule_notifications SET acknowledged=? WHERE id=?", (self.service.clock(), identifier))
                self.event(db, row["schedule"], row["number"], "notification_acknowledged", {"owner": owner, "notification": identifier})
                db.commit()
                row = db.execute("SELECT * FROM schedule_notifications WHERE id=?", (identifier,)).fetchone()
            external = db.execute("SELECT id,state FROM notification_deliveries WHERE notification=?", (identifier,)).fetchone()
            return {"payload": json.loads(row["payload"]), "evidence": json.loads(row["evidence"]),
                    "external_delivery": dict(external) if external else None,
                    "delivery_status": "acknowledged" if row["acknowledged"] is not None else "pending",
                    "acknowledged_at": iso(row["acknowledged"]) if row["acknowledged"] is not None else None}
