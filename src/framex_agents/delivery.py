"""Principal-scoped notification outbox; native decisions and immutable envelopes."""
import hashlib
import json
from pathlib import Path
import re
import threading
from urllib.parse import urlsplit

from framex import Client
from framex.tools import decode, literal
from . import delivery_http
from .runtime import encode

POLICY = Path(__file__).parent / "policies/delivery.fx"
TERMINAL = {"delivered", "cancelled", "rejected", "exhausted"}


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def destinations(raw):
    """Operator configuration only. Authenticated callers select a registered name."""
    if not isinstance(raw, dict) or len(raw) > 4:
        raise ValueError("configure at most four receiver destinations per principal")
    result = {}
    for name, target in raw.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError("invalid receiver name")
        if not isinstance(target, dict) or set(target) != {"url", "token_env"}:
            raise ValueError("receiver needs url and token_env")
        url = target["url"]
        if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in url):
            raise ValueError("invalid receiver URL")
        parsed = urlsplit(url)
        _ = parsed.port
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
                or "?" in url or "#" in url
                or not (parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"}))):
            raise ValueError("receiver requires HTTPS or literal loopback HTTP without credentials, query or fragment")
        if not isinstance(target["token_env"], str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", target["token_env"]):
            raise ValueError("receiver token must name an environment variable")
        result[name] = dict(target)
    return result


def install(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS notification_deliveries (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, notification TEXT UNIQUE NOT NULL,
        target TEXT NOT NULL, config TEXT NOT NULL, envelope TEXT NOT NULL, envelope_hash TEXT NOT NULL,
        policy TEXT NOT NULL, pins TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL,
        last_finished INTEGER, cancelled INTEGER NOT NULL, receipt TEXT, error TEXT, waiting TEXT, created INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS notification_delivery_attempts (
        delivery TEXT NOT NULL, number INTEGER NOT NULL, started INTEGER NOT NULL, finished INTEGER,
        outcome TEXT, evidence TEXT, PRIMARY KEY(delivery,number));
      CREATE TABLE IF NOT EXISTS notification_delivery_events (
        seq INTEGER PRIMARY KEY, delivery TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, created INTEGER NOT NULL);
    """)


def project(binary, row, now, **observations):
    fields = {"state": row["state"], "cancelled": bool(row["cancelled"]), "attempts": row["attempts"],
              "created": row["created"], **observations}
    if row["last_finished"] is not None:
        fields["finishedAt"] = row["last_finished"]
    source = row["policy"] + "\nentry[" + "; ".join(f"delivery#{key} -> {literal(value)}" for key, value in fields.items()) + "].\n"
    source += f"clock[delivery#now -> {now}].\n"
    with Client(binary, request_timeout=5) as client:
        client.load(source)
        states = [decode(v["State"]) for v in client.query("entry[delivery#next -> ?State]").get("bindings", [])]
        waiting = sorted(decode(v["Reason"]) for v in client.query("entry[delivery#waiting -> ?Reason]").get("bindings", []))
        if len(states) > 1:
            raise ValueError("ambiguous native delivery transition")
        state = states[0] if states else None
        proof = client.explain(f"entry[delivery#next -> {literal(state)}]") if state else None
    return state, {"program": source, "program_sha256": hashlib.sha256(source.encode()).hexdigest(), "proof": proof, "waiting": waiting}


class Delivery:
    def __init__(self, service):
        self.service = service
        self.worker = None
        self.wake = threading.Event()
        self.cursor = 0

    def bind(self, owner, name):
        if not isinstance(name, str) or name not in self.service.destinations.get(owner, {}):
            raise PermissionError("receiver is outside this principal's registered destinations")
        return {"name": name, "config": self.service.destinations[owner][name], "policy": POLICY.read_text()}

    def enqueue(self, db, owner, notification, snapshot):
        binding = snapshot.get("delivery")
        if binding is None:
            return
        identifier = digest({"version": "praxis-delivery-1", "notification": notification["notification"],
                             "owner": owner, "binding": binding})[:32]
        envelope = {"version": "praxis-delivery-1", "id": identifier, "target": binding["name"], "notification": notification}
        pins = {key: snapshot[key] for key in ("runtime_hash", "engine_hash", "authority_hash")}
        db.execute("INSERT INTO notification_deliveries VALUES(?,?,?,?,?,?,?,?,?,'pending',0,?,0,NULL,NULL,NULL,?)",
            (identifier, owner, notification["notification"], binding["name"], encode(binding["config"]), encode(envelope),
             digest(envelope), binding["policy"], encode(pins), None, self.service.clock()))
        self.event(db, identifier, "enqueued", {"envelope_sha256": digest(envelope)})
        self.wake.set()

    def event(self, db, identifier, kind, payload):
        db.execute("INSERT INTO notification_delivery_events(delivery,kind,payload,created) VALUES(?,?,?,?)",
                   (identifier, kind, encode(payload), self.service.clock()))

    def transition(self, db, row, state, evidence):
        if state is None:
            raise ValueError("native delivery transition is missing")
        db.execute("UPDATE notification_deliveries SET state=?,waiting=NULL WHERE id=?", (state, row["id"]))
        self.event(db, row["id"], "transition", {"from": row["state"], "to": state, "native": evidence})

    def recover(self):
        with self.service.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT * FROM notification_deliveries WHERE state='sending'").fetchall():
                self.finish(db, row, {"accepted": False, "error": "interrupted_acknowledgement_unknown"})
            db.commit()

    def claim(self):
        from .service import runtime_hash
        current_runtime = runtime_hash()
        current_engine = hashlib.sha256(self.service.binary.read_bytes()).hexdigest()
        with self.service.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.service.closing.is_set():
                return None
            # Rotate bounded pages so a waiting receiver cannot starve later ones.
            query = "SELECT rowid AS position,* FROM notification_deliveries WHERE state IN ('pending','retry') AND rowid>? ORDER BY rowid LIMIT 32"
            rows = db.execute(query, (self.cursor,)).fetchall()
            if not rows:
                self.cursor = 0
                rows = db.execute(query, (0,)).fetchall()
            for row in rows:
                self.cursor = row["position"]
                config = json.loads(row["config"])
                compatible = (self.service.compatible(row["owner"], json.loads(row["pins"]), current_runtime, current_engine)
                    and config == self.service.destinations.get(row["owner"], {}).get(row["target"])
                    and digest(json.loads(row["envelope"])) == row["envelope_hash"])
                state, evidence = project(self.service.binary, row, self.service.clock(), compatible=compatible,
                    payloadFits=len(row["envelope"].encode()) <= 65536,
                    credentialAvailable=delivery_http.credential(config["token_env"]) is not None)
                if state:
                    self.transition(db, row, state, evidence)
                elif row["waiting"] != encode(evidence["waiting"]):
                    db.execute("UPDATE notification_deliveries SET waiting=? WHERE id=?", (encode(evidence["waiting"]), row["id"]))
                    self.event(db, row["id"], "waiting", evidence)
                if state == "sending":
                    number = row["attempts"] + 1
                    db.execute("UPDATE notification_deliveries SET attempts=? WHERE id=?", (number, row["id"]))
                    db.execute("INSERT INTO notification_delivery_attempts VALUES(?,?,?,NULL,NULL,NULL)", (row["id"], number, self.service.clock()))
                    db.commit()  # Durable intent before the network boundary.
                    return row["id"], number, config, json.loads(row["envelope"])
            db.commit()
        return None

    def finish(self, db, row, result):
        accepted = result.get("accepted") is True
        state, evidence = project(self.service.binary, row, self.service.clock(), finished=True, accepted=accepted)
        self.transition(db, row, state, evidence)
        db.execute("UPDATE notification_delivery_attempts SET finished=?,outcome=?,evidence=? WHERE delivery=? AND number=?",
            (self.service.clock(), "accepted" if accepted else "unknown", encode(result), row["id"], row["attempts"]))
        db.execute("UPDATE notification_deliveries SET receipt=?,error=?,last_finished=? WHERE id=?",
            (encode(result["receipt"]) if accepted else None, result.get("error"), self.service.clock(), row["id"]))

    def work_once(self):
        claimed = self.claim()
        if claimed is None:
            return False
        identifier, number, target, envelope = claimed
        result = delivery_http.send(target, envelope, self.service.lease.fileno())
        with self.service.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM notification_deliveries WHERE id=?", (identifier,)).fetchone()
            if row["state"] != "sending" or row["attempts"] != number:
                raise ValueError("delivery attempt changed before finalization")
            self.finish(db, row, result)
            db.commit()  # Keep the receipt before exposing delivered status.
        return True

    def owned(self, db, owner, identifier):
        from .service import NotFound
        row = db.execute("SELECT * FROM notification_deliveries WHERE id=? AND owner=?", (identifier, owner)).fetchone()
        if row is None:
            raise NotFound("unknown delivery")
        return row

    def status(self, owner, identifier):
        with self.service.connect() as db:
            row = self.owned(db, owner, identifier)
            attempts = [dict(r) for r in db.execute("SELECT number,started,finished,outcome,evidence FROM notification_delivery_attempts WHERE delivery=? ORDER BY number", (identifier,))]
            for attempt in attempts:
                attempt["evidence"] = json.loads(attempt["evidence"]) if attempt["evidence"] else None
            event = db.execute("SELECT payload FROM notification_delivery_events WHERE delivery=? AND kind='transition' ORDER BY seq DESC LIMIT 1", (identifier,)).fetchone()
        return {"delivery": identifier, "notification": row["notification"], "target": row["target"], "state": row["state"],
            "cancel_requested": bool(row["cancelled"]), "attempts": attempts, "error": row["error"],
            "receipt": json.loads(row["receipt"]) if row["receipt"] else None, "last_attempt_finished": row["last_finished"],
            "waiting": json.loads(row["waiting"]) if row["waiting"] else [], "envelope_sha256": row["envelope_hash"],
            "control_evidence": json.loads(event[0]) if event else None}

    def listing(self, owner):
        with self.service.connect() as db:
            counts = dict(db.execute("SELECT state,COUNT(*) FROM notification_deliveries WHERE owner=? GROUP BY state", (owner,)))
            rows = [dict(row) for row in db.execute("SELECT id,notification,target,state,attempts FROM notification_deliveries WHERE owner=? ORDER BY rowid DESC LIMIT 33", (owner,))]
        return {"deliveries": rows[:32], "older_available": len(rows) > 32, "counts": counts}

    def cancel(self, owner, identifier):
        with self.service.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.owned(db, owner, identifier)
            if row["state"] not in TERMINAL and not row["cancelled"]:
                db.execute("UPDATE notification_deliveries SET cancelled=1 WHERE id=?", (identifier,))
                self.event(db, identifier, "cancel_requested", {"owner": owner})
                row = self.owned(db, owner, identifier)
                state, evidence = project(self.service.binary, row, self.service.clock())
                if state:
                    self.transition(db, row, state, evidence)
            db.commit()
        return self.status(owner, identifier)

    def start(self):
        def loop():
            while not self.service.closing.is_set():
                self.wake.clear()
                try:
                    worked = self.work_once()
                except Exception:
                    self.service.closing.set()
                    break
                if not worked:
                    self.wake.wait(1)
        self.worker = threading.Thread(target=loop, name="praxis-delivery-worker")
        self.worker.start()

    def close(self):
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=10)
            if self.worker.is_alive():
                raise RuntimeError("delivery cleanup is still running; database lease retained")
