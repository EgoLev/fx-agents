"""Bounded historical transcript observations for authenticated service tasks.

No raw calls, provider envelopes, memory claims or model-selected identities.
FrameX controls admission/work; this adapter pins and measures source versions.
"""
from collections import Counter
import hashlib
import json
import re
import time

VERSION = "praxis-session-retrieval-1"
MAX_MESSAGES = 200
MAX_BYTES = 4 * 1024 * 1024
MESSAGE_BYTES = 96 * 1024
WITHDRAWN = "[withdrawn from memory]"
SETTLED = {"finished", "stopped", "failed", "rejected", "expired"}
SCOPE = ("Historical user requests and assistant answers only, frozen at task admission. "
         "Not current facts, accepted memory, action permissions, required-input reads or proof of external execution. "
         "Corrections can occur in other turns. Even a full scan is lexical, not proof of absence. "
         "Memory withdrawal flags apply only to the direct source task, as observed at search time; "
         "other statements and later quotations may also be stale. Use an explicitly selected memory profile for current accepted memory.")


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def transcript(db, owner, identifier):
    # Extract only visible prose, never load error details or execution envelopes.
    row = db.execute("""SELECT id,seq,conversation,task,created,state,
        json_extract(result,'$.status') AS workflow_status,
        CASE WHEN length(CAST(json_extract(payload,'$.request') AS BLOB)) <= ?
             THEN json_extract(payload,'$.request') END AS request,
        CASE WHEN length(CAST(COALESCE(json_extract(result,'$.answer'),'') AS BLOB)) <= ?
             THEN COALESCE(json_extract(result,'$.answer'),'') END AS answer,
        EXISTS(SELECT 1 FROM calls WHERE calls.task=service_messages.task AND reply IS NULL) AS uncertain
        FROM service_messages WHERE owner=? AND id=?""",
        (MESSAGE_BYTES, MESSAGE_BYTES, owner, identifier)).fetchone()
    if row is None:
        return None
    value = dict(row)
    if (value.pop("uncertain") or value["state"] not in SETTLED or
            not isinstance(value["request"], str) or not isinstance(value["answer"], str) or
            len(encode(value).encode()) > MESSAGE_BYTES):
        return None
    return value


def bind(db, owner):
    """Called inside the authenticated admission transaction, before enqueue."""
    rows = db.execute("SELECT id,seq,state FROM service_messages WHERE owner=? ORDER BY seq DESC LIMIT ?",
                      (owner, MAX_MESSAGES + 1)).fetchall()
    inventory, skipped, reasons, size = [], [], set(), 0
    if len(rows) > MAX_MESSAGES:
        reasons.add("message_bound")
    for row in rows[:MAX_MESSAGES]:
        value = transcript(db, owner, row["id"])
        if value is None:
            skipped.append(row["id"])
            reasons.add("unsettled_uncertain_or_oversized_source")
            continue
        count = len(encode(value).encode())
        if size + count > MAX_BYTES:
            reasons.add("byte_bound")
            break
        inventory.append({"message": row["id"], "seq": row["seq"], "sha256": fingerprint(value), "bytes": count})
        size += count
    return {"version": VERSION, "owner": owner, "captured_at": time.time(),
            "cutoff_seq": rows[0]["seq"] if rows else 0, "inventory": inventory,
            "skipped": skipped, "limits_reached": sorted(reasons)}


def validate_binding(binding):
    if (not isinstance(binding, dict) or set(binding) != {"message", "selection"} or
            not isinstance(binding["message"], str) or not isinstance(binding["selection"], dict) or
            binding["selection"].get("version") != VERSION or
            not isinstance(binding["selection"].get("inventory"), list) or
            len(binding["selection"]["inventory"]) > MAX_MESSAGES):
        raise ValueError("conversation retrieval requires a bounded authenticated service binding")


def authorize(db, task, binding):
    validate_binding(binding)
    selection = binding["selection"]
    row = db.execute("SELECT snapshot FROM service_messages WHERE id=? AND task=? AND owner=?",
                     (binding["message"], task, selection["owner"])).fetchone()
    snapshot = json.loads(row[0]) if row else {}
    if (not snapshot.get("options", {}).get("allow_session_retrieval") or
            snapshot.get("session_retrieval") != selection):
        raise ValueError("conversation retrieval is outside this authenticated task's pinned scope")
    return selection


def search(db, task, binding, query):
    if not isinstance(query, str) or not 0 < len(query.encode()) <= 400:
        raise ValueError("query must contain 1..400 UTF-8 bytes")
    terms = list(dict.fromkeys(word.casefold() for word in re.findall(r"\w+", query)))
    if not 1 <= len(terms) <= 12:
        raise ValueError("query must contain 1..12 lexical terms")
    own_transaction = not db.in_transaction
    if own_transaction:
        db.execute("BEGIN")
    try:
        result = _search(db, task, binding, query, terms)
        if own_transaction:
            db.commit()
        return result
    except BaseException:
        if own_transaction:
            db.rollback()
        raise


def _search(db, task, binding, query, terms):
    selection = authorize(db, task, binding)
    hits, scanned, skipped = [], [], []
    reasons = set(selection["limits_reached"])
    observed_at, deadline = time.time(), time.monotonic() + 3
    for entry in selection["inventory"]:
        if time.monotonic() >= deadline:
            reasons.add("time_bound")
            break
        value = transcript(db, selection["owner"], entry["message"])
        if value is None or fingerprint(value) != entry["sha256"]:
            skipped.append(entry["message"])
            reasons.add("source_changed_or_unavailable")
            continue
        scanned.append(entry)
        # A direct source withdrawal is a measured flag, not a memory-policy
        # reimplementation. No claim is asserted current, accepted or true here.
        withdrawn = bool(db.execute("SELECT 1 FROM memory_sources WHERE task=? AND active=0 LIMIT 1",
                                    (value["task"],)).fetchone())
        for role, field in (("user", "request"), ("assistant", "answer")):
            text = value[field]
            counts = Counter(word.casefold() for word in re.findall(r"\w+", text))
            matched = [term for term in terms if counts[term]]
            if not matched:
                continue
            token = next(word for word in re.finditer(r"\w+", text) if word[0].casefold() in matched)
            start = max(0, token.start() - 120)
            # Stream 4 (PR-3): a request withdrawn from memory is not quoted back to the model; the hashes and
            # offsets stay, so the hit remains auditable.
            quote = WITHDRAWN if withdrawn else text[start:start + 480]
            hits.append({"message": value["id"], "conversation": value["conversation"], "task": value["task"],
                         "created": value["created"], "seq": value["seq"], "role": role,
                         "execution_status": value["state"], "workflow_status": value["workflow_status"],
                         "source_sha256": entry["sha256"], "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                         "offset": start, "quote": quote, "matched_terms": matched,
                         "lexical_score": 100 * len(matched) + sum(min(counts[t], 8) for t in matched),
                         "memory_source_withdrawn": withdrawn, "current_validity": "not established"})
    hits.sort(key=lambda item: (-item["lexical_score"], -item["seq"], item["role"]))
    result = {"query": query, "results": encode(hits[:5]), "complete": not reasons,
              "scanned_messages": len(scanned), "omitted_hits": max(0, len(hits) - 5),
              "scope": SCOPE}
    return result, {"version": VERSION, "selection_sha256": fingerprint(selection), "terms": terms,
                    "captured_at": selection["captured_at"], "observed_at": observed_at,
                    "inventory": scanned, "skipped": skipped, "limits_reached": sorted(reasons)}
