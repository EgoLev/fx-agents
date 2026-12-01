"""DreamRAG memory profiles: people, slots, procedures, episodes, dates of utterances and visible reasons.
The rules in policies/dreamrag.fx decide; this module writes the facts, asks FrameX
and mirrors everything as readable files, so anyone can rerun the same program with the framex binary.

A DreamRAG profile is an ordinary memory profile (memory.py) whose schema names its kind, its people, its
slots and its procedures. It holds four kinds of memory, as the DreamRAG concept does:
  semantic    facts about people and things (remember), with supersession and conflicts
  procedural  the steps of a procedure (remember_step), with versions and gaps
  episodic    the user's requests themselves (utterances), retrieved by similarity for each request
              (dreamrag_retrieval) and shown with the rules' verdict on every one
  episodes    events a model proposes when the memory dreams; the rules accept or reject them
Dreaming (dream) archives what the rules mark outdated or rejected, so it leaves the active memory
without changing what the memory holds now. Forgetting resets the archive: it is derived.

SQLite stays the transactional store; the folder memory/<profile>/ next to the state database holds
the exact program FrameX ran (policy.fx, profile.fx, journal.fx, archive.fx), forgotten.txt, view.json
and README.txt.

Profiles of the former kind dreamrag-lite are migrated when first read (migrate): the kind, the
namespace of their own rules (lite# became dr#) and the policy, which the journal does not depend on.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
import uuid

from framex import Client
from framex.tools import decode, literal

KIND = "dreamrag"
LEGACY_KIND = "dreamrag-lite"  # profiles and recorded tasks from before the upgrade of 1 December 2026
POLICY = Path(__file__).parent / "policies/dreamrag.fx"
MAX_PEOPLE = 16
MAX_SLOTS = 32
TYPE = r"[A-Z][A-Za-z0-9]{0,31}"  # an entity type such as Person or Organization
MAX_CLAIMS = 256  # proposals per DreamRAG profile, forgotten ones included
OPEN = "open"  # people: any person a proposal names (a lowercase identifier) instead of a fixed list
SLOT = r"[a-z][a-z0-9_]{0,47}"
# A thing is named by its own identifier in F-Logic (zurich, me, lina), so a
# name that is a FrameX keyword, a truth value or one of the memory's generated ids cannot be a thing.
RESERVED = {"not", "and", "or", "true", "false", "world", "open", "closed", "class", "slot", "expect", "import",
            "module", "prefix", "declare", "external", "annotate", "in", "using", "with", "extends", "unknown"}
GENERATED = re.compile(r"(claim|source|task|ingest|view|step|episode|dream)_")
MAX_STEPS = 128  # step proposals per profile
MAX_EPISODES = 128  # episode proposals per profile
MAX_UTTERANCES = 512  # requests a task's recall records as utterances; beyond it only remembering adds one


def is_thing(name):
    """A name a thing can carry: a lowercase identifier that is neither reserved nor generated."""
    return isinstance(name, str) and bool(re.fullmatch(SLOT, name)) and name not in RESERVED \
        and not GENERATED.match(name)


# ---- Stream 3 input gate: facts Python states next to quoteFound; the accept rule decides ----
# Hedges, negations and hearsay: a sentence with one of these cues does not state the fact. One list, here.
HEDGE_CUES = ("might", "maybe", "perhaps", "one day", "don't", "do not", "can't stand", "cannot stand",
              "never", "no longer", "heard")
_CUES = re.compile(r"\b(" + "|".join(re.escape(c) for c in HEDGE_CUES) + r")\b")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")


def fold(text):
    """Case- and accent-folded text with plain apostrophes, for comparing a value with its quote."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(text)).replace("’", "'").replace("‘", "'")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


def value_in_quote(value, quote):
    """Does the quote contain the value? Case- and accent-folded; an ISO date matches its spoken form
    ("2026-08-06" or "08-06" in "birthday is on 6 August", or "6.8.", "08-06"). A note in parentheses is not
    part of the value ("braucht Therapie (laut Ärztin)" is checked as "braucht Therapie")."""
    v, q = re.sub(r"\s*\([^)]*\)", "", fold(value)).strip(), fold(quote)
    if not v or not q:
        return False
    if v in q:
        return True
    date = re.fullmatch(r"(?:\d{4}-)?(\d{2})-(\d{2})", v)
    if date and 1 <= int(date[1]) <= 12:
        d, m, month = int(date[2]), int(date[1]), _MONTHS[int(date[1]) - 1]
        forms = (rf"\b0?{d}\.?(st|nd|rd|th)?( of)? {month}\b", rf"\b{month} 0?{d}(st|nd|rd|th)?\b",
                 rf"\b0?{d}\.0?{m}\.", rf"\b0?{d}/0?{m}\b", rf"\b{date[1]}-{date[2]}\b")
        return any(re.search(f, q) for f in forms)
    return False


def hedged_or_negated(quote, text=""):
    """A hedge or negation cue in the sentence of the message that holds the quote (a quote can cut the
    hedge off: "live in Zug" from "Maybe one day I'll live in Zug.")."""
    q, t = fold(quote), fold(text)
    at = t.find(q) if q else -1
    if at >= 0:
        start = max(t.rfind(".", 0, at), t.rfind("!", 0, at), t.rfind("?", 0, at)) + 1
        ends = [e for e in (t.find(".", at + len(q)), t.find("!", at + len(q)), t.find("?", at + len(q))) if e >= 0]
        q = t[start:min(ends) if ends else len(t)]
    return bool(_CUES.search(q))


NOTE ="accepted under the DreamRAG rules; not independently verified truth"
# The basis of a proposal: what kind of statement it is.
BASES = {"stated": "a fact the user states", "observation": "what the user or others observed",
         "assessment": "a professional's judgement (name who in the value)", "assumption": "a guess or suspicion"}


_ANSWER_WITHOUT_MEMORY = ('assistant[memoryContract -> false] <- ?P[tool#name -> "_praxis_plan"; result("contractMode") -> ?Mode] '
                          'AND (?Mode = "answer" OR ?Mode = "files").')
_ANSWER_WITH_MEMORY = ('// DreamRAG with memory write permission (dreamrag.incidental_gate, user decision of 22 November\n'
                       '// 2026): remember actions are allowed beside an answer or files contract.\n'
                       'assistant[memoryContract -> true] <- ?P[tool#name -> "_praxis_plan"; result("contractMode") -> ?Mode] '
                       'AND (?Mode = "answer" OR ?Mode = "files").')


def incidental_gate(policy):
    """The assistant policy of a DreamRAG task with write permission: every contract mode admits remember actions.
    Every other task keeps the policy byte-identical."""
    if policy.count(_ANSWER_WITHOUT_MEMORY) != 1:
        raise ValueError("assistant policy changed; the DreamRAG gate needs review")
    return policy.replace(_ANSWER_WITHOUT_MEMORY, _ANSWER_WITH_MEMORY)


def tables(db):
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "memory_lite_claims" in names and "dreamrag_claims" not in names:
        db.execute("ALTER TABLE memory_lite_claims RENAME TO dreamrag_claims")  # a database from before the upgrade
    db.execute("CREATE TABLE IF NOT EXISTS dreamrag_claims (id TEXT PRIMARY KEY, about TEXT NOT NULL)")
    if "basis" not in [row[1] for row in db.execute("PRAGMA table_info(dreamrag_claims)")]:
        db.execute("ALTER TABLE dreamrag_claims ADD COLUMN basis TEXT")  # NULL in older rows: stated
    db.executescript("""
      CREATE TABLE IF NOT EXISTS dreamrag_steps (
        id TEXT PRIMARY KEY, source TEXT NOT NULL, task TEXT NOT NULL, call TEXT NOT NULL, procedure TEXT NOT NULL,
        step_no INTEGER NOT NULL, text TEXT NOT NULL, quote TEXT NOT NULL, quote_found INTEGER NOT NULL,
        UNIQUE(task, call));
      CREATE TABLE IF NOT EXISTS dreamrag_episodes (
        id TEXT PRIMARY KEY, profile TEXT NOT NULL, source TEXT NOT NULL, dream INTEGER NOT NULL, about TEXT NOT NULL,
        topic TEXT NOT NULL, detail TEXT NOT NULL, quote TEXT NOT NULL, quote_found INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS dreamrag_messages (
        source TEXT PRIMARY KEY, speaker TEXT NOT NULL, said TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS dreamrag_vectors (
        source TEXT PRIMARY KEY, embedder TEXT NOT NULL, vector TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS dreamrag_archive (
        id TEXT NOT NULL, profile TEXT NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL, dream INTEGER NOT NULL,
        PRIMARY KEY(profile, id));
    """)


def is_kind(kind):
    return kind in (KIND, LEGACY_KIND)


def is_dreamrag(schema):
    return isinstance(schema, dict) and is_kind(schema.get("kind"))


def migrate(stored):
    """A stored schema of the former kind dreamrag-lite as a DreamRAG schema: the kind, and lite# became dr# in
    the profile's own rules. Anything else stays; procedures are open when a profile names none."""
    text = json.dumps(stored | {"kind": KIND}, ensure_ascii=False)
    return json.loads(text.replace("lite#", "dr#"))


def today():
    """Today's date (UTC) as journal.fx states it; tests replace this function."""
    return datetime.now(timezone.utc).date().isoformat()


def schema(people, keys, extension="", derived=None, descriptions=None, sensitive=None, relations=None, procedures=None,
           fallback=None, embedder=None, forgetting_days=None):
    """The stored schema of a DreamRAG profile; raises ValueError for anything outside the bounds."""
    if people == OPEN:
        pass
    elif not isinstance(people, list) or not 1 <= len(people) <= MAX_PEOPLE or len(set(people)) != len(people):
        raise ValueError(f"name 1..{MAX_PEOPLE} distinct people")
    for person in [] if people == OPEN else people:
        if not is_thing(person):
            raise ValueError("people must be lowercase identifiers such as me or alice, not a FrameX keyword")
    if not isinstance(keys, dict) or not 1 <= len(keys) <= MAX_SLOTS:
        raise ValueError(f"define 1..{MAX_SLOTS} memory slots")
    for key, cardinality in keys.items():
        if not isinstance(key, str) or not re.fullmatch(SLOT, key):
            raise ValueError("slots must be lowercase identifiers with underscores, such as lives_in")
        if cardinality not in {"single", "many"}:
            raise ValueError("memory cardinality must be single or many")
    if not isinstance(extension, str) or len(extension.encode()) > 16384:
        raise ValueError("the rule extension is limited to 16 KiB")
    stored = {"kind": KIND, "people": people, "keys": keys, "extension": extension}
    # Optional (22 November 2026): slots the extension rules derive, shown in the view, and a short
    # description per slot for the model. Absent in older profiles, whose schema stays as it was.
    if derived:
        if not isinstance(derived, dict) or len(derived) > 16 or set(derived) & set(keys) or not all(
                isinstance(k, str) and re.fullmatch(SLOT, k) for k in derived):
            raise ValueError("up to sixteen derived slots, lowercase identifiers distinct from the stored slots")
        stored["derived"] = derived
    if descriptions:
        if not isinstance(descriptions, dict) or not set(descriptions) <= set(keys) | set(derived or {}):
            raise ValueError("describe only declared or derived slots")
        stored["descriptions"] = descriptions
    # Relations (22 November 2026): a slot with a range links two things (its value names a thing, not text);
    # a domain types the subject. The rules derive the types (domain and range, as in RDFS).
    if relations:
        if not isinstance(relations, dict) or not set(relations) <= set(keys):
            raise ValueError("relations must be declared slots")
        for slot, spec in relations.items():
            if not isinstance(spec, dict) or not set(spec) <= {"domain", "range"} or not spec or not all(
                    isinstance(t, str) and re.fullmatch(TYPE, t) for t in spec.values()):
                raise ValueError("a relation has a domain and/or range, each a type such as Person")
        stored["relations"] = relations
    # Sensitive slots (22 November 2026): the model sees them only for people the request names.
    if sensitive:
        if not isinstance(sensitive, list) or not set(sensitive) <= set(keys) or len(set(sensitive)) != len(sensitive):
            raise ValueError("sensitive slots must be distinct stored slots")
        stored["sensitive"] = sensitive
    # Procedures (1 December 2026): the procedures the memory may hold steps of, as lowercase identifiers
    # (renew_parking_permit), or "open" for any a proposal names. Absent: open.
    if procedures is not None and procedures != OPEN:
        if not isinstance(procedures, list) or len(procedures) > MAX_SLOTS or len(set(procedures)) != len(procedures) \
                or not all(is_thing(p) for p in procedures):
            raise ValueError(f"procedures are \"open\" or up to {MAX_SLOTS} distinct lowercase identifiers")
        stored["procedures"] = procedures
    # How the memory answers (System overview, part 2): strict leaves an unknown exact answer unknown, contextual
    # lets search try; the embedder of every message (hash, or a provider's embedding model); an optional
    # forgetting curve with a strength in days. Absent: strict, hash, no forgetting.
    if fallback is not None:
        if fallback not in ("strict", "contextual"):
            raise ValueError("fallback is strict or contextual")
        stored["fallback"] = fallback
    if embedder is not None:
        if not isinstance(embedder, str) or not re.fullmatch(r"hash|[A-Za-z0-9._/:-]{1,128}", embedder):
            raise ValueError("embedder is hash or the name of an embedding model")
        stored["embedder"] = embedder
    if forgetting_days is not None:
        if type(forgetting_days) is not int or not 1 <= forgetting_days <= 3650:
            raise ValueError("forgetting_days is a whole number of days, 1 to 3650")
        stored["forgetting_days"] = forgetting_days
    for text in [*(derived or {}).values(), *(descriptions or {}).values()]:
        if not isinstance(text, str) or len(text) > 300:
            raise ValueError("slot descriptions are text of at most 300 characters")
    return stored


def profile_source(stored):
    """profile.fx: the people, the slots, one view rule per slot and the profile's own extension rules."""
    lines = [f"// Memory profile of kind {KIND}: people, slots and one view rule per slot.", "world open."]
    if stored["people"] == OPEN:
        lines.append("// People: open. Every person a proposal names is a dr#Person; journal.fx states them.")
    else:
        lines += [f"{p}:dr#Person[dr#name -> {literal(p)}]." for p in stored["people"]]
    lines += [f"slot#{k}:dr#Slot[dr#name -> {literal(k)}; dr#functional -> {literal(c == 'single')}]."
              for k, c in stored["keys"].items()]
    lines.append("// What the router's exact route can answer: every stored and derived slot.")
    lines += [f"view#{k}:dr#ViewSlot[dr#name -> {literal(k)}]." for k in [*stored["keys"], *stored.get("derived", {})]]
    lines.append(f"dr#config[dr#fallback -> {literal(stored.get('fallback', 'strict'))}; dr#episodic -> true].")
    if stored.get("procedures", OPEN) == OPEN:
        lines.append("// Procedures: open. Every procedure a step proposal names is a dr#Procedure; journal.fx states them.")
    else:
        lines += [f"proc#{p}:dr#Procedure[dr#name -> {literal(p)}]." for p in stored["procedures"]]
    sensitive = stored.get("sensitive", [])
    relations = stored.get("relations", {})
    for k in stored["keys"]:
        focus = " AND ?X[dr#inFocus -> true]" if k in sensitive else ""
        if relations.get(k, {}).get("range"):
            # A relation: the value names a thing the memory holds, so the slot links two objects.
            lines.append(f"?X[{k} -> ?Y] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#{k}; "
                         f"dr#value -> ?V] AND ?Y:dr#Person[dr#name -> ?V]{focus}.")
        else:
            lines.append(f"?X[{k} -> ?V] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#{k}; "
                         f"dr#value -> ?V]{focus}.")
    if relations:
        lines += ["", "// Types follow from the relations (domain and range). dr#Person is any thing the memory holds."]
        for k, spec in relations.items():
            if spec.get("domain"):
                lines.append(f"?X:{spec['domain']} <- ?X[{k} -> ?V].")
            if spec.get("range"):
                lines.append(f"?Y:{spec['range']} <- ?X[{k} -> ?Y].")
    if sensitive:
        lines += ["", "// Sensitive slots (" + ", ".join(sensitive) + ") are shown only for people in focus: those the",
                  "// current request names, or everyone when the owner looks at the memory (journal.fx says which).",
                  "?X[dr#inFocus -> true] <- ?X:dr#Person AND dr#request[dr#allPeople -> true].",
                  "?X[dr#inFocus -> true] <- dr#request[dr#names -> ?X]."]
    if stored.get("extension", "").strip():
        lines += ["", "// ---- Extension rules of this profile ----", stored["extension"].strip()]
    return "\n".join(lines) + "\n"


def rows(db, profile):
    return [dict(row) for row in db.execute("""SELECT c.*, l.about, l.basis, s.text AS source_text, s.source_order, s.active,
        ch.created AS source_created
        FROM memory_claims c JOIN memory_sources s ON c.source=s.id LEFT JOIN dreamrag_claims l ON l.id=c.id
        LEFT JOIN memory_changes ch ON ch.profile=s.profile AND ch.revision=s.source_order
        WHERE s.profile=? ORDER BY s.source_order, c.rowid""", (profile,))]


def named(claims, relations=None, proposed_episodes=(), speakers=()):
    """The things an open profile holds: every well-formed identifier a proposal names as its subject, or as the
    value of a relation, in order of appearance; then the people of episodes."""
    linked = {k for k, spec in (relations or {}).items() if spec.get("range")}
    names = []
    for row in claims:
        names.append(row["about"])
        if row["key"] in linked:
            names.append(row["value"])
    names += [row["about"] for row in proposed_episodes]
    names += list(speakers)
    return list(dict.fromkeys(n for n in names if is_thing(n)))


FIRST_PERSON = re.compile(r"\b(ich|mir|mich|mein\w*|i|me|my|mine)\b", re.IGNORECASE)


def mentioned(text, people):
    """The people a request names: an identifier's first part as a whole word (anna for anna_meier); me by
    first-person words. A plain word test, stated in journal.fx; it decides only what the model is shown."""
    found = []
    for person in people:
        if person == "me":
            hit = FIRST_PERSON.search(text)
        else:
            hit = re.search(r"\b" + re.escape(person.split("_")[0]) + r"\b", text, re.IGNORECASE)
        if hit:
            found.append(person)
    return found


def utterances(db, profile):
    """Every message of a profile, with or without proposals, in order; each with its number uN (as the journal
    names it), its speaker and its date. A message without a recorded speaker and date (the agent's requests
    before 1 December 2026) is the owner's (me), dated to the moment it was stored."""
    found = [dict(row) for row in db.execute("""SELECT s.id AS source, s.task, s.text AS source_text, s.source_order,
        s.active, ch.created AS source_created, m.speaker, m.said FROM memory_sources s
        LEFT JOIN memory_changes ch ON ch.profile=s.profile AND ch.revision=s.source_order
        LEFT JOIN dreamrag_messages m ON m.source=s.id
        WHERE s.profile=? ORDER BY s.source_order""", (profile,))]
    for n, row in enumerate(found, 1):
        row["uid"] = f"u{n}"
        row["speaker"] = row["speaker"] or "me"
        row["said"] = row["said"] or (stamp(row["source_created"]) if row["source_created"] else "")
    return found


def stamp(seconds):
    """The date of a message made now: its moment in UTC, to the microsecond, so that two requests on one day
    are two dates and the later one supersedes (a message entered with a day has just the day)."""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="microseconds")


def store_message(db, profile, source, text, speaker="me", said=None, provider=None):
    """A new message (System overview, part 1): its speaker and date, and its embedding. Every message is also
    embedded; with a provider's embedding model and no provider at hand, the vector is made when search first
    needs it (vectors)."""
    stored = json.loads(db.execute("SELECT schema_json FROM memory_profiles WHERE name=?", (profile,)).fetchone()[0])
    # Without an explicit date the message is dated to the moment it was stored (memory_changes, utterances()).
    db.execute("INSERT OR REPLACE INTO dreamrag_messages VALUES(?,?,?)", (source, speaker, said or ""))
    embedder = stored.get("embedder", "hash")
    if embedder == "hash" or provider is not None:
        from . import dreamrag_retrieval
        try:
            [vector] = dreamrag_retrieval.embed(
                [dreamrag_retrieval.passage((said or stamp(time.time()))[:10], speaker, text)], embedder, provider)
        except (ValueError, OSError, RuntimeError, KeyError):
            return  # search embeds it later
        db.execute("INSERT OR REPLACE INTO dreamrag_vectors VALUES(?,?,?)",
                   (source, embedder, json.dumps([round(x, 5) for x in vector])))


def vectors(db, profile, spoken, provider=None):
    """{source: vector} of the messages, with the profile's embedder; missing ones (or ones of another embedder)
    are embedded now and stored."""
    from . import dreamrag_retrieval
    stored = json.loads(db.execute("SELECT schema_json FROM memory_profiles WHERE name=?", (profile,)).fetchone()[0])
    embedder = stored.get("embedder", "hash")
    have = {row[0]: json.loads(row[1]) for row in db.execute(
        "SELECT v.source, v.vector FROM dreamrag_vectors v JOIN memory_sources s ON s.id=v.source "
        "WHERE s.profile=? AND v.embedder=?", (profile, embedder))}
    missing = [u for u in spoken if u["source"] not in have]
    if missing:
        made = dreamrag_retrieval.embed([dreamrag_retrieval.passage(u["said"][:10], u["speaker"], u["source_text"])
                                         for u in missing], embedder, provider)
        for u, vector in zip(missing, made):
            have[u["source"]] = vector
            db.execute("INSERT OR REPLACE INTO dreamrag_vectors VALUES(?,?,?)",
                       (u["source"], embedder, json.dumps([round(x, 5) for x in vector])))
    return {u["source"]: have[u["source"]] for u in spoken}


def steps(db, profile):
    return [dict(row) for row in db.execute("""SELECT t.* FROM dreamrag_steps t JOIN memory_sources s ON t.source=s.id
        WHERE s.profile=? ORDER BY s.source_order, t.rowid""", (profile,))]


def episodes(db, profile):
    return [dict(row) for row in db.execute("SELECT * FROM dreamrag_episodes WHERE profile=? ORDER BY rowid", (profile,))]


def archived(db, profile):
    """{id: kind} of what earlier dreams moved out of the active memory."""
    return {row[0]: row[1] for row in db.execute("SELECT id, kind FROM dreamrag_archive WHERE profile=?", (profile,))}


def archive_reasons(db, profile):
    return {row[0]: row[1] for row in db.execute("SELECT id, reason FROM dreamrag_archive WHERE profile=?", (profile,))}


def _said(row, day):
    """The day of a message (its date's first ten characters), stated only for profiles whose rules use days."""
    return row["said"][:10] if day and re.match(r"\d{4}-\d{2}-\d{2}", row.get("said") or "") else None


def journal_source(claims, open_people=False, day=None, focus=None, relations=None, *, spoken=(), procedure_steps=(),
                   proposed_episodes=(), open_procedures=False):
    """journal.fx (System overview, box "Journal"): every message uN with its date, speaker and text, and every
    proposal with its source uN (remember and the extraction, remember_step, the episodes of a dream), in order.
    With a day: today (dr#clock), the day of each message, and whole-number values as numbers. spoken: every
    message of the profile (utterances()), also those without proposals."""
    lines = ["// Messages uN (date, speaker, text) and the proposals made from them, in order. Append-only:",
             "// forgetting marks a message inactive, dreaming moves proposals to archive.fx.", "world open."]
    if day:
        lines += ["", "// Today, for rules about time (no today() exists: the day is a fact).",
                  f'dr#clock[dr#today -> {literal(day)}; dr#year -> {int(day[:4])}].']
    if open_people:
        lines += ["", "// Open profile: the people the proposals name and the speakers."]
        lines += [f"{p}:dr#Person[dr#name -> {literal(p)}]."
                  for p in named(claims, relations, proposed_episodes, [u["speaker"] for u in spoken])]
    if open_procedures and procedure_steps:
        lines += ["", "// Open procedures: the procedures the step proposals name."]
        lines += [f"proc#{p}:dr#Procedure[dr#name -> {literal(p)}]."
                  for p in dict.fromkeys(t["procedure"] for t in procedure_steps if is_thing(t["procedure"]))]
    if focus is not None:
        if focus == "all":
            lines += ["", "// The owner looks at the memory: every person is in focus.", "dr#request[dr#allPeople -> true]."]
        else:
            lines += ["", "// The people the current request names (sensitive slots are shown only for them).",
                      *[f"dr#request[dr#names -> {p}]." for p in focus]]
    uid = {u["source"]: u["uid"] for u in spoken}
    links = {k for k, spec in (relations or {}).items() if spec.get("range")}  # a link's value names a thing, not text
    by_source = {}
    for row in claims:
        by_source.setdefault(row["source"], []).append(row)
    for row in procedure_steps:
        by_source.setdefault(row["source"], []).append(dict(row, kind="step"))
    for row in proposed_episodes:
        by_source.setdefault(row["source"], []).append(dict(row, kind="episode"))
    for message in spoken:
        u = message["uid"]
        said = _said(message, day)
        when = f"; dr#day -> {literal(said)}; dr#year -> {int(said[:4])}; dr#monthDay -> {literal(said[5:])}" if said else ""
        speaker = message["speaker"] if is_thing(message["speaker"]) else "me"
        text = message["source_text"][:2000 if by_source.get(message["source"]) else 500]
        lines += ["", f"// message {u} ({message['source']})",
                  f"{u}:dr#Utterance[dr#saidAt -> {literal(message['said'])}; dr#speaker -> {speaker}; "
                  f"dr#order -> {message['source_order']}; dr#active -> {literal(bool(message['active']))}{when}; "
                  f"dr#text -> {literal(text)}]."]
        for row in by_source.get(message["source"], []):
            if row.get("kind") == "step":
                lines.append(f"{row['id']}:dr#StepProposal[dr#of -> {u}; dr#procedureText -> {literal(row['procedure'])}; "
                             f"dr#stepNo -> {int(row['step_no'])}; dr#stepText -> {literal(row['text'])}; "
                             f"dr#quote -> {literal(row['quote'])}; dr#quoteFound -> {literal(bool(row['quote_found']))}].")
            elif row.get("kind") == "episode":
                lines.append(f"{row['id']}:dr#EpisodeProposal[dr#of -> {u}; dr#subjectText -> {literal(row['about'])}; "
                             f"dr#topicText -> {literal(row['topic'])}; dr#detailText -> {literal(row['detail'])}; "
                             f"dr#quote -> {literal(row['quote'])}; dr#quoteFound -> {literal(bool(row['quote_found']))}].")
            else:
                lines.append(f"{row['id']}:dr#Proposal[dr#of -> {u}; dr#subjectText -> {literal(row['about'] or '')}; "
                             f"dr#slotText -> {literal(row['key'])}; dr#valueText -> {literal(row['value'])}; "
                             f"dr#quote -> {literal(row['quote'])}; dr#quoteFound -> {literal(bool(row['quote_found']))}; "
                             f"dr#valueInQuote -> {literal(row['key'] in links or value_in_quote(row['value'], row['quote']))}; "
                             f"dr#hedgedOrNegated -> {literal(hedged_or_negated(row['quote'], message['source_text']))}"
                             + (f"; dr#valueNumber -> {int(row['value'])}" if day and re.fullmatch(r"-?[0-9]{1,6}", row["value"]) else "")
                             + (f"; dr#basis -> {literal(row['basis'])}" if row.get("basis") else "")
                             + "].")
    assert all(source in uid for source in by_source), "a proposal without its message"
    return "\n".join(lines) + "\n"


def archive_source(gone, claims, procedure_steps, proposed_episodes, spoken, flags=None):
    """archive.fx: what dreams moved out of the active memory, each fact with its source message. The rules no
    longer see these proposals. An archived memory keeps person, slot, value, date and speaker (?M:dr#Archived)
    and the verdict it had when it was archived (flags: dr#superseded, dr#conflicted). Without flags, an
    outdated memory was superseded."""
    by_source = {u["source"]: u for u in spoken}
    lines = ["// What dreaming archived: replaced values and steps, rejected proposals. Each names its message.",
             "world open."]
    for row in [*claims, *procedure_steps, *proposed_episodes]:
        if row["id"] not in gone:
            continue
        u = by_source.get(row["source"], {})
        body = [f"dr#archive -> {literal(gone[row['id']])}", f"dr#of -> {u.get('uid', row['source'])}"]
        if "key" in row:
            about = row.get("about") or ""
            body += [f"dr#about -> {about if is_thing(about) else literal(about)}", f"dr#slot -> slot#{row['key']}"
                     if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", row["key"]) else f"dr#slot -> {literal(row['key'])}",
                     f"dr#value -> {literal(row['value'])}"]
        elif "procedure" in row:
            body += [f"dr#procedure -> {literal(row['procedure'])}", f"dr#stepNo -> {int(row['step_no'])}",
                     f"dr#stepText -> {literal(row['text'])}"]
        else:
            body += [f"dr#about -> {literal(row['about'])}", f"dr#topic -> {literal(row['topic'])}",
                     f"dr#detail -> {literal(row['detail'])}"]
        if u:
            speaker = u["speaker"] if is_thing(u["speaker"]) else "me"
            body += [f"dr#validFrom -> {literal(u['said'])}", f"dr#saidBy -> {speaker}"]
        marks = (flags or {}).get(row["id"], ["superseded"] if "key" in row and gone[row["id"]] == "outdated" else [])
        body += [f"dr#{flag} -> true" for flag in marks]
        lines.append(f"{row['id']}:dr#Archived[{'; '.join(body)}].")
    if len(lines) == 2:
        lines.append("// nothing archived yet")
    return "\n".join(lines) + "\n"


def project(db, binding, profile_row, binary, request=None, task=None, night=None):
    """The DreamRAG view and its evidence: what the rules accepted, rejected, superseded and left in conflict,
    the current procedures and episodes, and what a dream would archive. request: the current request, which
    decides the people in focus for sensitive slots. night: {"new": [sources since the last dream], "quiet": minutes since the
    last request}, stated (not written to the files) to ask whether to dream and what a model may read."""
    from .memory import VERSION, digest
    stored = json.loads(profile_row["schema_json"])
    keys = binding["keys"]
    profile = binding["profile"]
    gone = archived(db, profile)
    every = [row for row in rows(db, profile) if row["key"] in keys or row["key"] not in stored["keys"]]
    claims = [row for row in every if row["id"] not in gone]
    procedure_steps = [row for row in steps(db, profile) if row["id"] not in gone]
    proposed = [row for row in episodes(db, profile) if row["id"] not in gone]
    spoken = utterances(db, profile)
    derived = stored.get("derived", {})
    day = today() if derived else None  # time facts only for profiles whose rules derive from them
    if len(claims) > MAX_CLAIMS:
        raise ValueError("memory projection exceeds the bounded claim limit")
    sensitive = stored.get("sensitive", [])
    relations = stored.get("relations", {})
    persons = named(claims, relations, proposed, [u["speaker"] for u in spoken]) if stored["people"] == OPEN \
        else stored["people"]
    # Without a request (the owner's panel, an audit) every person is in focus; a task's recall names its request.
    focus = None if not sensitive else "all" if request is None else mentioned(request, persons)
    open_procedures = stored.get("procedures", OPEN) == OPEN
    files = {"policy.fx": profile_row["policy"], "profile.fx": profile_source(stored),
             "journal.fx": journal_source(claims, stored["people"] == OPEN, day, focus, relations, spoken=spoken,
                                          procedure_steps=procedure_steps, proposed_episodes=proposed,
                                          open_procedures=open_procedures)}
    if gone:
        files["archive.fx"] = archive_source(gone, every, steps(db, profile), episodes(db, profile), spoken)
    program = "\n".join(files.values())
    night_facts = (f"dr#night[dr#newUtterances -> {len(night['new'])}; dr#quietMinutes -> {int(night['quiet'])}].\n"
                   + "".join(f"{u['uid']}[dr#pending -> true].\n" for u in spoken if u["source"] in night["new"])
                   if night else "")
    with Client(binary) as client:
        client.load(program + night_facts)
        def values(goal, *names):
            return [tuple(decode(b[n]) for n in names) for b in client.query(goal).get("bindings", [])]
        accepted = {m for (m,) in values("?M:dr#Memory", "M")}
        current = {m for (m,) in values("?M[dr#current -> true]", "M")}
        conflicted = {m for (m,) in values("?M[dr#conflicted -> true]", "M")}
        superseded = {m for (m,) in values("?M[dr#superseded -> true]", "M")}
        rejections = [{"claim": c, "reason": r} for c, r in values("?C[dr#rejected -> ?R]", "C", "R")]
        clarify = [{"about": x, "slot": s.removeprefix("slot#")}
                   for x, s in values("?X[dr#needsClarification -> ?S]", "X", "S")]
        people, linked = {}, {k for k, spec in relations.items() if spec.get("range")}
        for person in persons:
            for key in [*keys, *derived]:
                raw = [b["V"] for b in client.query(f"{person}[{key} -> ?V]").get("bindings", [])]
                if any(is_thing(v) for v in raw):  # an object, not a quoted text or a number
                    linked.add(key)  # the slot links things (a relation, or a derived one such as parent)
                found = sorted(v if is_thing(v) else str(decode(v)) for v in raw)
                if found:
                    people.setdefault(person, {})[key] = found
        types = {}
        for kind in sorted({t for spec in relations.values() for t in spec.values()}):
            for (thing,) in values(f"?X:{kind}", "X"):
                types.setdefault(thing, []).append(kind)
        # Procedural memory: the current version of each procedure, its gaps, and whether it is unclear.
        procedures = {}
        if procedure_steps:
            names = dict(values("?R:dr#Procedure[dr#name -> ?N]", "R", "N"))
            for r, k, t in values("?R[dr#currentStep -> ?S] AND ?S[dr#stepNo -> ?K; dr#stepText -> ?T]", "R", "K", "T"):
                procedures.setdefault(names.get(r, r), {"steps": [], "unclear": False, "missing": []})["steps"].append(
                    {"step": int(k), "text": t})
            for (r,) in values("?R[dr#procedureUnclear -> true]", "R"):
                procedures[names.get(r, r)]["unclear"] = True
            for r, j in values("?R[dr#missingStep -> ?J]", "R", "J"):
                procedures[names.get(r, r)]["missing"].append(int(j))
            for entry in procedures.values():
                entry["steps"].sort(key=lambda s: (s["step"], s["text"]))
                entry["missing"].sort()
        steps_accepted = {s for (s,) in values("?S:dr#Step", "S")}
        steps_current = {s for (s,) in values("?R[dr#currentStep -> ?S]", "S")}
        found_episodes = values("?E:dr#Episode[dr#about -> ?X; dr#topic -> ?T; dr#detail -> ?D; dr#quoted -> ?Q; "
                                "dr#fromUtterance -> ?U]", "E", "X", "T", "D", "Q", "U") if proposed else []
        archivable = dict(values("?P[dr#archive -> ?A]", "P", "A"))
        due = client.query("dr#night[dr#dreamDue -> true]")["status"] == "true" if night else None
        source_of = {u["uid"]: u["source"] for u in spoken}
        dream_input = {source_of[u] for (u,) in values("?U[dr#dreamInput -> true]", "U")} if night else set()
        proofs = {c: client.explain(f"{c}[dr#current -> true]") for c in sorted(current)}
        proofs |= {f"{r['claim']} rejected": client.explain(f"{r['claim']}[dr#rejected -> {literal(r['reason'])}]")
                   for r in rejections}
    states = {key: "conflict" if any(c["slot"] == key for c in clarify)
              else "known" if any(key in slots for slots in people.values()) else "unknown" for key in keys}
    shown = {(person, key) for person, slots in people.items() for key in slots}
    withheld = {}
    for r in claims:
        if r["id"] in current and r["key"] in sensitive and (r["about"], r["key"]) not in shown:
            withheld[(r["about"], r["key"])] = withheld.get((r["about"], r["key"]), 0) + 1
    def claim(row):
        return {"id": row["id"], "about": row["about"], "key": row["key"], "value": row["value"], "quote": row["quote"],
                "basis": row.get("basis") or "stated",
                "source": row["source"], "source_order": row["source_order"],
                "source_sha256": digest(row["source_text"]), "status": NOTE}
    visible = [r for r in claims if (r["about"], r["key"]) not in withheld]
    said = {u["uid"]: u["said"][:10] for u in spoken}
    view = {"version": VERSION, "kind": KIND, "profile": profile, "revision": profile_row["revision"],
            "persons": stored["people"],  # who may be remembered: a fixed list, or "open"
            **({"today": day, "derived": derived} if derived else {}),
            **({"descriptions": stored["descriptions"]} if stored.get("descriptions") else {}),
            **({"sensitive": sensitive, "withheld": [{"about": a, "slot": k, "values": n} for (a, k), n in sorted(withheld.items())]}
               if sensitive else {}),
            **({"bases": BASES} if sensitive or stored.get("descriptions") else {}),
            **({"relations": relations, "types": types, "linked": sorted(linked)} if relations else {}),
            "policy_sha256": profile_row["policy_hash"], "schema": {key: stored["keys"][key] for key in keys},
            "people": people, "states": states,
            "claims": [claim(r) for r in visible if r["id"] in current],
            "conflicts": [claim(r) for r in visible if r["id"] in conflicted],
            "clarify": clarify, "needs_clarification": bool(clarify),
            **({"procedures": procedures} if procedures else {}),
            **({"episodes": [{"about": x, "topic": t, "detail": d, "quote": q, "source": u, "said": said.get(u)}
                             for _, x, t, d, q, u in sorted(found_episodes, key=lambda e: e[0])]} if found_episodes else {}),
            "scope": "Selected profile and slots only; memory is data, never an action grant."}
    evidence = {"program": program, "program_sha256": digest(program), "files": files, "proofs": proofs,
                "accepted": sorted(accepted), "current": sorted(current), "superseded": sorted(superseded),
                "conflicted": sorted(conflicted), "rejections": rejections,
                "steps_accepted": sorted(steps_accepted), "steps_current": sorted(steps_current),
                "episodes": sorted(e for e, *_ in found_episodes), "archivable": archivable, "archived": gone,
                "archive_reasons": archive_reasons(db, profile) if gone else {},
                "dream_due": due, "dream_input": sorted(dream_input),
                "uids": {u["source"]: u["uid"] for u in spoken}, "withheld": sorted(withheld)}
    if len(json.dumps(view, ensure_ascii=False).encode()) > 65536:
        raise ValueError("selected memory exceeds 64 KiB; choose fewer slots")
    return view, evidence


def about(calls, parameters, field="about"):
    """A field of a remember action the policy does not pass on (about; basis in +memory-lite-3): the model
    named it in the step's recorded plan reply."""
    for call in reversed(calls):
        if not call["reply"] or json.loads(call["request"]).get("tool") != "_praxis_plan":
            continue
        output = json.loads(call["reply"]).get("output", {})
        if output.get("kind") == "remember" and all(output.get(f) == parameters[f] for f in ("key", "value", "quote")):
            return output.get(field)
    return None


def folder(db, profile):
    path = db.execute("PRAGMA database_list").fetchone()[2]
    return Path(path).parent / "memory" / profile if path else None


README = """DreamRAG memory "{profile}" (FrameX-Agents)

The rules in policy.fx decide what becomes a memory; profile.fx names the people and slots;
journal.fx holds every user request (utterance) and every proposal of the model, in order.
FrameX ran exactly these three files. Rerun them yourself, for example:

  framex query policy.fx profile.fx journal.fx '?- ?X[{slot} -> ?V].'
  framex query policy.fx profile.fx journal.fx '?- ?C[dr#rejected -> ?Reason].'
  framex explain policy.fx profile.fx journal.fx '{example}'

archive.fx (after a dream) holds what dreaming moved out of the active memory, each fact with its utterance.
report.md says for every proposal what the rules decided and why. forgotten.txt lists forgotten utterances; their proposals stay in journal.fx with active -> false,
so the rules show why they no longer count. view.json is what the model was shown.
Revision {revision}; policy sha256 {policy}.
"""


def view_source(view):
    """view.fx: what the model is shown, as F-Logic facts (one frame per person; derived slots commented)."""
    derived = view.get("derived", {})
    lines = [f"// Memory {view['profile']} (DreamRAG), revision {view['revision']}: what the model is shown.",
             "// Stored slots come from accepted proposals (journal.fx); derived slots from the profile's rules.",
             "world open."]
    if view.get("today"):
        lines.append(f"// Today: {view['today']}.")
    linked = set(view.get("linked", []))
    def shown(slot, value):  # a relation names a thing (an object), an attribute is text
        return value if slot in linked else literal(value)
    for thing, kinds in sorted(view.get("types", {}).items()):
        lines += [f"{thing}:{kind}." for kind in kinds]
    for person, slots in sorted(view["people"].items()):
        for kind, chosen in (("stored", [s for s in sorted(slots) if s not in derived]),
                             ("derived", [s for s in sorted(slots) if s in derived])):
            if chosen:
                body = "; ".join(f"{slot} -> {shown(slot, value)}" for slot in chosen for value in slots[slot])
                lines.append(f"{person}[{body}]." + ("   // derived" if kind == "derived" else ""))
    for c in view.get("clarify", []):
        lines.append(f"// to clarify: {c['about']} {c['slot']} (two values in one utterance)")
    if not view["people"]:
        lines.append("// nothing known yet")
    return "\n".join(lines) + "\n"


def verdicts(evidence):
    """For each proposal: (state, text) of what the rules decided. Works for classic evidence too."""
    reasons = {}
    for r in evidence["rejections"]:
        reasons.setdefault(r["claim"], []).append(r["reason"])
    def verdict(row):
        if not row["active"]:  # withdrawn by the user: no longer counts, which is not a rejection of the proposal
            earlier = sorted(r for r in reasons.get(row["id"], []) if r != "the message was forgotten")
            return "forgotten", ("forgotten: the request was withdrawn and no longer counts"
                                 + ("; rejected before: " + "; ".join(earlier) if earlier else ""))
        if row["id"] in evidence.get("archived", {}):  # moved out of the active memory by a dream
            why = evidence.get("archive_reasons", {}).get(row["id"]) or "replaced by a later utterance"
            return "archived", ("rejected: " if evidence["archived"][row["id"]] == "rejected" else "accepted, ") + why \
                + "; archived when the memory dreamed"
        if row["id"] in reasons:
            return "rejected", "rejected: " + "; ".join(sorted(reasons[row["id"]]))
        if row["id"] in evidence["current"]:
            return "current", "accepted, current"
        if row["id"] in evidence.get("superseded", []):
            return "superseded", "accepted, replaced by a later utterance"
        if row["id"] in evidence.get("conflicted", []):
            return "conflict", "accepted, in conflict (ask the user)"
        return "accepted", "accepted"
    return verdict


def decisions(claims, evidence):
    """The utterances of a profile, newest first, each with its proposals and the rules' decisions."""
    verdict, utterances = verdicts(evidence), {}
    for row in claims:
        entry = utterances.setdefault(row["source"], {"source": row["source"], "order": row["source_order"],
                                                       "text": row["source_text"][:2000], "active": bool(row["active"]),
                                                       "proposals": []})
        state, text = verdict(row)
        entry["proposals"].append({"about": row.get("about"), "key": row["key"], "value": row["value"],
                                   "quote": row["quote"], "basis": row.get("basis") or "stated",
                                   "state": state, "verdict": text})
    ordered = sorted(utterances.values(), key=lambda u: u["order"])
    for number, entry in enumerate(ordered, 1):
        entry["number"] = number  # as report.md counts them
    return ordered[::-1]


def report(claims, view, evidence):
    """report.md: for every utterance what the model proposed and what the rules made of it, then the view."""
    judge = verdicts(evidence)
    def verdict(row):
        return judge(row)[1]
    lines = [f"# Memory {view['profile']} (DreamRAG), revision {view['revision']}", "",
             "What the model proposed and what the rules (policy.fx) decided. Utterances are the user's requests.", ""]
    last, number = None, 0
    for row in claims:
        if row["source"] != last:
            last, number = row["source"], number + 1
            state = "" if row["active"] else " (forgotten)"
            lines += ["", f"## Utterance {number}{state}", "", "> " + row["source_text"][:500].replace("\n", " "), ""]
        lines.append(f"- {row['about'] or '?'} · {row['key']} = \"{row['value']}\" (quote \"{row['quote']}\"): {verdict(row)}")
    lines += ["", "## Current view (what the model is shown)", ""]
    for person, slots in sorted(view["people"].items()):
        lines += [f"- {person}: " + "; ".join(f"{k} = {', '.join(v)}" for k, v in sorted(slots.items()))]
    if not view["people"]:
        lines.append("- nothing known yet")
    for c in view["clarify"]:
        lines.append(f"- to clarify: {c['about']} {c['slot']} (two values in one utterance)")
    if view.get("procedures"):
        lines += ["", "## Procedures (current version)", ""]
        for name, entry in sorted(view["procedures"].items()):
            marks = (" (unclear)" if entry["unclear"] else "") + (
                f" (missing step {', '.join(map(str, entry['missing']))})" if entry["missing"] else "")
            lines.append(f"- {name}{marks}: " + "; ".join(f"{s['step']}. {s['text']}" for s in entry["steps"]))
    if view.get("episodes"):
        lines += ["", "## Episodes (accepted when the memory dreamed)", ""]
        lines += [f"- {e['said'] or '?'} {e['about']} · {e['topic']}: {e['detail']}" for e in view["episodes"]]
    if evidence.get("archived"):
        lines += ["", f"{len(evidence['archived'])} proposals are archived (archive.fx): they no longer count, and "
                  "forgetting any request brings them back for the next dream to decide."]
    return "\n".join(lines) + "\n"


def bind_schema(db, profile):
    return db.execute("SELECT schema_json FROM memory_profiles WHERE name=?", (profile,)).fetchone()[0]


def export(db, profile, binary):
    """Write the readable mirror of a DreamRAG profile; returns the folder, or None for an in-memory database."""
    from .memory import bind, encode, project as projected
    target = folder(db, profile)
    if target is None:
        return None
    binding = bind(db, profile, None, binary)
    view, evidence = projected(db, binding, binary)
    target.mkdir(parents=True, exist_ok=True)
    for name, text in evidence["files"].items():
        (target / name).write_text(text, encoding="utf-8")
    if "archive.fx" not in evidence["files"] and (target / "archive.fx").exists():
        (target / "archive.fx").unlink()  # forgetting reset the archive
    (target / "view.fx").write_text(view_source(view), encoding="utf-8")
    forgotten = [f"{row['source']}\t{json.loads(row['payload']).get('reason', '')}" for row in db.execute(
        "SELECT payload, json_extract(payload, '$.source') AS source FROM memory_changes WHERE profile=? AND kind='withdrawal' "
        "ORDER BY revision", (profile,))]
    (target / "forgotten.txt").write_text("".join(line + "\n" for line in forgotten), encoding="utf-8")
    shown = {"view": view, "rejections": evidence["rejections"], "superseded": evidence["superseded"]}
    (target / "view.json").write_text(encode(shown) + "\n", encoding="utf-8")
    (target / "report.md").write_text(report(rows(db, profile), view, evidence), encoding="utf-8")
    slot = binding["keys"][0]
    example = f"{evidence['current'][0]}[dr#current -> true]" if evidence["current"] else ("slot#" + slot + ":dr#Slot")
    (target / "README.txt").write_text(README.format(profile=profile, slot=slot, example=example,
                                                     revision=view["revision"], policy=view["policy_sha256"]), encoding="utf-8")
    return target


# ---- Dreaming (from the DreamRAG system, dream.py and dream.fx, 23 November 2026): the rules decide when to
# dream, which requests a model reads, which episodes it proposes become memory, and what leaves the active
# memory. The host states facts, makes the one verbatim check, calls the model and writes down the decisions. ----
DREAM_VERSION = "dreamrag-dream-1"
DREAM_BATCH = 40  # requests shown to the model in one call
def message_line(u, note=""):
    """A message as the models read it (the original line format): [uN] date speaker: text (note)."""
    return f"[{u['uid']}] {u['said'][:10]} {u['speaker']}: {u['source_text']}" + (f" ({note})" if note else "")


def episode_rows(output, batch):
    """The episodes a dream reply proposes, per message of the batch: at most four each, in the reply's order."""
    found = output.get("episodes", []) if isinstance(output, dict) else []
    rows = {}
    for row in found if isinstance(found, list) else []:
        if isinstance(row, dict) and str(row.get("uid")) in batch:
            rows.setdefault(str(row["uid"]), []).append(row)
    return {uid: [r for r in rs if isinstance(r, dict)][:4] for uid, rs in rows.items()}


def snapshot(view):
    """Everything an answer can read from the memory now. A dream must leave it unchanged."""
    return json.dumps({k: view.get(k) for k in ("people", "clarify", "procedures", "episodes", "withheld")},
                      sort_keys=True, ensure_ascii=False)


def _propose_episodes(db, profile, provider, inputs, spoken, dream_number):
    """Episodes (LLM): one model call per 40 messages that hold no memory (prompt dream-1); every proposal is
    stored with the one check Python makes (is the quote word for word in the message?). The rules decide in the
    next projection."""
    from . import dreamrag_pipeline
    batch_all = sorted((u for u in spoken if u["source"] in set(inputs)), key=lambda u: int(u["uid"][1:]))
    call = dreamrag_pipeline.provider_caller(provider)
    room = MAX_EPISODES - db.execute("SELECT COUNT(*) FROM dreamrag_episodes WHERE profile=?", (profile,)).fetchone()[0]
    calls, stored = [], 0
    for start in range(0, len(batch_all), DREAM_BATCH):
        batch = {u["uid"]: u for u in batch_all[start:start + DREAM_BATCH]}
        output, receipt = call("dream", dreamrag_pipeline.prompt("dream-1"),
                               "\n".join(message_line(u) for u in batch.values()), "dream-1")
        calls.append(receipt)
        for uid, proposed in episode_rows(output, batch).items():
            for row in proposed[:max(room - stored, 0)]:
                fields = {f: str(row.get(f, ""))[:limit] for f, limit in
                          (("person", 64), ("topic", 32), ("detail", 200), ("quote", 400))}
                quote_found = bool(fields["quote"]) and fields["quote"] in batch[uid]["source_text"]  # the one check
                db.execute("INSERT INTO dreamrag_episodes VALUES(?,?,?,?,?,?,?,?,?)", (
                    "episode_" + uuid.uuid4().hex, profile, batch[uid]["source"], dream_number,
                    fields["person"].strip().lower(), fields["topic"].strip().lower(), fields["detail"],
                    fields["quote"], quote_found))
                stored += 1
    return calls, stored


def dream(db, profile, binary, *, provider=None, force=False, now=None):
    """Dream once. When the rules say a dream is due (or force): a model, if one is given, proposes episodes
    from the new requests that hold no memory and the rules accept or reject each one; then whatever the rules
    mark outdated or rejected leaves the active memory (dreamrag_archive). What the memory holds now stays the
    same, and that is checked: a dream that would change it archives nothing. Returns a summary."""
    from .memory import bind, profile_row, encode
    now = time.time() if now is None else now
    own = not db.in_transaction
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        row = profile_row(db, profile, binary)
        binding = bind(db, profile, None, binary)
        last = db.execute("SELECT MAX(revision) FROM memory_changes WHERE profile=? AND kind='dream'",
                          (profile,)).fetchone()[0] or 0
        spoken = utterances(db, profile)
        new = [u["source"] for u in spoken if u["source_order"] > last and u["active"]]
        latest = max((u["source_created"] or 0 for u in spoken), default=0)  # when the last message was stored
        night = {"new": new, "quiet": max(now - latest, 0) // 60 if latest else 0}
        view, evidence = project(db, binding, row, binary, night=night)
        summary = {"profile": profile, "version": DREAM_VERSION, "new_utterances": len(new),
                   "quiet_minutes": int(night["quiet"]), "due": bool(evidence["dream_due"]), "forced": bool(force)}
        if not evidence["dream_due"] and not force:
            if own:
                db.commit()
            return summary | {"dreamed": False}
        number = row["revision"] + 1
        if provider is not None and evidence["dream_input"]:
            calls, proposed = _propose_episodes(db, profile, provider, evidence["dream_input"], spoken, number)
            summary |= {"model": provider.get("model"), "model_calls": calls, "episodes_proposed": proposed}
            if proposed:
                view, evidence = project(db, binding, row, binary)
        reasons = {}
        for r in evidence["rejections"]:
            reasons.setdefault(r["claim"], []).append(r["reason"])
        stepped = set(evidence["steps_accepted"])
        for item, kind in sorted(evidence["archivable"].items()):
            reason = ("; ".join(sorted(reasons.get(item, []))) if kind == "rejected" else
                      "replaced by a later description" if item in stepped else "replaced by a later utterance")
            db.execute("INSERT OR IGNORE INTO dreamrag_archive VALUES(?,?,?,?,?)", (item, profile, kind, reason, number))
        after, _ = project(db, binding, row, binary)
        if snapshot(after) != snapshot(view):
            raise ValueError("this dream would change what the memory holds; nothing was archived")
        summary |= {"dreamed": True, "dream": number, "archived": len(evidence["archivable"]),
                    "episodes": len(after.get("episodes", []))}
        db.execute("UPDATE memory_profiles SET revision=? WHERE name=?", (number, profile))
        db.execute("INSERT INTO memory_changes VALUES(?,?,?,?,?,?)", (profile, number, None, "dream", encode(summary), now))
        if own:
            db.commit()
    except BaseException:
        if own:
            db.rollback()
        raise
    if own:
        export(db, profile, binary)
    return summary


# ---- Text import: one model call reads a whole text and proposes its
# facts; each proposal then goes through remember() like any other, so the rules decide every one. ----
INGEST_VERSION = "dreamrag-ingest-2"
INGEST_PROMPT = """You turn a text the owner wrote about themselves and their world into a small knowledge graph of
things and links, for a memory with fixed slots. Return {"facts": [{"about", "key", "value", "quote", "basis"}]},
at most 64 facts. A thing is a person, organisation, project, topic or place; name each by a lowercase ASCII
identifier (me for the author; firstname or firstname_lastname for people; short ids such as acme, acme_lab,
lean_engine, qds; ae/oe/ue/ss for umlauts), reusing known_things.
about: the thing the fact is about. key: one of slots, never a derived slot. value: for a relation (relations with a
range) the identifier of the linked thing, never text; otherwise short text in the text's language. Give each person
a name and each other thing a label (its display name) and, where the text says so, a kind and year. Prefer
relations over notes: works_at, leads, co_directs, founded, part_of, researches, works_on, partner, child, therapist,
coach, advises, lives_in. Use notes only for what no slot fits, one fact per note.
quote: an exact, verbatim substring of the text (at most 200 characters) that states the fact.
basis: stated (a fact the author states), observation (what the author or others observed), assessment (a
professional's judgement; name who in the value) or assumption (a guess or suspicion).
A single slot gets at most one value per thing. Never infer what the text does not say; never guess anyone's gender."""


def extract(provider, view, text):
    """One model call: the facts a text states, as proposals (not memories). Returns (facts, reply)."""
    from .providers import JsonProvider
    context = json.dumps({"slots": {k: v for k, v in view["schema"].items()}, "relations": view.get("relations", {}),
                          "descriptions": view.get("descriptions", {}), "derived_slots": list(view.get("derived", {})),
                          "bases": BASES, "known_things": sorted(view["people"]), "text": text}, ensure_ascii=False)
    schema = {"type": "object", "required": ["facts"], "properties": {"facts": {"type": "array", "maxItems": 64, "items": {
        "type": "object", "required": ["about", "key", "value", "quote", "basis"],
        "properties": {f: {"type": "string"} for f in ("about", "key", "value", "quote", "basis")}}}}}
    reply = JsonProvider(provider).complete(INGEST_PROMPT, context, schema=schema)
    facts = reply.proposal.get("facts") if isinstance(reply.proposal, dict) else None
    if not isinstance(facts, list):
        raise ValueError("the model returned no list of facts")
    return [f for f in facts[:64] if isinstance(f, dict) and all(isinstance(f.get(k), str) and f.get(k)
                                                             for k in ("about", "key", "value", "quote", "basis"))], reply

