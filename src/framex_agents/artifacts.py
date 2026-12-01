"""Owner-scoped, read-only artifact versions reconstructed from durable receipts."""
import json
import os
from pathlib import Path
import stat
import time
import unicodedata

from framex import Client
from framex.tools import decode, literal
from . import editing
from .runtime import LIMIT, digest, encode

POLICY = Path(__file__).parent / "policies/artifacts.fx"
TOOLS = {"_praxis_write": "create", "_praxis_edit": "edit", "_praxis_restore": "restore"}


def filename(path):
    # A download is a text attachment, never a live document or a workspace path.
    name = Path(path).name
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C" and c not in '/\\')[:120]
    return (name or "artifact") + ".recorded.txt"


def materialize(db, task, call, config):
    request = json.loads(call["request"])
    tool, params = request["tool"], request["parameters"]
    reply = json.loads(call["reply"]) if call["reply"] else {}
    output = reply.get("output", {})
    content, checkpoint_valid = None, tool == "_praxis_write"
    if tool in {"_praxis_write", "_praxis_edit"} and isinstance(params.get("text"), str):
        content = params["text"].encode()
    if tool in editing.TOOLS:
        own = db.execute("SELECT * FROM file_checkpoints WHERE task=? AND call=?", (task, call["name"])).fetchone()
        checkpoint_valid = bool(own and editing.confirmed(db, own)
                                and own["before_sha256"] == params.get("sha256")
                                and digest(own["content"]) == own["before_sha256"])
        if tool == "_praxis_restore":
            binding = config.get("editing")
            restored = editing.checkpoint(db, task, binding, params) if binding else None
            content = bytes(restored["content"]) if restored else None
            checkpoint_valid = checkpoint_valid and restored is not None
    valid = content is not None and len(content) <= LIMIT
    if valid:
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            valid = False
    matches = bool(valid and output.get("path") == params.get("path")
                   and output.get("sha256") == digest(content))
    resolved = any(json.loads(r[0]).get("call") == call["name"] for r in db.execute(
        "SELECT payload FROM events WHERE task=? AND kind='operator_resolution'", (task,)))
    item = {"artifact": digest(encode([task, call["name"]]).encode()), "call": call["name"],
            "path": params.get("path", ""), "operation": TOOLS[tool], "started": call["started"],
            "receipt_origin": "pending_intent" if call["reply"] is None else "operator_assertion" if resolved else "tool_receipt",
            "sha256": output.get("sha256"), "bytes": len(content) if valid else None,
            "filename": filename(params.get("path", ""))}
    observations = {"receipt": "pending" if not reply else "success" if reply.get("ok") is True else "failure",
                    "contentValid": valid, "receiptMatches": matches, "checkpointValid": checkpoint_valid,
                    "observed": "not_checked", "hashMatches": False}
    return item, observations, content


def observe(workspace, current_workspace, relative):
    """Bounded nonblocking read for comparison only; never return current content."""
    if workspace != current_workspace:
        return {"state": "unavailable", "reason": "Workspace is outside the current account scope."}
    try:
        root, path = Path(workspace), Path(relative)
        if (root.resolve(strict=True) != root or not relative or path.is_absolute()
                or not path.parts or ".." in path.parts):
            raise ValueError("unsupported path")
        target = root
        for part in path.parts:
            target /= part
            if target.is_symlink():
                raise ValueError("linked path")
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > LIMIT:
                raise ValueError("unsupported file")
            data = stream.read(LIMIT + 1)
            after = os.fstat(stream.fileno())
            if (len(data) > LIMIT or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise ValueError("changed during read or oversized")
        return {"state": "read", "sha256": digest(data), "bytes": len(data)}
    except FileNotFoundError:
        return {"state": "missing"}
    except (OSError, ValueError):
        return {"state": "unavailable", "reason": "Path is linked, unsupported, unreadable or changed during observation."}


class ArtifactViews:
    def __init__(self, service):
        self.service = service
        self.policy = POLICY.read_text()

    def load(self, owner, message, identifier=None):
        from .service import NotFound, Conflict
        with self.service.connect() as db:
            db.execute("BEGIN")  # Bind calls, checkpoints and operator assertions to one read snapshot.
            row = self.service.owned(db, owner, message)
            task = db.execute("SELECT workspace FROM tasks WHERE id=?", (row["task"],)).fetchone()
            config = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (row["task"],)).fetchone()
            calls = [call for call in db.execute("SELECT * FROM calls WHERE task=? ORDER BY rowid", (row["task"],))
                     if json.loads(call["request"])["tool"] in TOOLS]
            if len(calls) > 32:
                raise Conflict("artifact listing exceeds the 32-effect task bound")
            records = [materialize(db, row["task"], call, json.loads(config[0]) if config else {}) for call in calls]
            result = json.loads(row["result"]) if row["result"] else {}
            context = {"message": message, "task": row["task"], "execution_status": row["state"],
                       "workflow_status": result.get("status")}
        if identifier is not None:
            records = [record for record in records if record[0]["artifact"] == identifier]
            if not records:
                raise NotFound("unknown artifact")
        return context, records, task[0] if task else None

    def project(self, records, *, proof=False):
        from .service import Conflict
        if digest(self.service.binary.read_bytes()) != self.service.engine_hash:
            raise Conflict("artifact projection engine changed; restart with the intended binary")
        facts = []
        for index, (_, observations, _) in enumerate(records):
            facts.append(f"a{index}[" + "; ".join(f"artifact#{key} -> {literal(value)}" for key, value in observations.items()) + "].")
        source = self.policy + "\n" + "\n".join(facts)
        with Client(self.service.binary, request_timeout=5) as client:
            client.load(source)
            for index, (item, _, _) in enumerate(records):
                for slot, field in (("state", "state"), ("current", "current_state")):
                    rows = client.query(f"a{index}[artifact#{slot} -> ?Value]").get("bindings", [])
                    item[field] = decode(rows[0]["Value"]) if len(rows) == 1 else "unknown"
                goal = f"a{index}[artifact#downloadAllowed -> true]"
                item["download_allowed"] = client.query(goal)["status"] == "true"
                if proof:
                    item["evidence"] = {"program": source, "program_sha256": digest(source.encode()),
                                        "engine_sha256": self.service.engine_hash,
                                        "download_proof": client.explain(goal),
                                        "current_proof": client.explain(f"a{index}[artifact#current -> {literal(item['current_state'])}]")}

    def listing(self, owner, message):
        context, records, _ = self.load(owner, message)
        if records:
            self.project(records)
        return context | {"artifacts": [record[0] for record in records]}

    def detail(self, owner, message, identifier):
        context, records, workspace = self.load(owner, message, identifier)
        item, observations, _ = records[0]
        self.project(records)
        measured = (observe(workspace, self.service.principals[owner]["workspace"], item["path"])
                    if item["download_allowed"] else {"state": "not_checked"})
        observations.update(observed=measured["state"], hashMatches=measured.get("sha256") == item["sha256"])
        self.project(records, proof=True)
        item["workspace_observation"] = measured | {"observed_at": time.time()}
        return context | item

    def content(self, owner, message, identifier):
        from .service import Conflict
        _, records, _ = self.load(owner, message, identifier)
        self.project(records)
        item, _, content = records[0]
        if not item["download_allowed"]:
            raise Conflict("no confirmed, hash-matched recorded version is available")
        return item, content

    def change(self, owner, message, identifier):
        from .changes import recorded_change
        return recorded_change(self, owner, message, identifier)
