"""Local memory storage and native projections; admission policy is F-Logic."""
import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from framex import Client
from framex.tools import decode, literal

from . import dreamrag

VERSION = "praxis-memory-1"
POLICY = Path(__file__).parent / "policies/memory.fx"
MAX_CLAIMS = 64


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def tables(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS memory_profiles (
        name TEXT PRIMARY KEY, schema_json TEXT NOT NULL, policy TEXT NOT NULL,
        policy_hash TEXT NOT NULL, engine_hash TEXT NOT NULL, revision INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS memory_sources (
        id TEXT PRIMARY KEY, profile TEXT NOT NULL, task TEXT NOT NULL, text TEXT NOT NULL,
        origin TEXT NOT NULL, source_order INTEGER NOT NULL, active INTEGER NOT NULL,
        UNIQUE(profile,task));
      CREATE TABLE IF NOT EXISTS memory_claims (
        id TEXT PRIMARY KEY, source TEXT NOT NULL, task TEXT NOT NULL, call TEXT NOT NULL,
        key TEXT NOT NULL, value TEXT NOT NULL, quote TEXT NOT NULL, quote_found INTEGER NOT NULL,
        UNIQUE(task,call));
      CREATE TABLE IF NOT EXISTS memory_changes (
        profile TEXT NOT NULL, revision INTEGER NOT NULL, task TEXT, kind TEXT NOT NULL,
        payload TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(profile,revision));
      CREATE TABLE IF NOT EXISTS memory_views (
        id TEXT PRIMARY KEY, profile TEXT NOT NULL, revision INTEGER NOT NULL, task TEXT,
        call TEXT, view TEXT NOT NULL, evidence TEXT NOT NULL);
    """)
    dreamrag.tables(db)
    from . import memory_rules
    memory_rules.tables(db)


def name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value):
        raise ValueError("memory names must be lowercase identifiers of at most 48 characters")
    return value


def initialize(db, profile, schema, binary):
    name(profile)
    if dreamrag.is_dreamrag(schema):
        return _initialize_dreamrag(db, profile, schema, binary)
    if not isinstance(schema, dict) or not 1 <= len(schema) <= 8:
        raise ValueError("define 1..8 memory keys")
    for key, cardinality in schema.items():
        name(key)
        if cardinality not in {"single", "many"}:
            raise ValueError("memory cardinality must be single or many")
    policy = POLICY.read_text()
    with Client(binary) as client:
        client.load(policy)
    with db:
        db.execute("INSERT INTO memory_profiles VALUES(?,?,?,?,?,0)", (
            profile, encode(schema), policy, digest(policy), hashlib.sha256(Path(binary).read_bytes()).hexdigest()))
    return {"profile": profile, "schema": schema, "revision": 0, "version": VERSION}


def _initialize_dreamrag(db, profile, schema, binary):
    stored = dreamrag.schema(schema.get("people"), schema.get("keys"), schema.get("extension", ""),
                                schema.get("derived"), schema.get("descriptions"), schema.get("sensitive"),
                                schema.get("relations"), schema.get("procedures"),
                                # Stream 4 (RO-3): these settings used to be dropped silently on init.
                                schema.get("fallback"), schema.get("embedder"), schema.get("forgetting_days"))
    policy = dreamrag.POLICY.read_text()
    with Client(binary) as client:
        client.load(policy + "\n" + dreamrag.profile_source(stored))
    with db:
        db.execute("INSERT INTO memory_profiles VALUES(?,?,?,?,?,0)", (
            profile, encode(stored), policy, digest(policy), hashlib.sha256(Path(binary).read_bytes()).hexdigest()))
    folder = dreamrag.export(db, profile, binary)
    return {"profile": profile, "schema": stored, "revision": 0, "version": VERSION, "kind": dreamrag.KIND,
            "files": str(folder) if folder else None}


def profile_row(db, profile, binary):
    row = db.execute("SELECT * FROM memory_profiles WHERE name=?", (profile,)).fetchone()
    if row is None:
        raise ValueError("unknown memory profile")
    rag = dreamrag.is_dreamrag(json.loads(row["schema_json"]))
    expected = dreamrag.POLICY if rag else POLICY
    if digest(row["policy"]) != row["policy_hash"]:
        raise ValueError("memory policy changed; explicit migration is required")
    if row["engine_hash"] != hashlib.sha256(Path(binary).read_bytes()).hexdigest():
        raise ValueError("memory engine fingerprint changed; use the original engine")
    if row["policy_hash"] != digest(expected.read_text()):
        if not rag:
            raise ValueError("memory policy changed; explicit migration is required")
        row = _migrate_dreamrag(db, row, binary)
    return row


def _migrate_dreamrag(db, row, binary):
    """A DreamRAG profile under an earlier policy (DreamRAG lite included) moves to the current one. The journal,
    the user's requests and the model's proposals, stays as it was; the rules decide again over it. The kind and the
    namespace of the profile's own rules follow (migrate), the archive is derived and starts empty, and the change is
    recorded with both policy hashes. The new rules must load with the profile, or nothing changes."""
    stored = dreamrag.migrate(json.loads(row["schema_json"]))
    policy = dreamrag.POLICY.read_text()
    with Client(binary) as client:
        client.load(policy + "\n" + dreamrag.profile_source(stored))
    own = not db.in_transaction
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        revision = row["revision"] + 1
        db.execute("UPDATE memory_profiles SET schema_json=?, policy=?, policy_hash=?, revision=? WHERE name=?",
                   (encode(stored), policy, digest(policy), revision, row["name"]))
        db.execute("UPDATE memory_rule_proposals SET rules=replace(rules, 'lite#', 'dr#') WHERE profile=?", (row["name"],))
        db.execute("DELETE FROM dreamrag_archive WHERE profile=?", (row["name"],))
        db.execute("INSERT INTO memory_changes VALUES(?,?,?,?,?,?)", (
            row["name"], revision, None, "migration",
            encode({"from_policy_sha256": row["policy_hash"], "to_policy_sha256": digest(policy), "kind": dreamrag.KIND}),
            time.time()))
        if own:
            db.commit()
    except BaseException:
        if own:
            db.rollback()
        raise
    return db.execute("SELECT * FROM memory_profiles WHERE name=?", (row["name"],)).fetchone()


def bind(db, profile, keys, binary):
    row = profile_row(db, profile, binary)
    schema = json.loads(row["schema_json"])
    rag = dreamrag.is_dreamrag(schema)
    declared = schema["keys"] if rag else schema
    keys = sorted(declared if keys is None else set(keys))
    if not keys or not set(keys) <= set(declared):
        raise ValueError("select at least one declared memory key")
    binding = {"version": VERSION, "profile": profile, "keys": keys, "revision": row["revision"],
               "schema_sha256": digest(row["schema_json"]), "policy_sha256": row["policy_hash"]}
    if rag:  # only DreamRAG bindings carry these fields; classic bindings keep their shape
        binding.update(kind=dreamrag.KIND, people=schema["people"])
    return binding


def check_revision(db, task, binding, binary):
    if binding["version"] != VERSION:
        raise ValueError("unsupported memory binding version")
    row = profile_row(db, binding["profile"], binary)
    if dreamrag.is_kind(binding.get("kind")):
        # DreamRAG: a code or policy update must not invalidate the memory, so a task and a continued conversation always
        # work with the memory as it is now. Other conversations, forgetting, dreams, migrations and approved rules
        # change it; every step's recall shows the current view.
        return row
    if digest(row["schema_json"]) != binding["schema_sha256"] or row["policy_hash"] != binding["policy_sha256"]:
        raise ValueError("memory binding changed")
    revision = db.execute("SELECT MAX(revision) FROM memory_changes WHERE profile=? AND task=?",
                          (binding["profile"], task)).fetchone()[0]
    expected = max(binding["revision"], revision or 0)
    if row["revision"] != expected:
        raise ValueError("memory changed outside this task; start a new task with fresh memory and no parent conversation")
    return row


def project(db, binding, binary, request=None, task=None):
    own_transaction = not db.in_transaction
    if own_transaction:
        db.execute("BEGIN")
    try:
        result = _project(db, binding, binary, request, task)
        if own_transaction:
            db.commit()
        return result
    except BaseException:
        if own_transaction:
            db.rollback()
        raise


def _project(db, binding, binary, request=None, task=None):
    profile = profile_row(db, binding["profile"], binary)
    schema = json.loads(profile["schema_json"])
    if dreamrag.is_dreamrag(schema):
        return dreamrag.project(db, binding, profile, binary, request, task)
    keys = binding["keys"]
    key_ids = {key: f'`key_{name(key)}`' for key in keys}
    source = profile["policy"] + "\n"
    for key in keys:
        source += f'{key_ids[key]}:mem#Key[mem#name -> {literal(key)}; mem#single -> {literal(schema[key] == "single")}].\n'
    rows = [dict(row) for row in db.execute("""SELECT c.*, s.text AS source_text, s.origin, s.source_order, s.active
        FROM memory_claims c JOIN memory_sources s ON c.source=s.id
        WHERE s.profile=? ORDER BY s.source_order,c.id""", (binding["profile"],)) if row["key"] in keys]
    if len(rows) > MAX_CLAIMS:
        raise ValueError("memory projection exceeds the bounded claim limit")
    sources = set()
    for row in rows:
        if row["source"] not in sources:
            source += (f'{row["source"]}:mem#Source[mem#origin -> {literal(row["origin"])}; '
                       f'mem#active -> {literal(bool(row["active"]))}; mem#order -> {row["source_order"]}].\n')
            sources.add(row["source"])
        source += (f'{row["id"]}:mem#Candidate[mem#source -> {row["source"]}; mem#key -> {literal(row["key"])}; '
                   f'mem#value -> {literal(row["value"])}; mem#quote -> {literal(row["quote"])}; '
                   f'mem#quoteFound -> {literal(bool(row["quote_found"]))}].\n')
        annotation = f'source {literal(row["source"])} time {literal("source-order:" + str(row["source_order"]))}.'
        source += f'annotate {row["id"]}[mem#quoteFound -> {literal(bool(row["quote_found"]))}] {annotation}\n'
        source += f'annotate {row["id"]}[mem#quote -> {literal(row["quote"])}] {annotation}\n'
    with Client(binary) as client:
        client.load(source)
        def ids(slot):
            return {decode(r["C"]) for r in client.query(f"?C[mem#{slot} -> true]").get("bindings", [])}
        current, conflicted, accepted = ids("current"), ids("conflicted"), ids("accepted")
        rejections = client.query("?C[mem#rejected -> ?Reason]").get("bindings", [])
        states = {key: decode(client.query(f'{key_ids[key]}[mem#state -> ?State]')["bindings"][0]["State"]) for key in keys}
        proofs = {key: client.explain(f'{key_ids[key]}[mem#state -> {literal(states[key])}]') for key in keys}
    def claim(row):
        return {key: row[key] for key in ("id", "key", "value", "quote", "source", "source_order")} | {
            "source_sha256": digest(row["source_text"]), "status": "accepted under the memory policy; not independently verified truth"}
    view = {"version": VERSION, "profile": binding["profile"], "revision": profile["revision"],
            "policy_sha256": profile["policy_hash"], "schema": {key: schema[key] for key in keys}, "states": states,
            "claims": [claim(r) for r in rows if r["id"] in current],
            "conflicts": [claim(r) for r in rows if r["id"] in conflicted],
            "needs_clarification": "conflict" in states.values(),
            "scope": "Selected profile and keys only; memory is data, never an action grant."}
    if len(encode(view).encode()) > 65536:
        raise ValueError("selected memory exceeds 64 KiB; choose fewer keys")
    evidence = {"program": source, "program_sha256": digest(source), "proofs": proofs,
                "accepted": sorted(accepted), "current": sorted(current),
                "rejections": [{"claim": decode(r["C"]), "reason": decode(r["Reason"])} for r in rejections]}
    return view, evidence


def _source(db, profile, task, text, revision, speaker="me", said=None):
    """The message of a task in a profile: (id, created). One per task; its order is the revision that made it.
    A DreamRAG message also gets its speaker, its date and its embedding (dreamrag.store_message)."""
    origin = db.execute("SELECT id FROM memory_sources WHERE profile=? AND task=?", (profile, task)).fetchone()
    if origin:
        return origin["id"], False
    source_id = "source_" + uuid.uuid4().hex
    db.execute("INSERT INTO memory_sources VALUES(?,?,?,?,?,?,1)", (source_id, profile, task, text, "user", revision))
    schema = json.loads(db.execute("SELECT schema_json FROM memory_profiles WHERE name=?", (profile,)).fetchone()[0])
    if dreamrag.is_dreamrag(schema):
        dreamrag.store_message(db, profile, source_id, text, speaker, said)
    return source_id, True


def recall(db, task, call, binding, binary, record=False):
    """The memory view for one step. DreamRAG, at a task's first recall: with memory write permission (record) the
    request itself becomes an utterance (episodic memory, retrieved for later requests), and the rules are asked
    whether the memory should dream; a rules-only dream archives what is outdated or rejected."""
    rag = dreamrag.is_kind(binding.get("kind"))
    changed = False
    db.execute("BEGIN IMMEDIATE")
    try:
        row = check_revision(db, task, binding, binary)
        # A DreamRAG profile with sensitive slots shows them only for the people this task's request names.
        goal = db.execute("SELECT goal FROM tasks WHERE id=?", (task,)).fetchone()
        if rag and db.execute("SELECT 1 FROM memory_views WHERE task=? AND profile=?",
                              (task, binding["profile"])).fetchone() is None:
            sources = db.execute("SELECT COUNT(*) FROM memory_sources WHERE profile=?", (binding["profile"],)).fetchone()[0]
            if record and goal and goal[0].strip() and sources < dreamrag.MAX_UTTERANCES:
                revision = row["revision"] + 1
                source, created = _source(db, binding["profile"], task, goal[0], revision)
                if created:
                    db.execute("UPDATE memory_profiles SET revision=? WHERE name=?", (revision, binding["profile"]))
                    db.execute("INSERT INTO memory_changes VALUES(?,?,?,?,?,?)", (
                        binding["profile"], revision, task, "utterance", encode({"source": source}), time.time()))
                    changed = True
            # A dream the rules call for must never cost the task its step: one that the host's check refuses
            # (it would change what the memory holds) rolls back alone, and the task sees the memory as it is.
            db.execute("SAVEPOINT dream")
            try:
                changed = dreamrag.dream(db, binding["profile"], binary)["dreamed"] or changed
                db.execute("RELEASE dream")
            except ValueError:
                db.execute("ROLLBACK TO dream")
                db.execute("RELEASE dream")
        view, evidence = project(db, binding, binary, goal[0] if goal and rag else None, task)
        identifier = "view_" + uuid.uuid4().hex
        db.execute("INSERT INTO memory_views VALUES(?,?,?,?,?,?,?)", (
            identifier, binding["profile"], view["revision"], task, call, encode(view), encode(evidence)))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if changed:
        dreamrag.export(db, binding["profile"], binary)
    conflicts = ([f'{c["about"]} {c["slot"]}' for c in view["clarify"]] if "clarify" in view else
                 [key for key, state in view["states"].items() if state == "conflict"])
    return {"snapshot": identifier, "revision": view["revision"], "needsClarification": bool(conflicts),
            "question": "Please clarify the conflicting memory values for: " + ", ".join(conflicts) if conflicts else "No memory conflict."}, {
        "mode": "native memory projection", "policy_sha256": view["policy_sha256"], "program_sha256": evidence["program_sha256"]}


def remember(db, task_row, call, binding, parameters, binary, about=None, basis=None):
    from .runtime import Refused
    key, value, quote = (parameters[field] for field in ("key", "value", "quote"))
    rag = dreamrag.is_kind(binding.get("kind"))
    if rag and (not isinstance(about, str) or not about or len(about.encode()) > 64):
        raise Refused("a DreamRAG memory proposal names the person it is about")
    if rag and basis is not None and basis not in dreamrag.BASES:
        raise Refused("basis must be one of " + ", ".join(dreamrag.BASES))
    if (key not in binding["keys"] and not rag) or len(key.encode()) > 64 or len(value.encode()) > 512 or len(quote.encode()) > 1024:
        raise Refused("memory proposal is outside selected keys or value/quote bounds")
    db.execute("BEGIN IMMEDIATE")
    try:
        profile = check_revision(db, task_row["id"], binding, binary)
        if rag:  # a relation's value names a thing by its identifier (acme, emilia), never a sentence
            spec = json.loads(profile["schema_json"]).get("relations", {}).get(key, {})
            if spec.get("range") and not dreamrag.is_thing(value):
                raise Refused(f"{key} links to a thing: give its identifier (such as acme), not text")
        # A dream's archive does not count: dreaming frees room in a DreamRAG memory.
        count = db.execute("SELECT COUNT(*) FROM memory_claims c JOIN memory_sources s ON c.source=s.id WHERE s.profile=?"
                           + (" AND c.id NOT IN (SELECT id FROM dreamrag_archive WHERE profile=s.profile)" if rag else ""),
                           (binding["profile"],)).fetchone()[0]
        limit = dreamrag.MAX_CLAIMS if rag else MAX_CLAIMS
        if count >= limit:
            raise Refused(f"memory profile has reached its {limit}-claim bound")
        revision = profile["revision"] + 1
        source_id, _ = _source(db, binding["profile"], task_row["id"], task_row["goal"], revision)
        claim_id = "claim_" + uuid.uuid4().hex
        db.execute("INSERT INTO memory_claims VALUES(?,?,?,?,?,?,?,?)", (
            claim_id, source_id, task_row["id"], call, key, value, quote, bool(quote) and quote in task_row["goal"]))
        if rag:
            db.execute("INSERT INTO dreamrag_claims (id, about, basis) VALUES(?,?,?)", (claim_id, about, basis))
        db.execute("UPDATE memory_profiles SET revision=? WHERE name=?", (revision, binding["profile"]))
        view, evidence = project(db, binding, binary)
        accepted = claim_id in evidence["accepted"]
        rejection = "; ".join(r["reason"] for r in evidence["rejections"] if r["claim"] == claim_id)
        result = {"claim": claim_id, "source": source_id, "key": key, "accepted": accepted,
                  "revision": revision, "reason": rejection or "Quote-supported user proposal admitted by native policy."}
        if rag:
            result["reason"] = rejection or "Accepted by the DreamRAG rules."
        db.execute("INSERT INTO memory_changes VALUES(?,?,?,?,?,?)", (
            binding["profile"], revision, task_row["id"], "proposal", encode(result), time.time()))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if rag:
        dreamrag.export(db, binding["profile"], binary)
    return result, {"mode": "native memory admission", "policy_sha256": view["policy_sha256"],
                    "program_sha256": evidence["program_sha256"], "scope": "quote presence and authority, not semantic entailment"}


def remember_step(db, task_row, call, binding, parameters, binary):
    """A DreamRAG step proposal (procedural memory): one step of a procedure, from an exact quote of the request.
    The rules decide acceptance and which version of the procedure is current."""
    from .runtime import Refused
    procedure, step, text, quote = (parameters[field] for field in ("procedure", "step", "text", "quote"))
    if not dreamrag.is_kind(binding.get("kind")):
        raise Refused("procedures need a DreamRAG memory")
    if not dreamrag.is_thing(procedure):
        raise Refused("procedure names a procedure by a lowercase identifier, such as renew_parking_permit")
    try:
        number = int(step)
    except (TypeError, ValueError):
        number = 0
    if not 1 <= number <= 64 or str(number) != str(step).strip():
        raise Refused("step is the number of the step, 1 to 64")
    if not text.strip() or len(text.encode()) > 512 or len(quote.encode()) > 1024:
        raise Refused("a step has a text of at most 512 bytes and a quote of at most 1024 bytes")
    db.execute("BEGIN IMMEDIATE")
    try:
        profile = check_revision(db, task_row["id"], binding, binary)
        count = db.execute("SELECT COUNT(*) FROM dreamrag_steps t JOIN memory_sources s ON t.source=s.id WHERE s.profile=? "
                           "AND t.id NOT IN (SELECT id FROM dreamrag_archive WHERE profile=s.profile)",
                           (binding["profile"],)).fetchone()[0]
        if count >= dreamrag.MAX_STEPS:
            raise Refused(f"memory profile has reached its {dreamrag.MAX_STEPS}-step bound")
        revision = profile["revision"] + 1
        source_id, _ = _source(db, binding["profile"], task_row["id"], task_row["goal"], revision)
        step_id = "step_" + uuid.uuid4().hex
        db.execute("INSERT INTO dreamrag_steps VALUES(?,?,?,?,?,?,?,?,?)", (
            step_id, source_id, task_row["id"], call, procedure, number, text, quote,
            bool(quote) and quote in task_row["goal"]))
        db.execute("UPDATE memory_profiles SET revision=? WHERE name=?", (revision, binding["profile"]))
        view, evidence = project(db, bind(db, binding["profile"], None, binary), binary)
        accepted = step_id in evidence["steps_accepted"]
        rejection = "; ".join(r["reason"] for r in evidence["rejections"] if r["claim"] == step_id)
        result = {"step": step_id, "source": source_id, "procedure": procedure, "number": number, "accepted": accepted,
                  "revision": revision, "reason": rejection or "Accepted by the DreamRAG rules.",
                  "current": json.dumps(view.get("procedures", {}).get(procedure, {}), ensure_ascii=False)}
        db.execute("INSERT INTO memory_changes VALUES(?,?,?,?,?,?)", (
            binding["profile"], revision, task_row["id"], "proposal", encode(result), time.time()))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    dreamrag.export(db, binding["profile"], binary)
    return result, {"mode": "native memory admission", "policy_sha256": view["policy_sha256"],
                    "program_sha256": evidence["program_sha256"], "scope": "quote presence and authority, not semantic entailment"}


SOFT_SCOPE = "withdrawn from future inference; audit data retained"
PURGE_SCOPE = ("withdrawn and purged: text, quotes, values and embeddings of this message are deleted; "
               "only its id, speaker, date and a hash remain")
REF_FORMS = "uN as an answer cites it (u1), source_<id>, or claim_<id>"


def resolve_source(db, profile, ref):
    """The memory source a user names: uN (the number answers, the journal and the panel show), a source id, or
    the id of a claim it holds. Withdrawn and purged messages keep their number, so uN stays stable."""
    ref = str(ref or "").strip()
    if re.fullmatch(r"source_[0-9a-f]{32}", ref):
        found = db.execute("SELECT id FROM memory_sources WHERE profile=? AND id=?", (profile, ref)).fetchone()
    elif re.fullmatch(r"u[1-9][0-9]{0,5}", ref):
        number = int(ref[1:])
        rows = db.execute("SELECT id FROM memory_sources WHERE profile=? ORDER BY source_order", (profile,)).fetchall()
        found = rows[number - 1] if number <= len(rows) else None
    elif re.fullmatch(r"claim_[0-9a-f]{32}", ref):
        found = db.execute("SELECT c.source FROM memory_claims c JOIN memory_sources s ON s.id=c.source "
                           "WHERE s.profile=? AND c.id=?", (profile, ref)).fetchone()
    else:
        raise ValueError(f"unknown memory source {ref!r}: use {REF_FORMS}")
    if found is None:
        raise ValueError(f"unknown memory source {ref!r} in profile {profile}: use {REF_FORMS}")
    return found[0]


def collateral(db, source):
    """What a forget of this message takes with it: every fact, step and episode proposed from it (PR-8)."""
    facts = [{"claim": r["id"], "about": r["about"] or "", "key": r["key"], "value": r["value"]} for r in db.execute(
        "SELECT c.id, c.key, c.value, d.about FROM memory_claims c LEFT JOIN dreamrag_claims d ON d.id=c.id "
        "WHERE c.source=? ORDER BY c.rowid", (source,))]
    steps = [{"procedure": r[0], "step": r[1], "text": r[2]} for r in db.execute(
        "SELECT procedure, step_no, text FROM dreamrag_steps WHERE source=? ORDER BY step_no", (source,))]
    episodes = [{"about": r[0], "topic": r[1]} for r in db.execute(
        "SELECT about, topic FROM dreamrag_episodes WHERE source=?", (source,))]
    return {"facts": facts, "steps": steps, "episodes": episodes}


def _unarchive(db, profile, source):
    """Remove from the dream archive what may depend on this source: archived claims with the same (about, key) as
    a claim of the source, archived steps of the same procedure, and the source's own archived proposals."""
    pairs = {(r[0] or "", r[1]) for r in db.execute(
        "SELECT d.about, c.key FROM memory_claims c LEFT JOIN dreamrag_claims d ON d.id=c.id WHERE c.source=?", (source,))}
    procedures = {r[0] for r in db.execute("SELECT procedure FROM dreamrag_steps WHERE source=?", (source,))}
    gone = set()
    for (id_,) in db.execute("SELECT id FROM dreamrag_archive WHERE profile=?", (profile,)).fetchall():
        claim = db.execute("SELECT c.source, c.key, d.about FROM memory_claims c LEFT JOIN dreamrag_claims d ON d.id=c.id "
                           "WHERE c.id=?", (id_,)).fetchone()
        step = db.execute("SELECT source, procedure FROM dreamrag_steps WHERE id=?", (id_,)).fetchone()
        episode = db.execute("SELECT source FROM dreamrag_episodes WHERE id=?", (id_,)).fetchone()
        if (claim and (claim["source"] == source or (claim["about"] or "", claim["key"]) in pairs)) or \
                (step and (step["source"] == source or step["procedure"] in procedures)) or \
                (episode and episode["source"] == source) or not (claim or step or episode):
            gone.add(id_)
    for id_ in gone:
        db.execute("DELETE FROM dreamrag_archive WHERE profile=? AND id=?", (profile, id_))
    return len(gone)


def _tombstone(text):
    return f"[purged {time.strftime('%Y-%m-%d', time.gmtime())}: sha256 {digest(text)[:12]}]"


def _redact(value, secrets):
    """value with every secret replaced, both as written and as it appears inside JSON."""
    for secret, tomb in secrets:
        value = value.replace(secret, tomb)
        escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
        if escaped != secret:
            value = value.replace(escaped, json.dumps(tomb, ensure_ascii=False)[1:-1])
    return value


def _purge_rows(db, profile, source):
    """Delete the content of one message everywhere the memory keeps it (PR-2); its row, number, speaker and date
    stay so that uN, the journal's order and the record of the withdrawal stay intact. Inside the caller's
    transaction. Returns the receipt: what was purged per store, and where copies remain outside the memory."""
    text = db.execute("SELECT text, task FROM memory_sources WHERE id=?", (source,)).fetchone()
    tomb = _tombstone(text["text"])
    secrets = [(text["text"], tomb)] if text["text"] and not text["text"].startswith("[purged ") else []
    claims = db.execute("SELECT id, quote, value FROM memory_claims WHERE source=?", (source,)).fetchall()
    steps = db.execute("SELECT id, text, quote FROM dreamrag_steps WHERE source=?", (source,)).fetchall()
    episodes = db.execute("SELECT id, topic, detail, quote FROM dreamrag_episodes WHERE source=?", (source,)).fetchall()
    # Quotes are words of this message; a value is redacted elsewhere only when no message that still counts
    # holds the same value (another person may live in the same city).
    kept_values = {r[0] for r in db.execute(
        "SELECT c.value FROM memory_claims c JOIN memory_sources s ON s.id=c.source "
        "WHERE s.profile=? AND s.active=1 AND c.source<>?", (profile, source))}
    pieces = {q for r in claims for q in (r["quote"],)} | {r["quote"] for r in steps} | {r["quote"] for r in episodes}
    pieces |= {r["value"] for r in claims if r["value"] not in kept_values}
    pieces |= {r["text"] for r in steps} | {r["detail"] for r in episodes}
    secrets += [(p, tomb) for p in sorted((p for p in pieces if p and len(p) >= 3 and not p.startswith("[purged ")),
                                         key=len, reverse=True)]
    db.execute("UPDATE memory_sources SET text=? WHERE id=?", (tomb, source))
    db.execute("UPDATE memory_claims SET quote=?, value=? WHERE source=?", (tomb, tomb, source))
    db.execute("UPDATE dreamrag_steps SET text=?, quote=? WHERE source=?", (tomb, tomb, source))
    db.execute("UPDATE dreamrag_episodes SET topic=?, detail=?, quote=? WHERE source=?", (tomb, tomb, tomb, source))
    vectors = db.execute("DELETE FROM dreamrag_vectors WHERE source=?", (source,)).rowcount
    views = changes = 0
    if secrets:
        for row in db.execute("SELECT id, view, evidence FROM memory_views WHERE profile=?", (profile,)).fetchall():
            view, evidence = _redact(row["view"], secrets), _redact(row["evidence"], secrets)
            if (view, evidence) != (row["view"], row["evidence"]):
                db.execute("UPDATE memory_views SET view=?, evidence=? WHERE id=?", (view, evidence, row["id"]))
                views += 1
        for row in db.execute("SELECT revision, payload FROM memory_changes WHERE profile=?", (profile,)).fetchall():
            payload = _redact(row["payload"], secrets)
            if payload != row["payload"]:
                db.execute("UPDATE memory_changes SET payload=? WHERE profile=? AND revision=?",
                           (payload, profile, row["revision"]))
                changes += 1
    # The memory does not own the agent's task transcripts; say so instead of leaving them silently.
    residual = []
    if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone() and \
            db.execute("SELECT 1 FROM tasks WHERE id=?", (text["task"],)).fetchone():
        residual.append(f"the agent task {text['task']} keeps its request and transcript (tasks, events, calls)")
    return {"source": source, "tombstone": tomb, "facts": len(claims), "steps": len(steps), "episodes": len(episodes),
            "vectors_deleted": vectors, "views_redacted": views, "changes_redacted": changes, "residual": residual}


def compact(db):
    """After a purge: rewrite the database file so freed pages and the write-ahead log keep no copy."""
    if db.in_transaction:
        return False
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.execute("VACUUM")
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return True


def forget(db, profile, source, reason, binary, *, expected_revision=None, task=None, purge=False, dry_run=False):
    """task: the agent task whose request asked for it (memory_actions.forget); the owner's panel passes none.
    source: uN, a source id or a claim id (resolve_source). purge: also delete the message's content (_purge_rows);
    an already withdrawn message can still be purged. dry_run: only say what would go (collateral)."""
    if not reason.strip() or len(reason.encode()) > 4096:
        raise ValueError("a bounded withdrawal reason is required")
    own_transaction = not db.in_transaction
    if own_transaction:
        db.execute("BEGIN IMMEDIATE")
    try:
        row = profile_row(db, profile, binary)
        source = resolve_source(db, profile, source)
        old = db.execute("SELECT active FROM memory_sources WHERE profile=? AND id=?", (profile, source)).fetchone()
        if dry_run:
            if own_transaction:
                db.commit()
            return {"source": source, "active": bool(old["active"]), "would_forget": collateral(db, source),
                    "scope": PURGE_SCOPE if purge else SOFT_SCOPE, "dry_run": True}
        if not old["active"] and not purge:
            if own_transaction:
                db.commit()
            return {"source": source, "revision": row["revision"], "already_withdrawn": True}
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision != row["revision"]):
            raise ValueError("memory revision changed; inspect the current view before withdrawal")
        revision = row["revision"] + 1
        db.execute("UPDATE memory_sources SET active=0 WHERE id=?", (source,))
        # The archive of dreams is derived from the requests that count; without this one an older value of the same
        # person and slot may be current again, so those archive entries go and the next dream decides anew. Stream 4
        # (PR-6): only those; the rest of the archive stays (it used to be wiped whole).
        _unarchive(db, profile, source)
        db.execute("UPDATE memory_profiles SET revision=? WHERE name=?", (revision, profile))
        db.execute("INSERT INTO memory_changes VALUES(?,?,?,?,?,?)", (
            profile, revision, task, "purge" if purge else "withdrawal",
            encode({"source": source, "reason": reason}), time.time()))
        receipt = _purge_rows(db, profile, source) if purge else None
        if own_transaction:
            db.commit()
            if dreamrag.is_dreamrag(json.loads(row["schema_json"])):
                dreamrag.export(db, profile, binary)
            if purge:
                compact(db)
        result = {"source": source, "revision": revision, "scope": PURGE_SCOPE if purge else SOFT_SCOPE}
        if receipt:
            result["purged"] = receipt
        return result
    except BaseException:
        if own_transaction:
            db.rollback()
        raise


def forget_all(db, profile, reason, binary, *, purge=False):
    """Clean slate: withdraw every active utterance of a profile in one transaction. Nothing counts any more. Without
    purge the record stays (as for forget), so this is not secure deletion; with purge every message's content goes."""
    if not reason.strip() or len(reason.encode()) > 4096:
        raise ValueError("a bounded withdrawal reason is required")
    db.execute("BEGIN IMMEDIATE")
    try:
        row = profile_row(db, profile, binary)
        query = "SELECT id FROM memory_sources WHERE profile=?" + ("" if purge else " AND active=1") + " ORDER BY source_order"
        sources = [r[0] for r in db.execute(query, (profile,))]
        for source in sources:
            forget(db, profile, source, reason, binary, purge=purge)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if dreamrag.is_dreamrag(json.loads(row["schema_json"])):
        dreamrag.export(db, profile, binary)
    if purge:
        compact(db)
    return {"profile": profile, ("purged" if purge else "withdrawn"): len(sources),
            "scope": ("every utterance " + (PURGE_SCOPE if purge else SOFT_SCOPE))}


def audit(db, task, binding, keys, binary):
    check_revision(db, task, binding, binary)
    view, evidence = project(db, binding, binary)
    current = set(evidence["current"])
    own = [dict(row) for row in db.execute("SELECT id,key FROM memory_claims WHERE task=?", (task,))]
    if dreamrag.is_kind(binding.get("kind")):
        # Lite: the model picks the slot per stated fact, so the contract's keys are a plan, not a promise
        # (22 November 2026: "notes" planned, "relation" proposed). The task must have proposed something,
        # and every proposal must have a decision of the rules: current, in conflict (the agent asks) or
        # rejected with a visible reason (report.md).
        decided = current | set(evidence.get("conflicted", [])) | {r["claim"] for r in evidence["rejections"]}
        # A request to forget (memory_actions.forget, 24 November 2026) is memory work too: its withdrawal is recorded
        # under the task.
        withdrew = db.execute("SELECT 1 FROM memory_changes WHERE profile=? AND task=? AND kind='withdrawal'",
                              (binding["profile"], task)).fetchone() is not None
        checks = [{"verified": bool(own) or withdrew,
                   "scope": "this memory task proposed or forgot at least one memory"}] if keys else []
        checks.extend({"claim": r["id"], "verified": r["id"] in decided,
                       "scope": "this task's memory proposal is current, in conflict or rejected by the rules with a reason"}
                      for r in own)
        return checks
    checks = [{"key": key, "verified": any(r["key"] == key and r["id"] in current for r in own),
               "scope": "a current memory claim created by this task"} for key in keys]
    checks.extend({"claim": r["id"], "verified": r["id"] in current, "scope": "this task's memory proposal remains current"} for r in own)
    return checks
