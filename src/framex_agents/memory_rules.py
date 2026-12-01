"""Rules of a DreamRAG memory that the agent drafts and the owner approves.

A rule block derives new slots from the memory, such as a birthday reminder and a gift idea. The agent proposes
it (propose_rule); FrameX checks it against the profile's own policy, profile and journal and previews what it
would add or remove; nothing changes until the owner applies it in the memory panel. A block may only define its
own new derived slots: every statement is a rule whose head is ?X[slot -> ?V] for one of them, so it cannot
touch the DreamRAG policy (acceptance, supersession, forgetting). Applying stores the previous schema;
an applied block can be removed again.
"""
import hashlib
import json
import re
import time
import uuid

from . import dreamrag

MAX_RULE_BYTES = 8192
MAX_PROPOSALS = 32
HEAD = re.compile(r"\?[A-Z][A-Za-z0-9_]*\[([a-z][a-z0-9_]{0,47}) -> \?[A-Z][A-Za-z0-9_]*\]")
FORBIDDEN = re.compile(r"(?<![A-Za-z0-9_#])(closed|world|import|external|annotate|declare|module|prefix|expect)(?![A-Za-z0-9_])"
                       r"|:-|\?-")
BEGIN = "// ---- rule {name}: {when} ----"
END = "// ---- end rule {name} ----"


def tables(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS memory_rule_proposals (
        id TEXT PRIMARY KEY, profile TEXT NOT NULL, task TEXT, name TEXT NOT NULL, slots TEXT NOT NULL,
        rules TEXT NOT NULL, preview TEXT NOT NULL, schema_sha256 TEXT NOT NULL, state TEXT NOT NULL,
        created REAL NOT NULL, decided REAL);
      CREATE TABLE IF NOT EXISTS memory_rule_changes (
        profile TEXT NOT NULL, created REAL NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
        schema_before TEXT NOT NULL, schema_after TEXT NOT NULL);
    """)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def statements(text):
    """Split F-Logic text into statements at a full stop outside strings that ends a line or the text;
    // comments outside strings are dropped."""
    found, current, quoted, i = [], [], False, 0
    while i < len(text):
        c = text[i]
        if not quoted and text.startswith("//", i):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        current.append(c)
        if c == '"' and (i == 0 or text[i - 1] != "\\"):
            quoted = not quoted
        elif c == "." and not quoted and (i + 1 == len(text) or text[i + 1].isspace()):
            found.append("".join(current).strip())
            current = []
        i += 1
    if "".join(current).strip():
        raise ValueError("every rule ends with a full stop")
    return [s for s in found if s]


def top_level(text, separator):
    """Split text at separator outside strings, parentheses and brackets."""
    parts, depth, quoted, start, i = [], 0, False, 0, 0
    while i < len(text):
        c = text[i]
        if c == '"' and (i == 0 or text[i - 1] != "\\"):
            quoted = not quoted
        elif not quoted and c in "([":
            depth += 1
        elif not quoted and c in ")]":
            depth -= 1
        elif not quoted and depth == 0 and text.startswith(separator, i):
            parts.append(text[start:i])
            start = i + len(separator)
            i = start
            continue
        i += 1
    return parts + [text[start:]]


def check_body(body):
    """The FrameX rule form (a model once wrote Prolog-style commas and date(?Y, ?MD, ?B),
    which loads but derives nothing): conditions joined by AND; a built-in only computes a value after :=."""
    unquoted = re.sub(r'"(?:[^"\\]|\\.)*"', '""', body)
    if len(top_level(unquoted, ",")) > 1:
        raise ValueError("join conditions with AND, not commas: ?X[birthday -> ?MD] AND dr#clock[dr#today -> ?T]")
    for part in top_level(unquoted, " AND "):
        if re.search(r"(?<![#?\w])[a-z_][A-Za-z0-9_]*\(", part) and ":=" not in part:
            raise ValueError("there are no predicate calls: a built-in computes one value after :=, such as "
                             "?D := days(?Date) or ?S := concat(text(?Y), concat(\"-\", ?MD)); in: " + part.strip()[:120])


def check_block(name, slots, rules, stored):
    """The bounds of a proposed block; returns the slots it defines."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name):
        raise ValueError("name the rule with a lowercase identifier such as birthday-reminder")
    if isinstance(slots, str):
        try:
            slots = json.loads(slots)
        except ValueError as exc:
            raise ValueError('slots is a JSON object such as {"reminder": "what it holds"}') from exc
    if not isinstance(slots, dict) or not 1 <= len(slots) <= 4:
        raise ValueError("a rule defines 1..4 new derived slots, each with a short description")
    taken = set(stored["keys"]) | set(stored.get("derived", {}))
    for slot, text in slots.items():
        if not isinstance(slot, str) or not re.fullmatch(dreamrag.SLOT, slot) or slot in dreamrag.RESERVED:
            raise ValueError(f"{slot!r}: slots are lowercase identifiers such as gift_idea")
        if slot in taken:
            raise ValueError(f"{slot} already exists in this memory; choose a new slot name")
        if not isinstance(text, str) or not text.strip() or len(text) > 300:
            raise ValueError(f"describe {slot} in at most 300 characters")
    if not isinstance(rules, str) or not rules.strip() or len(rules.encode()) > MAX_RULE_BYTES:
        raise ValueError(f"the rules are F-Logic text of at most {MAX_RULE_BYTES} bytes")
    if FORBIDDEN.search("\n".join(line.split("//", 1)[0] for line in rules.splitlines())):
        raise ValueError("a memory rule only derives slots: no declarations, imports, external requests or queries")
    defined = set()
    for statement in statements(rules):
        if "<-" not in statement:
            raise ValueError("only rules (head <- body), no facts: the memory's facts come from what users say")
        head = HEAD.fullmatch(statement.split("<-", 1)[0].strip())
        check_body(statement.split("<-", 1)[1])
        if not head or head[1] not in slots:
            raise ValueError("every rule head is ?X[slot -> ?V] for one of the proposed slots ("
                             + ", ".join(slots) + "); the DreamRAG policy and the stored slots stay as they are")
        defined.add(head[1])
    if defined != set(slots):
        raise ValueError("define every proposed slot by at least one rule: missing " + ", ".join(sorted(set(slots) - defined)))
    return slots


def with_block(stored, name, slots, rules):
    when = time.strftime("%Y-%m-%d", time.gmtime())
    block = "\n".join([BEGIN.format(name=name, when=when), rules.strip(), END.format(name=name)])
    extension = (stored.get("extension", "").rstrip() + "\n\n" + block).strip() + "\n"
    derived = {**stored.get("derived", {}), **slots}
    return dreamrag.schema(stored["people"], stored["keys"], extension, derived, stored.get("descriptions"),
                              stored.get("sensitive"), stored.get("relations"),
                              # Stream 4 (RO-3): keep every profile setting through a rule edit.
                              stored.get("procedures"), stored.get("fallback"), stored.get("embedder"),
                              stored.get("forgetting_days"))


def without_block(stored, name):
    pattern = re.compile(r"\n*// ---- rule " + re.escape(name) + r": [0-9-]+ ----\n(.*?)\n// ---- end rule "
                         + re.escape(name) + r" ----\n?", re.S)
    match = pattern.search(stored.get("extension", ""))
    if not match:
        raise ValueError(f"no approved rule {name} in this memory")
    gone = {HEAD.fullmatch(s.split("<-", 1)[0].strip())[1] for s in statements(match[1])}
    rest = pattern.sub("\n", stored["extension"]).strip()
    extension = rest + "\n" if rest else ""
    derived = {k: v for k, v in stored.get("derived", {}).items() if k not in gone}
    descriptions = {k: v for k, v in (stored.get("descriptions") or {}).items() if k not in gone}
    return dreamrag.schema(stored["people"], stored["keys"], extension, derived or None, descriptions or None,
                              stored.get("sensitive"), stored.get("relations"),
                              # Stream 4 (RO-3): keep every profile setting through a rule edit.
                              stored.get("procedures"), stored.get("fallback"), stored.get("embedder"),
                              stored.get("forgetting_days"))


def approved(stored):
    """The approved rule blocks of a profile: name, date and text."""
    return [{"name": m[1], "approved": m[2], "rules": m[3]} for m in re.finditer(
        r"// ---- rule ([a-z][a-z0-9_-]*): ([0-9-]+) ----\n(.*?)\n// ---- end rule \1 ----", stored.get("extension", ""), re.S)]


def facts(view):
    return {(p, k, v) for p, slots in view["people"].items() for k, vs in slots.items() for v in vs}


def preview(db, profile, new_stored, binary):
    """What the memory would show with new_stored instead of its schema: (added, removed), each a sorted list."""
    from . import memory
    row = dict(memory.profile_row(db, profile, binary))
    binding = memory.bind(db, profile, None, binary)
    before, _ = memory.project(db, binding, binary)
    candidate = dict(row, schema_json=json.dumps(new_stored))
    try:
        after, _ = dreamrag.project(db, binding, candidate, binary)
    except Exception as exc:  # a parse or evaluation error of the proposed rules, as FrameX reports it
        raise ValueError("FrameX refused the rules: " + str(exc)[:2000]) from exc
    old, new = facts(before), facts(after)
    return sorted(new - old), sorted(old - new)


def propose(db, task, profile, name, slots, rules, binary):
    from . import memory
    row = memory.profile_row(db, profile, binary)
    stored = json.loads(row["schema_json"])
    slots = check_block(name, slots, rules, stored)
    new = with_block(stored, name, slots, rules)
    added, removed = preview(db, profile, new, binary)
    identifier = "rule_" + uuid.uuid4().hex
    shown = {"added": [list(f) for f in added], "removed": [list(f) for f in removed]}
    own = not db.in_transaction
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        pending = db.execute("SELECT COUNT(*) FROM memory_rule_proposals WHERE profile=? AND state='pending'",
                             (profile,)).fetchone()[0]
        if pending >= MAX_PROPOSALS:
            raise ValueError(f"{MAX_PROPOSALS} rule proposals await the owner; apply or reject some first")
        db.execute("INSERT INTO memory_rule_proposals VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                   (identifier, profile, task, name, json.dumps(slots, ensure_ascii=False), rules,
                    json.dumps(shown, ensure_ascii=False), digest(row["schema_json"]), "pending", time.time()))
        if own:
            db.commit()
    except BaseException:
        if own:
            db.rollback()
        raise
    return {"proposal": identifier, "name": name, "added": added, "removed": removed}


def listing(db, profile):
    rows = db.execute("SELECT * FROM memory_rule_proposals WHERE profile=? AND state='pending' ORDER BY created DESC",
                      (profile,)).fetchall()
    return [{"id": r["id"], "name": r["name"], "slots": json.loads(r["slots"]), "rules": r["rules"],
             "preview": json.loads(r["preview"]), "created": r["created"]} for r in rows]


def decide(db, profile, proposal, decision, binary):
    """The owner applies or rejects a pending proposal; applying rechecks it against the memory as it is now."""
    from . import memory
    if decision not in {"apply", "reject"}:
        raise ValueError("decide apply or reject")
    db.execute("BEGIN IMMEDIATE")
    try:
        found = db.execute("SELECT * FROM memory_rule_proposals WHERE id=? AND profile=? AND state='pending'",
                           (proposal, profile)).fetchone()
        if found is None:
            raise ValueError("no pending rule proposal with this id")
        result = {"proposal": proposal, "name": found["name"], "state": "rejected"}
        if decision == "apply":
            row = memory.profile_row(db, profile, binary)
            stored = json.loads(row["schema_json"])
            slots = check_block(found["name"], json.loads(found["slots"]), found["rules"], stored)
            new = with_block(stored, found["name"], slots, found["rules"])
            added, removed = preview(db, profile, new, binary)
            text = memory.encode(new)
            db.execute("UPDATE memory_profiles SET schema_json=? WHERE name=?", (text, profile))
            db.execute("INSERT INTO memory_rule_changes VALUES (?,?,?,?,?,?)",
                       (profile, time.time(), "apply", found["name"], row["schema_json"], text))
            result = {"proposal": proposal, "name": found["name"], "state": "applied", "added": added, "removed": removed}
        db.execute("UPDATE memory_rule_proposals SET state=?, decided=? WHERE id=?", (result["state"], time.time(), proposal))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if decision == "apply":
        dreamrag.export(db, profile, binary)
    return result


def remove(db, profile, name, binary):
    from . import memory
    db.execute("BEGIN IMMEDIATE")
    try:
        row = memory.profile_row(db, profile, binary)
        new = without_block(json.loads(row["schema_json"]), name)
        added, removed = preview(db, profile, new, binary)
        text = memory.encode(new)
        db.execute("UPDATE memory_profiles SET schema_json=? WHERE name=?", (text, profile))
        db.execute("INSERT INTO memory_rule_changes VALUES (?,?,?,?,?,?)",
                   (profile, time.time(), "remove", name, row["schema_json"], text))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    dreamrag.export(db, profile, binary)
    return {"name": name, "state": "removed", "removed": removed, "added": added}
