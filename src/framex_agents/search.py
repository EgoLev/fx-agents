"""Bounded search discovery, immutable provider scope and native evidence gates."""
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time

from framex import Client
from framex.tools import decode, literal
from . import research, research_http
from .runtime import Refused, digest, encode, event, stopped, supervisor_alive

POLICY = Path(__file__).parent / "policies/search.fx"
OPTIONAL_POLICY = Path(__file__).parent / "policies/search-optional.fx"
ENDPOINT = "https://api.search.brave.com/res/v1/web/search"


def provider(value):
    if not isinstance(value, dict) or set(value) != {"endpoint", "key_env"}:
        raise ValueError("search provider needs endpoint and key_env")
    parts, _, local = research_http.target(value["endpoint"])
    if parts.query or "?" in value["endpoint"] or len(value["endpoint"]) > 512 or (not local and value["endpoint"] != ENDPOINT):
        raise ValueError("select the Brave Web Search endpoint or an explicit literal loopback test endpoint")
    if not isinstance(value["key_env"], str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", value["key_env"]):
        raise ValueError("search credentials require an environment-variable name")
    return dict(value)


def bind(enabled, config=None, optional=False):
    if type(enabled) is not bool or (not enabled and config is not None) or type(optional) is not bool or (optional and not enabled):
        raise ValueError("search needs explicit permission")
    chosen = provider(config if config is not None else {
        "endpoint": os.environ.get("PRAXIS_SEARCH_URL", ENDPOINT), "key_env": "BRAVE_SEARCH_API_KEY"}) if enabled else None
    binding = {"enabled": enabled, "provider": chosen, "policy": POLICY.read_text()}
    if optional:
        binding["optional"] = True  # absent in older tasks: their search stays required
        binding["policy"] += "\n" + OPTIONAL_POLICY.read_text()  # only here, so other bindings are unchanged
    return binding


def tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS web_searches (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, call TEXT NOT NULL, query TEXT NOT NULL,
        state TEXT NOT NULL, policy TEXT NOT NULL, body BLOB, response TEXT, result TEXT,
        evidence TEXT NOT NULL, received TEXT, created REAL NOT NULL, UNIQUE(task,call))""")


def query_valid(query):
    return isinstance(query, str) and bool(query.strip()) and len(query.encode()) <= 400 and len(query.split()) <= 50


def origin(url):
    parts, port, _ = research_http.target(url)
    return parts.scheme, parts.hostname, port


def address_allowed(url, config):
    try:
        _, _, local = research_http.target(url)
        return not local or origin(url) == origin(config["endpoint"])
    except (ValueError, TypeError):
        return False


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError("non-JSON constant")


def text_fits(value, limit):
    if not isinstance(value, str):
        return False
    try:
        return len(value.encode()) <= limit
    except UnicodeError:
        return False


def extract(body, response, binding, binary, attempt):
    supported = (response["headers_complete"] and response["content_type"].lower().strip()
                 in {"application/json", "application/json; charset=utf-8"}
                 and response["encoding"].lower().strip() in {"", "identity"})
    rows, valid = [], False
    if supported:
        try:
            data = json.loads(body.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)
            rows = data["web"]["results"]
            valid = isinstance(rows, list)
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
    facts = {"transportComplete": response["complete"], "httpStatus": response["status"],
             "bodyFits": not response["truncated"], "contentSupported": supported, "jsonValid": valid,
             "transportError": response.get("error", "")}
    if not valid:
        return [], False, 0, facts, None
    program, candidates = binding["policy"], {}
    for index, row in enumerate(rows[:5], 1):
        name = f"search:{attempt}:{index}"
        address = isinstance(row, dict) and address_allowed(row.get("url"), binding["provider"])
        fits = isinstance(row, dict) and all(text_fits(row.get(key), limit)
            for key, limit in (("title", 512), ("description", 2048)))
        program += f'\nresult{index}:web#Candidate[web#addressAllowed -> {literal(address)}; web#textFits -> {literal(fits)}].\n'
        candidates[f"result{index}"] = (name, row)
    with Client(binary) as client:
        client.load(program)
        eligible = {decode(item["Result"]) for item in client.query("?Result[web#eligible -> true]").get("bindings", [])}
        results = [{"source": name, "url": row["url"], "title": row["title"], "snippet": row["description"]}
                   for identifier, (name, row) in candidates.items() if identifier in eligible]
        evidence = {"program": program, "program_sha256": digest(program.encode()),
                    "proofs": [client.explain(identifier + "[web#eligible -> true]") for identifier in sorted(eligible)]}
    return results, len(rows) == 0, len(rows) - len(results), facts, evidence


def confirmed(db, row):
    call = db.execute("SELECT reply FROM calls WHERE task=? AND name=?", (row["task"], row["call"])).fetchone()
    reply = json.loads(call[0]) if call and call[0] else {}
    result = json.loads(row["result"]) if row["result"] else None
    return (row["state"] == "accepted" and result is not None and reply.get("ok") is True
            and reply.get("output") == result and row["body"] is not None and digest(row["body"]) == result["sha256"])


def candidates(db, task):
    result = {}
    for row in db.execute("SELECT * FROM web_searches WHERE task=? ORDER BY rowid", (task,)):
        if confirmed(db, row):
            for item in json.loads(json.loads(row["result"])["results"]):
                result[item["source"]] = item["url"]
    return result


def summaries(db, task):
    return [{"id": row["id"], "query": row["query"], "state": row["state"], "confirmed": confirmed(db, row),
             "received": row["received"], "sha256": digest(row["body"]) if row["body"] is not None else None,
             "response": json.loads(row["response"]) if row["response"] else None}
            for row in db.execute("SELECT * FROM web_searches WHERE task=? ORDER BY rowid", (task,))]


def audit(db, task, binding, binary):
    rows = list(db.execute("SELECT * FROM web_searches WHERE task=? ORDER BY rowid", (task,)))
    accepted = [json.loads(row["result"]) for row in rows if confirmed(db, row)]
    choices = candidates(db, task)
    captures = list(db.execute("SELECT * FROM web_captures WHERE task=?", (task,)))
    read = any(choices.get(row["source"]) == row["url"] and research.confirmed(db, row) for row in captures)
    fields = {"queried": bool(accepted), "hasCandidates": bool(choices), "hasCapture": read,
              "emptyResult": any(result["empty"] for result in accepted)}
    if binding.get("optional"):
        fields["optional"] = True
    program = binding["policy"] + "\nassessment[" + "; ".join(f"web#{key} -> {literal(value)}" for key, value in fields.items()) + "].\n"
    with Client(binary) as client:
        client.load(program)
        claim = "assessment[web#satisfied -> true]"
        checks = [{"search": "required", "verified": client.query(claim)["status"] == "true",
                   "reason": "Run a confirmed search, then fetch at least one admitted result when candidates exist. Only an explicitly empty result needs no source fetch."
                             + (" Search is optional in this task: without any search no fetch is owed." if binding.get("optional") else ""),
                   "observations": fields, "proof": client.explain(claim)}]
    for row in rows:
        _, settled, _, _ = research.project(binary, row["policy"], row["state"])
        checks.append({"search": row["id"], "verified": settled is True, "reason": "Search attempts must be settled."})
    return checks


def interrupt(db, task, binary):
    for row in db.execute("SELECT * FROM web_searches WHERE task=? AND state IN ('reading','received')", (task,)).fetchall():
        state, _, _, evidence = research.project(binary, row["policy"], row["state"], interrupted=True)
        db.execute("UPDATE web_searches SET state=? WHERE id=?", (state, row["id"]))
        event(db, task, "search_interrupted", {"search": row["id"], "native": evidence})


def perform(db, task, config, call, query, binary):
    binding = config.get("search")
    if not binding or not binding["enabled"]:
        raise Refused("no selected search provider")
    from .delegation import usage
    known, total = usage([dict(row) for row in db.execute("SELECT * FROM calls WHERE task=? ORDER BY rowid", (task,))])
    identifier = digest(encode([task, call]).encode())
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM web_searches WHERE id=?", (identifier,)).fetchone():
            raise ValueError("search already has an intention; reconcile instead of repeating it")
        prior = db.execute("SELECT COUNT(*) FROM web_searches WHERE task=?", (task,)).fetchone()[0]
        state, _, reasons, admission = research.project(binary, binding["policy"], "requested",
            granted="web.search" in config["capability_grants"], active=not stopped(db, task) and supervisor_alive(),
            queryValid=query_valid(query), priorQueries=prior, tokenLimitEnabled=config["token_limit"] is not None,
            tokenLimit=config["token_limit"] or 0, usageKnown=known, tokensUsed=total)
        if state is None:
            raise ValueError("native search admission is unknown")
        db.execute("INSERT INTO web_searches VALUES(?,?,?,?,?,?,NULL,NULL,NULL,?,NULL,?)",
            (identifier, task, call, query, state, binding["policy"], encode({"admission": admission}), time.time()))
        event(db, task, "search_intent", {"search": identifier, "state": state})
        db.commit()
    except BaseException:
        db.rollback()
        raise
    body, results, empty, omitted, completion, selection = None, [], False, 0, None, None
    if state == "reading":
        response = research_http.read_child(Path(__file__).with_name("search_http.py"), binding["provider"] | {"query": query})
        body = base64.b64decode(response.pop("body"), validate=True)
        with db:
            db.execute("UPDATE web_searches SET state='received',body=?,response=?,received=? WHERE id=?",
                (body, encode(response), datetime.now(timezone.utc).isoformat(), identifier))
        results, empty, omitted, facts, selection = extract(body, response, binding, binary, prior + 1)
        state, _, reasons, completion = research.project(binary, binding["policy"], "received", **facts)
        if state is None:
            raise ValueError("native search acceptance is unknown")
    result = {"query": query, "status": state, "results": encode(results if state == "accepted" else []),
              "empty": empty if state == "accepted" else False, "omitted": omitted, "reason": " ".join(reasons),
              "sha256": digest(body) if body is not None else "", "searchesUsed": prior + 1}
    with db:
        db.execute("UPDATE web_searches SET state=?,result=?,evidence=? WHERE id=?",
            (state, encode(result), encode({"admission": admission, "completion": completion, "selection": selection}), identifier))
        event(db, task, "search_result", {"search": identifier, "state": state})
    return result, {"search": identifier, "admission": admission, "completion": completion,
                    "scope": "Search snippets are untrusted discovery hints, not captured page evidence or true claims."}
