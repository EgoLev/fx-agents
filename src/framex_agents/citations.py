"""Quote-bound attribution to confirmed captures; never semantic certification."""
import json
from pathlib import Path
import re
import time

from framex import Client
from framex.tools import decode, literal
from . import research
from .runtime import Refused, digest, encode, event, stopped, supervisor_alive

POLICY = Path(__file__).parent / "policies/citations.fx"
SCOPE = "Exact quote occurrence and recorded attribution only; neither claim entailment, truth nor complete citation coverage."
MARKERS = re.compile(r"\[cite:[^\]]*(?:\]|$)")
MAX_MENTIONS = 64


def bind(required, has_sources):
    if type(required) is not bool or required and not has_sources:
        raise ValueError("citation checking requires an explicit boolean and selected web sources or search")
    return {"required": required, "policy": POLICY.read_text()}


def tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS citations (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, call TEXT NOT NULL, marker TEXT NOT NULL,
        state TEXT NOT NULL, policy TEXT NOT NULL, proposal TEXT NOT NULL, capture TEXT,
        result TEXT, evidence TEXT NOT NULL, created REAL NOT NULL,
        UNIQUE(task,call), UNIQUE(task,marker))""")


def project(binary, policy, state, **observations):
    source = policy + "\ncitation[" + "; ".join(f"cite#{key} -> {literal(value)}"
        for key, value in {"state": state, **observations}.items()) + "].\n"
    with Client(binary, request_timeout=5) as client:
        client.load(source)
        states = [decode(r["State"]) for r in client.query("citation[cite#next -> ?State]").get("bindings", [])]
        settled = [decode(r["Value"]) for r in client.query("citation[cite#settled -> ?Value]").get("bindings", [])]
        reasons = sorted(decode(r["Reason"]) for r in client.query("citation[cite#reason -> ?Reason]").get("bindings", []))
        if len(states) > 1 or len(settled) > 1:
            raise ValueError("ambiguous native citation decision")
        state = states[0] if states else None
        proof = client.explain(f"citation[cite#next -> {literal(state)}]") if state else None
    return state, settled[0] if settled else None, reasons, {"program": source, "program_sha256": digest(source.encode()), "proof": proof}


def fields_valid(parameters):
    return (bool(re.fullmatch(r"[a-f0-9]{64}", parameters["text_sha256"]))
            and all(value.strip() and len(value.encode()) <= 2048 and "[cite:" not in value
                    for value in (parameters["claim"], parameters["quote"])))


def snapshot(db, task, config, parameters):
    url = research.selected(db, task, config).get(parameters["source"])
    for row in db.execute("SELECT * FROM web_captures WHERE task=? AND source=? ORDER BY rowid DESC", (task, parameters["source"])):
        if row["url"] == url and research.confirmed(db, row) and json.loads(row["result"])["text_sha256"] == parameters["text_sha256"]:
            return row
    return None


def confirmed(db, row):
    call = db.execute("SELECT request,reply FROM calls WHERE task=? AND name=?", (row["task"], row["call"])).fetchone()
    reply = json.loads(call["reply"]) if call and call["reply"] else {}
    result = json.loads(row["result"]) if row["result"] else None
    proposal = json.loads(row["proposal"])
    if (row["state"] != "accepted" or reply.get("ok") is not True or result is None
            or reply.get("output") != result or result["status"] != "accepted" or result["marker"] != row["marker"]
            or json.loads(call["request"]) != {"tool": "_praxis_cite", "parameters": proposal}
            or any(result[key] != value for key, value in proposal.items()) or not fields_valid(proposal)):
        return False
    capture = db.execute("SELECT * FROM web_captures WHERE id=? AND task=?", (row["capture"], row["task"])).fetchone()
    if capture is None or not research.confirmed(db, capture):
        return False
    captured = json.loads(capture["result"])
    return (result["capture"] == capture["id"] and result["url"] == capture["url"]
            and result["source"] == capture["source"] and result["sha256"] == captured["sha256"]
            and result["text_sha256"] == captured["text_sha256"] and result["quote"] in captured["text"])


def summaries(db, task):
    result = []
    for row in db.execute("SELECT * FROM citations WHERE task=? ORDER BY rowid", (task,)):
        capture = db.execute("SELECT received FROM web_captures WHERE id=? AND task=?", (row["capture"], task)).fetchone()
        result.append({"id": row["id"], "marker": row["marker"], "state": row["state"], "confirmed": confirmed(db, row),
                       "proposal": json.loads(row["proposal"]), "result": json.loads(row["result"]) if row["result"] else None,
                       "source_received": capture["received"] if capture else None, "scope": SCOPE})
    return result


def perform(db, task, config, call, parameters, binary):
    binding = config.get("citations")
    if not binding:
        raise Refused("no pinned citation contract")
    from .delegation import usage
    known, total = usage([dict(row) for row in db.execute("SELECT * FROM calls WHERE task=? ORDER BY rowid", (task,))])
    identifier = digest(encode([task, call]).encode())
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM citations WHERE id=?", (identifier,)).fetchone():
            raise ValueError("citation already has an intention; reconcile instead of repeating it")
        prior = db.execute("SELECT COUNT(*) FROM citations WHERE task=?", (task,)).fetchone()[0]
        state, _, reasons, admission = project(binary, binding["policy"], "requested",
            granted="evidence.cite" in config["capability_grants"], active=not stopped(db, task) and supervisor_alive(),
            priorCitations=prior, tokenLimitEnabled=config["token_limit"] is not None,
            tokenLimit=config["token_limit"] or 0, usageKnown=known, tokensUsed=total)
        if state is None:
            raise ValueError("native citation admission is unknown")
        marker = f"[cite:{prior + 1}]"
        db.execute("INSERT INTO citations VALUES(?,?,?,?,?,?,?,NULL,NULL,?,?)",
            (identifier, task, call, marker, state, binding["policy"], encode(parameters), encode({"admission": admission}), time.time()))
        event(db, task, "citation_intent", {"citation": identifier, "marker": marker, "state": state})
        db.commit()
    except BaseException:
        db.rollback()
        raise
    capture, completion = None, None
    if state == "checking":
        capture = snapshot(db, task, config, parameters)
        with db:
            db.execute("UPDATE citations SET capture=? WHERE id=?", (capture["id"] if capture else None, identifier))
        state, _, reasons, completion = project(binary, binding["policy"], "checking", sourceConfirmed=capture is not None,
            quoteOccurs=capture is not None and parameters["quote"] in json.loads(capture["result"])["text"],
            fieldsValid=fields_valid(parameters))
        if state is None:
            raise ValueError("native citation acceptance is unknown")
    result = dict(parameters, marker=marker, status=state, url=capture["url"] if capture else "",
                  capture=capture["id"] if capture else "", sha256=digest(capture["body"]) if capture else "",
                  reason=" ".join(reasons), citationsUsed=prior + 1)
    with db:
        db.execute("UPDATE citations SET state=?,result=?,evidence=? WHERE id=?",
            (state, encode(result), encode({"admission": admission, "completion": completion}), identifier))
        event(db, task, "citation_result", {"citation": identifier, "state": state})
    return result, {"citation": identifier, "admission": admission, "completion": completion, "scope": SCOPE}


def interrupt(db, task, binary):
    for row in db.execute("SELECT * FROM citations WHERE task=? AND state='checking'", (task,)).fetchall():
        state, _, _, evidence = project(binary, row["policy"], row["state"], interrupted=True)
        db.execute("UPDATE citations SET state=? WHERE id=?", (state, row["id"]))
        event(db, task, "citation_interrupted", {"citation": row["id"], "native": evidence})


def audit(db, task, config, documents, binary):
    """Documents are frozen finish text and currently hash-checked artifact bytes."""
    from . import search
    rows = list(db.execute("SELECT * FROM citations WHERE task=? ORDER BY rowid", (task,)))
    candidates = search.candidates(db, task) if config["search"]["enabled"] else {}
    facts, checks, claims = config["citations"]["policy"], [], []
    lookup = {}
    for index, row in enumerate(rows):
        current = confirmed(db, row)
        proposal = json.loads(row["proposal"])
        lookup[row["marker"]] = (index, current, proposal["claim"])
        facts += f'\ncitation{index}:cite#Record[cite#source -> {literal(proposal["source"])}; cite#confirmed -> {literal(current)}; cite#discovered -> {literal(proposal["source"] in candidates)}].\n'
        _, settled, _, _ = project(binary, row["policy"], row["state"])
        checks.append({"citation": row["marker"], "verified": settled is True,
                       "reason": "citation attempts must be settled"})
    mention_count, mentions_fit = 0, True
    for document, text in documents.items():
        for match in MARKERS.finditer(text):
            if mention_count >= MAX_MENTIONS:
                mentions_fit = False
                break
            index, current, claim = lookup.get(match[0], (-1, False, ""))
            adjacent = bool(claim) and text.endswith(claim + " ", 0, match.start())
            facts += f'\nmention{mention_count}:cite#Mention[cite#record -> citation{index if index >= 0 else "Missing"}; cite#confirmed -> {literal(current)}; cite#claimAdjacent -> {literal(adjacent)}].\n'
            detail = {"document": document, "marker": match[0],
                      "reason": "use an accepted citation immediately after its exact registered claim and one space"}
            if len(match[0]) > 64:
                # Full malformed text remains in the originating proposal/file
                # receipt. Feedback must fit even for eight maximum-size files.
                raw = match[0].encode()
                detail.update(marker=match[0][:64] + "...", marker_utf8_bytes=len(raw), marker_sha256=digest(raw))
            claims.append((f"mention{mention_count}[cite#satisfied -> true]", detail))
            mention_count += 1
        if not mentions_fit:
            break
    facts += f'\nassessment[cite#mentionsFit -> {literal(mentions_fit)}].\n'
    claims.append(("assessment[cite#mentionsSatisfied -> true]", {"reason": "use at most 64 citation marker occurrences across the final answer and required artifacts"}))
    for index, name in enumerate(config["research"]["sources"]):
        facts += f'\nsource{index}:cite#Source[cite#name -> {literal(name)}; cite#required -> true].\n'
        claims.append((f"source{index}[cite#satisfied -> true]", {"source": name,
            "reason": "cite an exact quote from every fixed selected source in the final answer or a required artifact"}))
    empty = any(search.confirmed(db, row) and json.loads(row["result"])["empty"]
                for row in db.execute("SELECT * FROM web_searches WHERE task=?", (task,)))
    facts += f'\nassessment[cite#searchEnabled -> {literal(config["search"]["enabled"])}; cite#hasCandidates -> {literal(bool(candidates))}; cite#confirmedEmpty -> {literal(empty)}].\n'
    claims.append(("assessment[cite#satisfied -> true]", {"reason": "cite at least one confirmed discovered page when search candidates exist; an explicit confirmed empty search needs no page citation"}))
    with Client(binary) as client:
        client.load(facts)
        for claim, detail in claims:
            checks.append(dict(detail, verified=client.query(claim)["status"] == "true", proof=client.explain(claim)))
    return checks
