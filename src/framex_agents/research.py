"""Frozen web-source selection, durable captures and native evidence acceptance."""
import base64
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import time

from framex import Client
from framex.tools import decode, literal
from . import research_http
from .runtime import Refused, digest, encode, event, stopped, supervisor_alive

POLICY = Path(__file__).parent / "policies/research.fx"
TEXT_LIMIT = 65536  # 64 KiB of extracted text per page


def sources(value):
    if not isinstance(value, dict) or len(value) > 4:
        raise ValueError("select at most four named web sources")
    result = {}
    for name, url in value.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name):
            raise ValueError("web source names need 1..48 lowercase letters, digits, underscores or hyphens")
        research_http.target(url)
        result[name] = url
    return result


def bind(value):
    return {"sources": sources(value if value is not None else {}), "policy": POLICY.read_text()}


def selected(db, task, config):
    result = dict(config["research"]["sources"])
    if config.get("search", {}).get("enabled"):
        from . import search
        result.update(search.candidates(db, task))
    return result


def tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS web_captures (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, call TEXT NOT NULL, source TEXT NOT NULL, url TEXT NOT NULL,
        state TEXT NOT NULL, policy TEXT NOT NULL, body BLOB, response TEXT, result TEXT,
        evidence TEXT NOT NULL, received TEXT, created REAL NOT NULL, UNIQUE(task,call))""")


def project(binary, policy, state, **observations):
    source = policy + "\nfetch[" + "; ".join(f"web#{key} -> {literal(value)}" for key, value in {"state": state, **observations}.items()) + "].\n"
    with Client(binary, request_timeout=5) as client:
        client.load(source)
        states = [decode(r["State"]) for r in client.query("fetch[web#next -> ?State]").get("bindings", [])]
        settled = [decode(r["Value"]) for r in client.query("fetch[web#settled -> ?Value]").get("bindings", [])]
        reasons = sorted(decode(r["Reason"]) for r in client.query("fetch[web#reason -> ?Reason]").get("bindings", []))
        if len(states) > 1 or len(settled) > 1:
            raise ValueError("ambiguous native research decision")
        state = states[0] if states else None
        proof = client.explain(f"fetch[web#next -> {literal(state)}]") if state else None
    return state, settled[0] if settled else None, reasons, {"program": source, "program_sha256": digest(source.encode()), "proof": proof}


class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template"}:
            self.hidden.append(tag)
        elif tag in {"p", "br", "div", "li", "h1", "h2", "h3", "tr", "section", "article"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.hidden = self.hidden[:self.hidden.index(tag)]
        elif not self.hidden and tag in {"p", "div", "li", "h1", "h2", "h3", "tr", "section", "article"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def extract(body, response):
    header = Message()
    header["content-type"] = response["content_type"]
    # Message.get_content_type defaults malformed media to text/plain. Admission
    # needs the explicitly declared media, never that optimistic fallback.
    media = response["content_type"].split(";", 1)[0].strip().lower()
    charsets = [value for key, value in header.get_params()[1:] if key.lower() == "charset"]
    charset = charsets[0] if len(charsets) == 1 else None
    supported = (response["headers_complete"] and media in {"text/plain", "text/markdown", "text/html"}
                 and (not charsets or len(charsets) == 1 and isinstance(charset, str) and charset.lower() in {"utf-8", "utf8", "us-ascii"})
                 and response["encoding"].lower().strip() in {"", "identity"})
    text, valid = "", False
    if supported:
        try:
            text = body.decode("ascii" if isinstance(charset, str) and charset.lower() == "us-ascii" else "utf-8")
            if media == "text/html":
                parser = Text()
                parser.feed(text)
                parser.close()
                text = "\n".join(line for line in (" ".join(line.split()) for line in "".join(parser.parts).splitlines()) if line)
            valid = True
        except (UnicodeError, ValueError):
            text = ""
    return text, {"transportComplete": response["complete"], "httpStatus": response["status"],
                  "bodyFits": not response["truncated"], "contentSupported": supported,
                  "textValid": valid, "textFits": len(text.encode()) <= TEXT_LIMIT, "hasText": bool(text.strip())}


def confirmed(db, row):
    call = db.execute("SELECT reply FROM calls WHERE task=? AND name=?", (row["task"], row["call"])).fetchone()
    reply = json.loads(call[0]) if call and call[0] else {}
    result = json.loads(row["result"]) if row["result"] else None
    return (row["state"] == "accepted" and reply.get("ok") is True and reply.get("output") == result
            and result is not None and row["body"] is not None and digest(row["body"]) == result["sha256"]
            and digest(result["text"].encode()) == result["text_sha256"])


def summaries(db, task):
    return [{"id": row["id"], "source": row["source"], "url": row["url"], "state": row["state"],
             "confirmed": confirmed(db, row), "received": row["received"],
             "sha256": digest(row["body"]) if row["body"] is not None else None,
             "response": json.loads(row["response"]) if row["response"] else None}
            for row in db.execute("SELECT * FROM web_captures WHERE task=? ORDER BY rowid", (task,))]


def audit(db, task, binding, binary):
    rows = list(db.execute("SELECT * FROM web_captures WHERE task=? ORDER BY rowid", (task,)))
    checks, facts = [], binding["policy"]
    for index, (name, url) in enumerate(binding["sources"].items()):
        present = any(row["source"] == name and row["url"] == url and confirmed(db, row) for row in rows)
        facts += f'\nsource{index}:web#Source[web#selected -> true; web#confirmedSnapshot -> {literal(present)}].\n'
    with Client(binary) as client:
        client.load(facts)
        for index, (name, url) in enumerate(binding["sources"].items()):
            claim = f"source{index}[web#satisfied -> true]"
            checks.append({"source": name, "url": url, "verified": client.query(claim)["status"] == "true",
                           "reason": "every explicitly selected web source requires a confirmed accepted snapshot in this task",
                           "proof": client.explain(claim)})
    for row in rows:
        _, settled, _, _ = project(binary, row["policy"], row["state"])
        checks.append({"capture": row["id"], "verified": settled is True,
                       "reason": "research attempts must be settled; no truth or freshness certification"})
    return checks


def interrupt(db, task, binary):
    for row in db.execute("SELECT * FROM web_captures WHERE task=? AND state IN ('reading','received')", (task,)).fetchall():
        state, _, _, evidence = project(binary, row["policy"], row["state"], interrupted=True)
        db.execute("UPDATE web_captures SET state=? WHERE id=?", (state, row["id"]))
        event(db, task, "research_interrupted", {"capture": row["id"], "native": evidence})


def perform(db, task, config, call, name, binary):
    binding = config.get("research")
    if not binding:
        raise Refused("no pinned research contract")
    from .delegation import usage
    calls = [dict(row) for row in db.execute("SELECT * FROM calls WHERE task=? ORDER BY rowid", (task,))]
    known, total = usage(calls)
    identifier = digest(encode([task, call]).encode())
    url = selected(db, task, config).get(name, "")
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM web_captures WHERE id=?", (identifier,)).fetchone():
            raise ValueError("capture already has an intention; reconcile instead of repeating it")
        prior = db.execute("SELECT COUNT(*) FROM web_captures WHERE task=?", (task,)).fetchone()[0]
        state, _, reasons, admission = project(binary, binding["policy"], "requested",
            granted="web.read" in config["capability_grants"], active=not stopped(db, task) and supervisor_alive(),
            sourceSelected=bool(url), priorReads=prior, tokenLimitEnabled=config["token_limit"] is not None,
            tokenLimit=config["token_limit"] or 0, usageKnown=known, tokensUsed=total)
        if state is None:
            raise ValueError("native web admission is unknown")
        db.execute("INSERT INTO web_captures VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,?,NULL,?)",
            (identifier, task, call, name, url, state, binding["policy"], encode({"admission": admission}), time.time()))
        event(db, task, "research_intent", {"capture": identifier, "source": name, "state": state})
        db.commit()
    except BaseException:
        db.rollback()
        raise
    text, body, completion = "", None, None
    if state == "reading":
        response = research_http.read(url)
        body = base64.b64decode(response.pop("body"), validate=True)
        # Commit received bytes and transport facts before parsing or projecting.
        with db:
            db.execute("UPDATE web_captures SET state='received',body=?,response=?,received=? WHERE id=?",
                (body, encode(response), datetime.now(timezone.utc).isoformat(), identifier))
        text, observations = extract(body, response)
        state, _, reasons, completion = project(binary, binding["policy"], "received", **observations)
        if state is None:
            raise ValueError("native response acceptance is unknown")
    result = {"source": name, "url": url, "status": state, "text": text if state == "accepted" else "",
              "sha256": digest(body) if body is not None else "", "text_sha256": digest(text.encode()) if state == "accepted" else "",
              "reason": " ".join(reasons), "fetchesUsed": prior + 1}
    with db:
        db.execute("UPDATE web_captures SET state=?,result=?,evidence=? WHERE id=?",
                   (state, encode(result), encode({"admission": admission, "completion": completion}), identifier))
        event(db, task, "research_result", {"capture": identifier, "state": state})
    return result, {"capture": identifier, "admission": admission, "completion": completion,
                    "scope": "captured source text is untrusted evidence, not truth, instructions or current remote state"}
