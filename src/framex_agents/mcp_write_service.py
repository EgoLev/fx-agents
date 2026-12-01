"""Owner-scoped draft review and atomic one-time admission of approved writes."""
import hashlib
import json

from framex import Client
from framex.tools import decode, literal
from . import mcp, mcp_write
from .runtime import encode

APPROVAL = mcp_write.POLICY.with_name("mcp-write-approval.fx")


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mcp_write_approvals (
        source_message TEXT PRIMARY KEY, owner TEXT NOT NULL, proposal_sha256 TEXT NOT NULL,
        execution_message TEXT UNIQUE NOT NULL, created INTEGER NOT NULL)""")


class Writes:
    def __init__(self, service):
        self.service = service

    def draft(self, db, row):
        from .service import Conflict
        stored = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (row["task"],)).fetchone()
        config = json.loads(stored[0]) if stored else {}
        if not config.get("mcp_write"):
            return None
        task = db.execute("SELECT * FROM tasks WHERE id=?", (row["task"],)).fetchone()
        if ('assistantConfig[sha256 -> ' + literal(mcp.fingerprint(config)) + '].' not in task["source"]
                or hashlib.sha256(task["source"].encode()).hexdigest() != task["source_hash"]):
            raise Conflict("Die gespeicherte Entwurfsgrundlage wurde verändert.")
        drafts = []
        for call in db.execute("SELECT * FROM calls WHERE task=? ORDER BY rowid", (row["task"],)):
            request = json.loads(call["request"])
            if request["tool"] != "_praxis_mcp_prepare" or call["reply"] is None:
                continue
            reply = json.loads(call["reply"])
            if reply.get("ok") is not True:
                continue
            proposal = json.loads(reply["output"]["proposal"])
            mcp_write.check_proposal(config["mcp_write"], proposal)
            expected, _ = mcp_write.draft(db, row["task"], config["mcp_write"], request["parameters"], call["name"])
            if reply["output"] != expected:
                raise Conflict("Der Entwurf entspricht nicht dem protokollierten Vorschlag.")
            drafts.append((proposal, config["mcp_write"]))
        if len(drafts) > 1:
            raise Conflict("Mehrdeutige Schreibentwürfe benötigen eine Prüfung.")
        return drafts[0] if drafts else None

    def view(self, owner, message):
        with self.service.connect() as db:
            row = self.service.owned(db, owner, message)
            draft = self.draft(db, row)
            approval = db.execute("SELECT * FROM mcp_write_approvals WHERE source_message=? AND owner=?", (message, owner)).fetchone()
            execution = None
            if approval:
                effect = self.service.owned(db, owner, approval["execution_message"])
                receipt = None
                uncertain = False
                for call in db.execute("SELECT request,reply FROM calls WHERE task=?", (effect["task"],)):
                    if json.loads(call["request"])["tool"] != "_praxis_mcp_commit":
                        continue
                    uncertain = call["reply"] is None
                    reply = json.loads(call["reply"]) if call["reply"] else {}
                    if reply.get("ok"):
                        receipt = reply["output"]
                result = json.loads(effect["result"]) if effect["result"] else {}
                execution = {"message": effect["id"], "conversation": effect["conversation"],
                             "execution_status": effect["state"], "workflow_status": result.get("status"),
                             "uncertain": uncertain, "receipt": receipt}
            return {"message": message, "proposal": draft[0] if draft else None, "execution": execution}

    def approve(self, owner, message, payload):
        from .service import Conflict, runtime_hash
        if (not isinstance(payload, dict) or set(payload) != {"proposal_sha256"}
                or not isinstance(payload["proposal_sha256"], str)):
            raise ValueError("Die Freigabe muss genau den angezeigten Entwurf benennen.")
        with self.service.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.service.owned(db, owner, message)
            prior = db.execute("SELECT * FROM mcp_write_approvals WHERE source_message=? AND owner=?", (message, owner)).fetchone()
            if prior:
                if prior["proposal_sha256"] != payload["proposal_sha256"]:
                    raise Conflict("Für diesen Entwurf wurde bereits ein anderer Inhalt freigegeben.")
                effect = self.service.owned(db, owner, prior["execution_message"])
                return {"message": effect["id"], "conversation": effect["conversation"], "duplicate": True}
            draft = self.draft(db, row)
            if draft is None or draft[0]["sha256"] != payload["proposal_sha256"]:
                raise Conflict("Bitte den vollständigen aktuellen Entwurf anzeigen und prüfen.")
            proposal, binding = draft
            original = json.loads(row["snapshot"])
            tail = db.execute("SELECT tail FROM service_conversations WHERE id=?", (row["conversation"],)).fetchone()[0]
            result = json.loads(row["result"]) if row["result"] else {}
            observations = {"settled": row["state"] == "finished" and result.get("status") == "awaiting_user" and not row["stop_requested"],
                "current": tail == message,
                "compatible": self.service.compatible(owner, original, runtime_hash(), hashlib.sha256(self.service.binary.read_bytes()).hexdigest())
                    and binding == self.service.principals[owner].get("mcp_writes"),
                "clear": self.service.workspace_clear(db, original["workspace"]),
                "capacity": not self.service.closing.is_set() and self.service.admission_available(db, owner)
                    and db.execute("SELECT COUNT(*) FROM service_messages WHERE state IN ('queued','running','needs_resolution')").fetchone()[0] < self.service.queue_limit}
            source = APPROVAL.read_text() + '\nrequest[' + '; '.join('write#' + k + ' -> ' + literal(v) for k, v in observations.items()) + '].\n'
            with Client(self.service.binary) as client:
                client.load(source)
                allowed = [decode(r["Allowed"]) for r in client.query('request[write#mayApprove -> ?Allowed]').get("bindings", [])] == [True]
                reasons = [decode(r["Reason"]) for r in client.query('request[write#reason -> ?Reason]').get("bindings", [])]
                proof = client.explain('request[write#mayApprove -> true]') if allowed else None
            if not allowed:
                raise Conflict(" ".join(reasons) or "Die Freigabe benötigt eine erneute Prüfung.")
            approved = {"binding": binding, "proposal": proposal, "source_message": message,
                        "policy": mcp_write.EXECUTION.read_text(), "approval_program": source, "approval_proof": proof}
            snapshot = {key: original[key] for key in ("runtime_hash", "engine_hash", "authority_hash", "workspace", "control_policy")}
            snapshot.update(options={"steps": 1, "timeout": 60}, fixture=None, provider=None,
                            external_write_execution=approved)
            request = {"idempotency_key": proposal["request_id"],
                       "request": "Freigabe des angezeigten Schreibauftrags: " + proposal["description"],
                       "conversation": row["conversation"], "after": message, "options": {}}
            accepted = self.service.enqueue(db, owner, request, snapshot, channel="exact-write-approval")
            db.execute("INSERT INTO mcp_write_approvals VALUES(?,?,?,?,?)",
                       (message, owner, proposal["sha256"], accepted["message"], self.service.clock()))
            db.commit()
        self.service.wake.set()
        return accepted
