"""Pinned local static assets and read-only scheduled-work projections."""
from pathlib import Path
import json

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'")


def assets():
    base = Path(__file__).parent / "static"
    return {route: ((base / name).read_bytes(), media) for route, name, media in (
        ("/", "index.html", "text/html; charset=utf-8"),
        ("/ui.js", "ui.js", "text/javascript; charset=utf-8"),
        ("/icons.js", "icons.js", "text/javascript; charset=utf-8"),
        ("/i18n.js", "i18n.js", "text/javascript; charset=utf-8"),
        ("/activity.js", "activity.js", "text/javascript; charset=utf-8"),
        ("/artifacts.js", "artifacts.js", "text/javascript; charset=utf-8"),
        ("/rules.js", "rules.js", "text/javascript; charset=utf-8"),
        ("/memory.js", "memory.js", "text/javascript; charset=utf-8"),
        ("/agents.js", "agents.js", "text/javascript; charset=utf-8"),
        ("/ui.css", "ui.css", "text/css; charset=utf-8"),
        ("/favicon.svg", "favicon.svg", "image/svg+xml"))}


class ActivityViews:
    """Read-only projections of recorded scheduler state; no scheduling decisions."""

    def __init__(self, service):
        self.service = service

    def cursor(self, db, table, owner, before):
        from .service import NotFound
        if before is None:
            return None
        # table is an internal constant; cursors are owned immutable record IDs.
        row = db.execute(f"SELECT id,created FROM {table} WHERE owner=? AND id=?", (owner, before)).fetchone()
        if row is None:
            raise NotFound("unknown page cursor")
        return row["created"]

    def schedules(self, owner, before=None):
        from .schedules import iso
        with self.service.connect() as db:
            created = self.cursor(db, "schedule_jobs", owner, before)
            rows = db.execute("""SELECT j.id,j.active,j.created,j.payload,
                (SELECT COUNT(*) FROM schedule_occurrences o WHERE o.schedule=j.id) AS total,
                (SELECT COUNT(*) FROM schedule_occurrences o WHERE o.schedule=j.id AND o.state IN ('pending','issued')) AS unsettled
                FROM schedule_jobs j WHERE owner=? AND (? IS NULL OR created<? OR (created=? AND id<?))
                ORDER BY created DESC,id DESC LIMIT 33""", (owner, before, created, created, before)).fetchall()
        return {"schedules": [{"schedule": row["id"], "active": bool(row["active"]), "created_at": iso(row["created"]),
                "title": json.loads(row["payload"])["request"][:120], "occurrences": row["total"],
                "unsettled": row["unsettled"]} for row in rows[:32]],
                "next_before": rows[31]["id"] if len(rows) > 32 else None}

    def schedule(self, owner, identifier):
        result = self.service.scheduler.status(owner, identifier)
        with self.service.connect() as db:
            job = self.service.scheduler.owned(db, owner, identifier)
            payload = json.loads(job["payload"])
            result.update(options=payload.get("options", {}), timing=payload["timing"])
            snapshot = json.loads(job["snapshot"])
            result["calendar"] = snapshot.get("schedule_timing")
            result["timing_interpretation"] = snapshot.get("schedule_interpretation")
            result["model"] = (snapshot.get("provider") or {}).get("model", "authored-fixture")
            links = {row["number"]: dict(row) for row in db.execute("""SELECT o.number,m.conversation,m.state AS execution_status,n.id AS notification
                FROM schedule_occurrences o LEFT JOIN service_messages m ON m.id=o.message
                LEFT JOIN schedule_notifications n ON n.schedule=o.schedule AND n.number=o.number
                WHERE o.schedule=?""", (identifier,))}
            for entry in result["occurrences"]:
                entry.update(links[entry["number"]])
        return result

    def notifications(self, owner, state, before=None):
        from .schedules import iso
        if state not in {"pending", "acknowledged"}:
            raise ValueError("unknown inbox view")
        with self.service.connect() as db:
            created = self.cursor(db, "schedule_notifications", owner, before)
            rows = db.execute("""SELECT n.id,n.created,n.payload,n.acknowledged,j.payload AS job
                FROM schedule_notifications n JOIN schedule_jobs j ON j.id=n.schedule
                WHERE n.owner=? AND (n.acknowledged IS NOT NULL)=?
                AND (? IS NULL OR n.created<? OR (n.created=? AND n.id<?))
                ORDER BY n.created DESC,n.id DESC LIMIT 33""", (owner, state == "acknowledged", before, created, created, before)).fetchall()
            pending = db.execute("SELECT COUNT(*) FROM schedule_notifications WHERE owner=? AND acknowledged IS NULL", (owner,)).fetchone()[0]
        entries = []
        for row in rows[:32]:
            payload = json.loads(row["payload"])
            entries.append({"notification": row["id"], "schedule": payload["schedule"], "occurrence": payload["occurrence"],
                            "title": json.loads(row["job"])["request"][:120], "observed_at": iso(row["created"]),
                            "delivery_status": "acknowledged" if row["acknowledged"] is not None else "pending",
                            "execution_status": payload["outcome"]["execution_status"],
                            "workflow_status": payload["outcome"]["workflow_status"]})
        return {"notifications": entries, "pending_count": pending,
                "next_before": rows[31]["id"] if len(rows) > 32 else None}
