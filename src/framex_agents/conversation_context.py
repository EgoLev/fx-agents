"""Native-guided extractive history, with source hashes and full open obligations."""
import hashlib
import json
from pathlib import Path

from framex import Client
from framex.tools import decode, literal
from .runtime import encode

VERSION = "praxis-conversation-context-1"
POLICY = Path(__file__).parent / "policies/conversation-context.fx"
SCOPE = ("Historical statements, never current facts, permissions, required-input reads or accepted memory. "
         "Older completed turns may be literal excerpts, not semantic summaries. Sources and omitted byte counts remain explicit. "
         "Unfinished requests, answers and their interpreted contracts remain in full. Current grants and obligations are supplied separately.")


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def source(db, owner, identifier):
    row = db.execute("SELECT * FROM service_messages WHERE owner=? AND id=?", (owner, identifier)).fetchone()
    if row is None:
        raise ValueError("unknown conversation source")
    result = json.loads(row["result"]) if row["result"] else {}
    contract = db.execute("SELECT json_extract(payload,'$.content.contract') FROM events WHERE task=? AND kind='model_context' ORDER BY seq DESC LIMIT 1", (row["task"],)).fetchone()
    return {"message": row["id"], "task": row["task"], "conversation": row["conversation"], "seq": row["seq"],
            "request": json.loads(row["payload"])["request"], "answer": result.get("answer", ""),
            "execution_status": row["state"], "workflow_status": result.get("status", "execution_" + row["state"]),
            "contract": json.loads(contract[0]) if contract and contract[0] else None,
            "uncertain": bool(db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (row["task"],)).fetchone())}


def build(db, owner, conversation, before_seq, binary):
    rows = db.execute("SELECT id FROM service_messages WHERE owner=? AND conversation=? AND seq<? ORDER BY seq LIMIT 65", (owner, conversation, before_seq)).fetchall()
    if len(rows) > 63:
        raise ValueError("conversation context exceeds its 63-source bound")
    values = [source(db, owner, row[0]) for row in rows]
    compact = len(encode(values).encode()) > 28000
    facts = []
    for index, value in enumerate(values):
        measures = {"compact": compact, "recent": index >= len(values) - 4,
                    "settled": value["execution_status"] == "finished" and not value["uncertain"],
                    "completed": value["workflow_status"] == "completed"}
        facts.append(f"turn{index}[" + "; ".join(f"history#{key} -> {literal(item)}" for key, item in measures.items()) + "].")
    program = POLICY.read_text() + "\n" + "\n".join(facts)
    history, manifest = [], []
    with Client(binary, request_timeout=5) as client:
        client.load(program)
        for index, value in enumerate(values):
            derived = client.query(f"turn{index}[history#projection -> ?Value]").get("bindings", [])
            mode = decode(derived[0]["Value"]) if len(derived) == 1 else "unknown"
            if mode not in {"full", "excerpt"}:
                raise ValueError("native history projection is unknown")
            withdrawn = bool(db.execute("SELECT 1 FROM memory_sources WHERE task=? AND active=0 LIMIT 1", (value["task"],)).fetchone())
            entry = {key: value[key] for key in ("message", "task", "seq", "execution_status", "workflow_status")}
            entry.update(reference=f"history:{index + 1}", source_sha256=fingerprint(value), projection=mode, memory_source_withdrawn=withdrawn,
                         request_sha256=fingerprint(value["request"]), answer_sha256=fingerprint(value["answer"]))
            if withdrawn:
                # Stream 4 (PR-3): the user withdrew this request from memory; the model does not read it again.
                history.append({"role": "user", "text": {"withdrawn_from_memory": True, "source_ref": entry["reference"]}})
                history.append({"role": "assistant", "text": {"answer_omitted": "its request was withdrawn from memory",
                                                              "source_ref": entry["reference"]}})
                entry["omitted_bytes"] = len(value["request"].encode()) + len(value["answer"].encode())
            elif mode == "full":
                history.append({"role": "user", "text": value["request"]})
                answer = {"answer": value["answer"], "status": value["workflow_status"], "execution_status": value["execution_status"]}
                if value["contract"] is not None and value["workflow_status"] != "completed":
                    answer["unfinished_interpreted_contract"] = value["contract"]
                history.append({"role": "assistant", "text": answer})
                entry["omitted_bytes"] = 0
            else:
                # Literal excerpts only: no heuristic claim selection, invented recap or model call.
                excerpts = {key: value[key][:160] for key in ("request", "answer")}
                entry["omitted_bytes"] = sum(len(value[key].encode()) - len(excerpts[key].encode()) for key in excerpts)
                for role, field in (("user", "request"), ("assistant", "answer")):
                    history.append({"role": role, "text": {"historical_excerpt": excerpts[field], "source_ref": entry["reference"],
                                    "incomplete": excerpts[field] != value[field]}})
            manifest.append(entry)
    if len(encode(history).encode()) > 48000:
        raise ValueError("Open or recent conversation context exceeds 48 KiB; no obligation was silently removed. Start a new conversation with an explicit handover.")
    binding = {"version": VERSION, "scope": SCOPE, "sources": manifest, "history_sha256": fingerprint(history),
               "program": program, "program_sha256": fingerprint(program),
               "engine_sha256": hashlib.sha256(Path(binary).read_bytes()).hexdigest()}
    return history, binding | {"sha256": fingerprint(binding)}


def validate(binding, history):
    if (not isinstance(binding, dict) or binding.get("version") != VERSION
            or binding.get("history_sha256") != fingerprint(history)
            or binding.get("sha256") != fingerprint({key: value for key, value in binding.items() if key != "sha256"})):
        raise ValueError("conversation context fingerprint mismatch")


def model_view(binding):
    # Repeated hexadecimal hashes dominate token usage. Keep the complete manifest
    # in the immutable task; expose compact references under its one fingerprint.
    fields = ["reference", "projection", "omitted_bytes", "memory_source_withdrawn"]
    return {"version": binding["version"], "scope": binding["scope"], "record_sha256": binding["sha256"],
            "source_columns": fields, "sources": [[item[key] for key in fields] for item in binding["sources"]],
            "source_mapping": "Each history:N refers to the Nth historical message pair and its full pinned journal source. Omitted text is unavailable here; do not invent it."}


def view(service, owner, message, source_id=None):
    from .service import Conflict, NotFound
    with service.connect() as db:
        db.execute("BEGIN")
        row = service.owned(db, owner, message)
        config = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (row["task"],)).fetchone()
        config = json.loads(config[0]) if config else {}
        binding = config.get("conversation_context")
        if not binding:
            return {"available": False, "sources": [], "notice": "Für diesen Auftrag liegt keine neue Kontextprojektion vor."}
        validate(binding, config["conversation"])
        if source_id is None:
            return {"available": True, **binding}
        entries = [item for item in binding["sources"] if item["message"] == source_id]
        if len(entries) != 1:
            raise NotFound("unknown context source")
        value = source(db, owner, source_id)
        if fingerprint(value) != entries[0]["source_sha256"]:
            raise Conflict("historical context source changed")
        return {"source": value, "source_sha256": entries[0]["source_sha256"]}
