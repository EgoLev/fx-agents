"""why and forget for the agent on a DreamRAG memory (user request of 24 November 2026: "explain, why
and forget directly to the agent").

why reads: every utterance that proposed a value for one person's slot, the rules' decision on it, and the
FrameX proof of each current value. forget withdraws the utterances (user requests) that stated a value, as
the memory panel's "Vergessen…" does; the native policy (policies/dreamrag-actions-4.fx) admits it only
with memory write permission and an exact quote of the current request. The rules then recompute; the
record stays for audit, so this is not secure deletion.
"""
import json
import re

from framex import Client

from . import memory, dreamrag

PROOF_LIMIT = 8192  # characters of proof text per answer; the full proof stays reproducible from the files
ROWS_LIMIT = 32


def _refused(text):
    from .runtime import Refused
    return Refused(text)


def _target(db, binding, about, key, binary):
    """The profile's current binding and schema, after checking the person and slot names."""
    current = memory.bind(db, binding["profile"], None, binary)
    stored = json.loads(memory.profile_row(db, binding["profile"], binary)["schema_json"])
    if not dreamrag.is_thing(about):
        raise _refused("about names a person of the memory by its identifier (such as alice or me)")
    if key not in stored["keys"] and key not in stored.get("derived", {}):
        raise _refused(f"{key} is not a slot of this memory; slots: " + ", ".join([*stored["keys"], *stored.get("derived", {})]))
    return current, stored


def _plain(value):
    """A value as the memory names things: lowercase ASCII, so Zürich, zurich and "Zurich" match (st_gallen)."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(value).strip().strip('"')).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _numbered(claims):
    order = {}
    for row in claims:
        order.setdefault(row["source"], len(order) + 1)
    return order


def why(db, task_row, binding, about, key, binary):
    current, stored = _target(db, binding, about, key, binary)
    view, evidence = memory.project(db, current, binary, task_row["goal"])
    if any(w["about"] == about and w["slot"] == key for w in view.get("withheld", [])):
        raise _refused(f"{key} is a sensitive slot, shown only when the current request names {about}")
    claims = dreamrag.rows(db, binding["profile"])
    number, verdict = _numbered(claims), dreamrag.verdicts(evidence)
    rows = []
    for row in claims:
        if row["about"] == about and row["key"] == key:
            state, decision = verdict(row)
            rows.append({"utterance": str(number[row["source"]]), "said": row["source_text"][:300],
                         "value": row["value"], "quote": row["quote"], "basis": row.get("basis") or "stated",
                         "state": state, "decision": decision})
    values = view["people"].get(about, {}).get(key, [])
    proofs = []
    if values:
        with Client(binary) as client:
            client.load(evidence["program"])
            for raw in [b["V"] for b in client.query(f"{about}[{key} -> ?V]").get("bindings", [])]:
                proofs.append(client.explain(f"{about}[{key} -> {raw}]"))
    proof = "\n\n".join(p if isinstance(p, str) else json.dumps(p, ensure_ascii=False) for p in proofs)
    derived = key in stored.get("derived", {})
    return {"about": about, "key": key, "values": json.dumps(values, ensure_ascii=False),
            "rows": rows[-ROWS_LIMIT:], "proof": proof[:PROOF_LIMIT] or "no current value: nothing to prove",
            "proof_truncated": len(proof) > PROOF_LIMIT,
            "scope": ("A derived slot: the rules compute it from stored slots; the proof shows from which. "
                      if derived else "") +
                     "Decisions of the DreamRAG rules on the user's requests; accepted is not verified truth. "
                     "Utterances are numbered as in the memory panel."}, {
        "mode": "native memory explanation", "policy_sha256": view["policy_sha256"],
        "program_sha256": evidence["program_sha256"]}


def forget(db, task_row, binding, parameters, binary):
    about, key, value, quote = (parameters[f] for f in ("about", "key", "value", "quote"))
    if quote not in task_row["goal"]:  # the native policy checked this already; the host does not rely on it
        raise _refused("the quote must occur verbatim in the current request")
    current, _ = _target(db, binding, about, key, binary)
    view, evidence = memory.project(db, current, binary)
    claims = dreamrag.rows(db, binding["profile"])
    counted = set(evidence["accepted"])
    wanted = (lambda v: True) if value.strip() == "*" else (lambda v: v.strip().casefold() == value.strip().casefold())
    sources = sorted({r["source"] for r in claims if r["active"] and r["id"] in counted and r["about"] == about
                      and r["key"] == key and wanted(r["value"]) and r["task"] != task_row["id"]})
    if not sources:
        shown = view["people"].get(about, {}).get(key, [])
        raise _refused(f"no earlier request states {about} {key} = {value}; current values: "
                       + (", ".join(shown) if shown else "none"))
    number, live = _numbered(claims), set(evidence["current"]) | set(evidence["conflicted"])
    gone = [{"about": r["about"] or "", "key": r["key"], "value": r["value"], "utterance": str(number[r["source"]]),
             "requested": "yes" if r["about"] == about and r["key"] == key and wanted(r["value"]) else "no"}
            for r in claims if r["source"] in sources and r["id"] in live]
    reason = f"the user asked in task {task_row['id']}: {quote}"[:4000]
    result = None
    db.execute("BEGIN IMMEDIATE")
    try:
        memory.check_revision(db, task_row["id"], binding, binary)  # nothing changed since this task's view
        for source in sources:
            result = memory.forget(db, binding["profile"], source, reason, binary, task=task_row["id"])
        # Stream 4 (PR-3): the forget request itself ("Forget that my therapist is Dr Meier") repeats what is to be
        # forgotten; recall recorded it as an utterance, so it is withdrawn with the rest and is not searchable.
        own = db.execute("SELECT id FROM memory_sources WHERE profile=? AND task=? AND active=1",
                         (binding["profile"], task_row["id"])).fetchone()
        if own:
            result = memory.forget(db, binding["profile"], own[0], "the forget request itself", binary, task=task_row["id"])
        db.commit()
    except BaseException:
        db.rollback()
        raise
    dreamrag.export(db, binding["profile"], binary)
    after, _ = memory.project(db, memory.bind(db, binding["profile"], None, binary), binary)
    now = after["people"].get(about, {}).get(key, [])
    return {"forgotten": len(sources), "rows": gone[:ROWS_LIMIT], "now": json.dumps(now, ensure_ascii=False),
            "revision": result["revision"],
            "scope": "Withdrawn requests no longer count; every listed fact with requested no went with them. now is "
                     "what the memory holds for this slot afterwards. The record stays for audit."}, {
        "mode": "native memory withdrawal", "sources": sources, "policy_sha256": after["policy_sha256"]}


def quote_found(normalized, goal):
    """The host's measurement for the native policy: is a forget proposal's quote in the current request?"""
    quote = normalized.get("quote")
    return isinstance(quote, str) and bool(quote.strip()) and quote in goal



def explain(db, task_row, binding, about, key, value, binary):
    """why with a value (+memory-lite-5, user request of 24 November 2026, as in VL07): a value the memory holds
    gets its FrameX proof (explain); any other value gets FrameX's why-not, the conditions that block it.
    The value * keeps the answer of why without a value: every current value with its proof."""
    from framex.tools import literal
    if value.strip() == "*":
        output, evidence = why(db, task_row, binding, about, key, binary)
        return {"value": "*", "status": "current values", **output}, evidence
    current, stored = _target(db, binding, about, key, binary)
    view, evidence = memory.project(db, current, binary, task_row["goal"])
    if any(w["about"] == about and w["slot"] == key for w in view.get("withheld", [])):
        raise _refused(f"{key} is a sensitive slot, shown only when the current request names {about}")
    claims = dreamrag.rows(db, binding["profile"])
    number, verdict = _numbered(claims), dreamrag.verdicts(evidence)
    wanted = _plain(value)
    rows = []
    for row in claims:
        if row["about"] == about and row["key"] == key:
            state, decision = verdict(row)
            rows.append({"utterance": str(number[row["source"]]), "said": row["source_text"][:300], "value": row["value"],
                         "quote": row["quote"], "basis": row.get("basis") or "stated", "state": state, "decision": decision})
    with Client(binary) as client:
        client.load(evidence["program"])
        held = [b["V"] for b in client.query(f"{about}[{key} -> ?V]").get("bindings", [])]
        match = next((raw for raw in held if _plain(raw) == wanted), None)
        if match is not None:
            status, proof = "holds", client.explain(f"{about}[{key} -> {match}]")
        else:
            stated = next((r["value"] for r in rows if _plain(r["value"]) == wanted), value.strip())
            linked = key in view.get("linked", []) or bool(stored.get("relations", {}).get(key, {}).get("range"))
            term = stated if linked and dreamrag.is_thing(stated) else literal(stated)
            status, proof = "not derived", client.why_not(f"{about}[{key} -> {term}]")
    text = proof if isinstance(proof, str) else json.dumps(proof, ensure_ascii=False, indent=1)
    values = view["people"].get(about, {}).get(key, [])
    return {"about": about, "key": key, "value": value, "status": status, "values": json.dumps(values, ensure_ascii=False),
            "rows": [r for r in rows if _plain(r["value"]) == wanted or r["state"] == "current"][-ROWS_LIMIT:],
            "proof": text[:PROOF_LIMIT], "proof_truncated": len(text) > PROOF_LIMIT,
            "scope": ("holds: proof is FrameX's explanation of the fact, rule by rule down to the user's request. "
                      if status == "holds" else
                      "not derived: proof is FrameX's why-not, the conditions that block the fact (for example a "
                      "memory that is no longer current because a later request replaced it). ") +
                     "rows are the requests behind this value and the current one; accepted is not verified truth."}, {
        "mode": "native memory explanation", "policy_sha256": view["policy_sha256"], "program_sha256": evidence["program_sha256"]}


def propose_rule(db, task_row, binding, parameters, binary):
    """The agent drafts a rule block; FrameX checks and previews it; the owner applies it in the memory panel."""
    from . import memory_rules
    try:
        result = memory_rules.propose(db, task_row["id"], binding["profile"], parameters["rule"], parameters["slots"],
                                      parameters["rules"], binary)
    except ValueError as exc:
        raise _refused(str(exc)) from exc
    return {"proposal": result["proposal"], "name": result["name"], "state": "pending owner approval",
            "rows": [{"about": a, "key": k, "value": v, "change": "added"} for a, k, v in result["added"][:ROWS_LIMIT]]
                    + [{"about": a, "key": k, "value": v, "change": "removed"} for a, k, v in result["removed"][:ROWS_LIMIT]],
            "scope": "FrameX parsed the rules and ran them on this memory; rows are what they would add or remove now. "
                     "Nothing changes until the owner applies the proposal in the memory panel (Rules of this memory)."}, {
        "mode": "native rule preview", "proposal": result["proposal"]}
