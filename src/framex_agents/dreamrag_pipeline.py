"""The memory of a personal assistant, as the System overview draws it (studio/EX10_Hackathon3).

Box colours: orange, a model proposes (a caller: the provider in the agent, recorded calls in the benchmark);
blue, FrameX rules decide (policies/dreamrag.fx, policies/dreamrag-route.fx); grey, Python; green, stored
data (SQLite and the files in memory/<profile>/, or a dataset in evaluation/dreamrag).

1 · REMEMBER (every new message)                                    remember_message()
    Message (date · speaker · text) -> Extraction (LLM, prompt extract-1) proposes rows person · slot ·
    value · quote -> Quote check (Python's only check) -> Journal (append-only) -> FrameX memory rules.
    Every message is also embedded (dreamrag.store_message, dreamrag_retrieval).
2 · ANSWER (every question)                                          answer(), the core answer_question()
    Question -> Interpretation (LLM, interpret-1): kind · person · slot -> Router (rules, its own session)
    Route 1 · exact   FrameX queries the current view; Python writes the answer. No answer model.
    Route 2 · steps   FrameX returns the steps of the current version. No answer model.
    Episode route     a model picks episodes by id (select-1); the answer is their quoted words
    Route 3 · search  ① 20 most similar ② MMR keeps 8 ③ rules label each line ④ reorder
                      ⑤ Answer model (LLM, answer-1) ⑥ Citation check (rules, verdict recorded)
    -> Answer + trace: the answer text, the route taken, the outcome, the sources uN, the rule proof.
3 · CONSOLIDATE / DREAM                                              dreamrag.dream()

The prompts are the original files of the DreamRAG system (prompts/dreamrag/), so the benchmark's recorded
calls replay byte for byte; a profile with other slots gets its own slot names in the same text.
"""
import json
from pathlib import Path
import re
import time
import unicodedata
import uuid

from framex import Client
from framex.tools import decode, literal

from . import dreamrag, dreamrag_retrieval

VERSION = "dreamrag-pipeline-1"
ROUTE = Path(__file__).parent / "policies/dreamrag-route.fx"
PROMPT_DIR = Path(__file__).parent / "prompts/dreamrag"
PROMPTS = {"answer": "answer-1", "interpret": "interpret-1", "summarize": "summarize-1", "extract": "extract-1",
           "dream": "dream-1", "select": "select-1"}
PROOF_LIMIT = 8192
FIRST_PERSON = ("i", "me", "my", "myself", "mine", "ich", "mir", "mich", "mein")  # an interpreted person that means the speaker
KINDS = ("fact", "list", "history", "count", "procedure", "open")
NAME = re.compile(r"[a-z][A-Za-z0-9_]{0,47}")  # a person or slot as an identifier (alice, livesIn, lives_in)
# The slots the original prompts name (the benchmark's datasets); other profiles get theirs instead.
DATASET_SLOTS = ("livesIn", "worksAt", "birthday", "likes", "giftIdea")


def prompt(name):
    """A versioned prompt: prompts/dreamrag/<name>.txt; the name is part of every receipt."""
    return (PROMPT_DIR / f"{name}.txt").read_text().strip()


def _alternatives(slots):
    return " | ".join(json.dumps(s) for s in slots)


def interpret_prompt(slots, procedures):
    """interpret-1 with the memory's procedures and, for a profile other than the datasets', its slots."""
    text = prompt("interpret-1").replace("PROCEDURES", "; ".join(procedures))
    if tuple(slots) != DATASET_SLOTS:
        text = text.replace(_alternatives(DATASET_SLOTS), _alternatives(slots))
        text = text.replace(" A gift for someone's birthday is slot giftIdea.", "")
    return text


def extract_prompt(slots, procedures):
    """extract-1 with the memory's procedures and, for a profile other than the datasets', its stored slots."""
    text = prompt("extract-1").replace("PROCEDURES", "; ".join(procedures))
    if tuple(slots) != DATASET_SLOTS[:4]:
        text = text.replace(_alternatives(DATASET_SLOTS[:4]), _alternatives(slots))
        text = text.replace("Places: the city name in lowercase ASCII (zurich for Zürich). Birthdays: 2026-MM-DD. "
                            "Employers and liked things: the words used, liked things in lowercase.",
                            "Values: the words used.")
    return text


def provider_caller(provider):
    """The orange boxes in the agent: one JSON call to the configured provider, with a receipt."""
    from .providers import JsonProvider

    def call(purpose, system, user, prompt_name):
        started = time.perf_counter()
        reply = JsonProvider(provider).complete(system, user)
        receipt = {"purpose": purpose, "model": provider.get("model"), "prompt": prompt_name, "mode": "live",
                   "tokens": reply.tokens, "latency_ms": round((time.perf_counter() - started) * 1000, 1)}
        return (reply.proposal if isinstance(reply.proposal, dict) else None), receipt
    return call


class Timed:
    """A FrameX session that adds up the time spent in it (framex_ms of a trace)."""

    def __init__(self, client):
        self.client, self.ms = client, 0.0

    def __getattr__(self, name):
        method = getattr(self.client, name)

        def timed(*args, **kwargs):
            started = time.perf_counter()
            try:
                return method(*args, **kwargs)
            finally:
                self.ms += (time.perf_counter() - started) * 1000
        return timed


def router_facts(memory):
    """What the router may know of the memory, stated by Python from the memory session: the people, the view
    slots, the procedures, and who has an accepted episode."""
    def names(goal):
        return sorted({decode(b["N"]) for b in memory.query(goal).get("bindings", [])})
    people = names("?X:dr#Person[dr#name -> ?N]")
    with_episodes = set(names("?E:dr#Episode[dr#about -> ?X] AND ?X[dr#name -> ?N]"))
    lines = [f"person{n}:dr#Person[dr#name -> {literal(name)}]." for n, name in enumerate(people)]
    lines += [f"view{n}:dr#ViewSlot[dr#name -> {literal(name)}]."
              for n, name in enumerate(names("?V:dr#ViewSlot[dr#name -> ?N]"))]
    lines += [f"procedure{n}:dr#Procedure[dr#name -> {literal(name)}]."
              for n, name in enumerate(names("?R:dr#Procedure[dr#name -> ?N]"))]
    lines += [f"person{n}[dr#hasEpisode -> true]." for n, name in enumerate(people) if name in with_episodes]
    lines += [f"functional{n}:dr#FunctionalSlot[dr#name -> {literal(name)}]."
              for n, name in enumerate(names("?S:dr#Slot[dr#name -> ?N; dr#functional -> true]"))]
    return "\n".join(lines) + "\n"


def open_router(binary, memory, *, fallback="strict", episodic=True, route=ROUTE, client=Client):
    """The router's own session: its rules, the memory's vocabulary and the strategy's configuration."""
    router = client(binary)
    router.load(Path(route).read_text() + "\n" + router_facts(memory)
                + f"dr#config[dr#fallback -> {literal(fallback)}; dr#episodic -> {literal(bool(episodic))}].\n")
    return router


# ======== 2 · ANSWER: the core, shared by the agent and the benchmark ========
def interpret(call, question, slots, procedures):
    """Interpretation (LLM): kind · person · slot (· value · procedure). Only words, never a route.
    Returns (interpretation, receipt)."""
    output, receipt = call("interpret", interpret_prompt(slots, procedures), question, PROMPTS["interpret"])
    out = output if isinstance(output, dict) else {}
    out = {k: str(out.get(k, "") or "").strip() for k in ("kind", "person", "slot", "value", "procedure")}
    out["person"] = out["person"].lower()
    for field in ("person", "slot"):  # they reach FrameX as identifiers; the router accepts only known ones
        if out[field] and not NAME.fullmatch(out[field]):
            out[field] = ""
    return out, receipt


def new_record(question):
    return {"question": question, "route": None, "outcome": None, "status": None, "answer": None, "values": [],
            "cites": [], "sources": [], "shown": [], "citation": None, "uncited": [], "proof": "",
            "model_calls": [], "framex_ms": 0.0, "retrieval_ms": None, "context_tokens": None, "interpretation": None}


def answer_question(memory, router, question, it, call, *, today, derived=(), search=None, qid="q", record=None,
                    cite_always=True, sensitive=()):
    """Router and routes for one interpreted question (it). memory and router are Timed FrameX sessions; search
    is ① ② ④ of route 3: search(question) -> ([(uN, score)] in the order to show, {uN: message}, ms).
    Returns the answer with its trace (record, updated in place when given). cite_always: run the citation check
    also for an answer that cites nothing (the benchmark's rules strategy checks only answers with citations).
    sensitive: the slots the profile marks sensitive; count and history read raw memories, so they withhold these
    for a person who is not in focus (dr#inFocus), as the exact route does through the view."""
    record = record if record is not None else new_record(question)
    record["interpretation"] = record.get("interpretation") or it
    if str(it.get("person", "")).strip().lower() in FIRST_PERSON:  # "Where do I live?": the speaker is `me` (the agent's own requests are `me`)
        record["resolved_person"] = "me"
        it = dict(it, person="me")
    before = memory.ms + router.ms
    router.request("add", file=qid, source=(
        f"{qid}:dr#Question[dr#kind -> {literal(it['kind'])}; dr#personText -> {literal(it['person'])}; "
        f"dr#slotText -> {literal(it['slot'])}; dr#valueText -> {literal(it['value'])}; "
        f"dr#procedureText -> {literal(it['procedure'])}].\n"))
    try:
        routes = [decode(b["R"]) for b in router.query(f"{qid}[dr#route -> ?R]").get("bindings", [])]
        route = routes[0] if routes else "none"
        record["route"] = route
        if route == "exact":
            _exact(memory, router, qid, it, derived, record, sensitive)
        elif route == "steps":
            _steps(memory, router, qid, it, record)
        elif route == "count":
            _count(memory, router, qid, it, derived, record, sensitive)
        elif route == "history":
            _history(memory, router, qid, it, derived, record, sensitive)
        elif route == "episodes":
            _episodes(memory, router, qid, it, question, call, record)
        elif route == "search":
            search_and_answer(memory, question, call, search, today, record)
        else:
            record.update(outcome=_outcome(router, qid), status="unknown",
                          answer="The rules do not cover this kind of question: they answer one person and one thing "
                                 "(where Alice lives, how many times she said something, what was before), or the steps "
                                 "of a procedure.")
        if record["outcome"] == "fallback":
            record["route"] = f"{route}, then search"
            search_and_answer(memory, question, call, search, today, record)
            record["outcome"] = "fallback"
        proofs = [router.explain(f"{qid}[dr#route -> {literal(route)}]")]
        outcome = [decode(b["O"]) for b in router.query(f"{qid}[dr#outcome -> ?O]").get("bindings", [])]
        if outcome:
            proofs.append(router.explain(f"{qid}[dr#outcome -> {literal(outcome[0])}]"))
        parts = [p if isinstance(p, str) else json.dumps(p) for p in proofs] + ([record["proof"]] if record["proof"] else [])
        record["proof"] = "\n\n".join(parts)[:PROOF_LIMIT]
        if cite_always or record["cites"]:
            check_citations(router, record, f"a_{qid}")
    finally:
        router.retract_source(qid)
    if not record["sources"]:
        record["sources"] = list(record["cites"])
    record["framex_ms"] = round(record.get("framex_ms") or 0.0, 2) + round(memory.ms + router.ms - before, 2)
    return record


def _outcome(router, qid, *facts):
    if facts:
        router.request("add", file=qid, source="".join(f"{fact}\n" for fact in facts))
    found = [decode(b["O"]) for b in router.query(f"{qid}[dr#outcome -> ?O]").get("bindings", [])]
    return found[0] if found else "unknown"


def _uids(text):
    return sorted(set(re.findall(r"\b(u\d+)\b", text)), key=lambda u: int(u[1:]))


def _exact(memory, router, qid, it, derived, record, sensitive=()):
    """Route 1 · exact: FrameX queries the current view; Python writes the answer. Never said -> unknown;
    conflict -> please clarify; sources from the proof."""
    person, slot, value = it["person"], it["slot"], it["value"].strip()
    raw = [b["V"] for b in memory.query(f"{person}[{slot} -> ?V]").get("bindings", [])]
    values = [str(decode(v)) for v in raw]
    current = list(values)
    if value and it["kind"] == "fact" and slot not in derived:  # "Does Bob like tea?": does it hold?
        held = [r for r, v in zip(raw, values) if v.casefold() == value.casefold()]
        if held:
            status, raw, values = "true", held, [value]
        elif values and memory.query(f"slot#{slot}[dr#functional -> true]")["status"] == "true":
            status = "no"  # one value and a different one is known: that is a "no", not an "unknown"
        else:
            status, raw, values = "unknown", [], []
    else:
        status = "bindings" if values else "unknown"
    clarify = memory.query(f"{person}[dr#needsClarification -> slot#{slot}]")["status"] == "true"
    outcome = _outcome(router, qid, f"{qid}[dr#exactStatus -> {literal(status)}].",
                       *([f"{qid}[dr#clarify -> true]."] if clarify else []))
    record["outcome"] = outcome
    if outcome == "answered":
        proof = "\n\n".join(p if isinstance(p, str) else json.dumps(p)
                            for p in (memory.explain(f"{person}[{slot} -> {r}]") for r in raw))
        if status == "no":
            record.update(status="answered", values=["no"], cites=_uids(proof), proof=proof[:PROOF_LIMIT],
                          answer=f"No, {person.capitalize()}'s {_words(slot)}: {', '.join(values)} ({', '.join(_uids(proof))}), not {value}.")
        else:
            record.update(status="answered", values=values, cites=_uids(proof), proof=proof[:PROOF_LIMIT],
                          answer=f"{person.capitalize()}'s {_words(slot)}: {', '.join(values)} (from the rules).")
        record["shown"] = record["cites"]
    elif outcome == "conflict":
        found = memory.query(f"?M[dr#conflicted -> true; dr#about -> {person}; dr#slot -> slot#{slot}] AND "
                             "?M[dr#of -> ?U; dr#value -> ?V; dr#saidBy -> ?B; dr#validFrom -> ?T]").get("bindings", [])
        sources = sorted({decode(b["U"]) for b in found}, key=_uid_key)
        answer = f"Statements about {person}'s {_words(slot)} contradict; the memory asks for clarification."
        if found and not (slot in sensitive and memory.query(f"{person}[dr#inFocus -> true]")["status"] != "true"):
            said = sorted({(str(decode(b["T"])), _uid_key(decode(b["U"])), str(decode(b["U"])), str(decode(b["V"])),
                            str(decode(b["B"]))) for b in found})
            parts = [f"{value} (said by {by} on {when[:10]}, {uid})" for when, _, uid, value, by in said]
            answer = (f"{person.capitalize()}'s {_words(slot)} is contested: " + " and ".join(parts)
                      + ". Which one is right?")
        record.update(status="conflict", sources=sources, answer=answer)
    elif outcome == "unknown":
        # Three different unknowns, and one that must stay the plain text: never said, and a sensitive slot of someone
        # not in focus, read the same on purpose (the text must not tell that something is withheld).
        if slot in derived:
            text = f"The memory cannot work out {person.capitalize()}'s {_words(slot)} from what it knows."
        elif value and current:
            text = f"The memory lists {', '.join(current)} for {person.capitalize()}'s {_words(slot)}, but not {value}."
        else:
            text = WITHHELD
        record.update(status="unknown", answer=text)


# ---- Routes 4 and 5 · count and history: what the memory already knows about what was said ----
# Both read the statements themselves (accepted memories, live and archived by a dream), not the current view, so
# they need no answer model. Wording per slot is data; a slot without an entry gets a text built from its name.
# Keyed by the folded slot name (livesIn, lives_in and LIVES-IN are one key, see _key).
PHRASES = {  # slot: (count: "<person> said N times that ...", history: "Before that, <person> ... <value>")
    "livesin": ("they live in {v}", "lived in {v}"), "worksat": ("they work at {v}", "worked at {v}"),
    "likes": ("they like {v}", "liked {v}"), "birthday": ("their birthday is {v}", "had the birthday {v}")}
LABELS = {"livesin": "home", "worksat": "employer", "likes": "likes", "birthday": "birthday", "giftidea": "gift idea",
          "reminder": "birthday reminder"}  # readable names for answer texts; record["values"] never uses them
WITHHELD = "The memory does not say."
CLIP = PROOF_LIMIT // 2  # answer_question joins the router's proofs with ours and clips at PROOF_LIMIT: stay well inside
MARK = "\n[proof truncated]"


def _clip(parts):
    """The proof of a count or history answer, with an explicit marker when it had to be cut."""
    text = "\n\n".join(p if isinstance(p, str) else json.dumps(p) for p in parts)
    return text if len(text) <= CLIP else text[:CLIP - len(MARK)] + MARK


def _fold(text):
    """Case and accents folded, so Opera, opera and Zürich, zurich compare equal. Letters of other scripts stay (they are
    not accents), and a value that is nothing but punctuation compares as itself, so no two values fold to the same
    empty text."""
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(re.sub(r"[\W_]+", " ", plain).split()) or text.strip()


def _key(slot):
    return re.sub(r"[\W_]+", "", slot).lower()


def _words(slot):
    """A slot as people say it: a label for the known slots, else its name split into words (petName -> pet name)."""
    return LABELS.get(_key(slot)) or re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", slot).replace("_", " ").lower()


def _uid_key(uid):
    return int(uid[1:]) if re.fullmatch(r"u\d+", uid) else 0


def _is_evidence(row, purpose):
    """The one place that decides which statements count as evidence for count and history. Today every accepted
    statement does. TODO(Stream 1): skip statements the authority rules outrank (dr#outranked, not dr#selfSaid), so a
    rumour can never become "the previous city". Archived rows would need that verdict kept in archive.fx."""
    return True


def _statements(memory, person, slot):
    """Every statement of person about slot that still counts: accepted memories and the outdated ones a dream
    archived (their source must still be active), oldest first: [{id, uid, value, by, said, archived}]."""
    found, base = {}, f"dr#about -> {person}; dr#slot -> slot#{slot}; dr#value -> ?V; dr#of -> ?U; dr#saidBy -> ?B; dr#validFrom -> ?T"
    for goal, archived in ((f"?M:dr#Memory[{base}]", False),
                           (f'?M:dr#Archived[dr#archive -> "outdated"; {base}] AND ?U[dr#active -> true]', True)):
        for b in memory.query(goal).get("bindings", []):
            found[str(decode(b["M"]))] = {"id": str(decode(b["M"])), "uid": str(decode(b["U"])), "value": str(decode(b["V"])),
                                         "by": str(decode(b["B"])), "said": str(decode(b["T"])), "archived": archived}
    return sorted(found.values(), key=lambda r: (r["said"], _uid_key(r["uid"]), r["id"]))


def _recall_context(memory, it, derived, sensitive):
    """Shared checks of count and history: (status, message). status is "ok", "none" (withheld) or "incomplete"."""
    person, slot = it["person"], it["slot"]
    if not (NAME.fullmatch(person) and NAME.fullmatch(slot)) or slot in derived:
        return "incomplete", "I can only count or look back at what a person said about a stored slot, not at a derived value."
    known = memory.query(f"?X:dr#Person[dr#name -> {literal(person)}]").get("bindings", [])
    declared = memory.query(f"?S:dr#Slot[dr#name -> {literal(slot)}]").get("bindings", [])
    if not known or not declared:
        return "incomplete", "Tell me whom and which kind of statement you mean."
    if slot in sensitive and memory.query(f"{person}[dr#inFocus -> true]")["status"] != "true":
        return "none", WITHHELD  # the exact route withholds a sensitive slot of someone the request does not name
    return "ok", ""


def _finish(router, qid, record, status, message):
    """No answer: the rules turn the status (none, incomplete) into the outcome unknown; the message says why."""
    record["outcome"] = _outcome(router, qid, f"{qid}[dr#recallStatus -> {literal(status)}].")
    record.update(status="unknown", answer=message)


def _count(memory, router, qid, it, derived, record, sensitive=()):
    """Route 4 · count: how many times did the person say it? The person's own statements (said by the person, also
    in a single-user profile), distinct messages, folded spelling; every counted message is cited. Never said ->
    unknown (open world), not "0"."""
    person, slot, value = it["person"], it["slot"], it["value"].strip()
    status, message = _recall_context(memory, it, derived, sensitive)
    if status == "ok" and not value:
        status, message = "incomplete", "Tell me what to count, for example: how many times did Carol say she likes opera?"
    if status != "ok":
        return _finish(router, qid, record, status, message)
    wanted = _fold(value)
    mine = [r for r in _statements(memory, person, slot) if _is_evidence(r, "count") and r["by"] == person
            and _fold(r["value"]) == wanted]
    counted = {}
    for r in mine:
        counted.setdefault(r["uid"], r)
    uids = sorted(counted, key=_uid_key)
    if not uids:
        return _finish(router, qid, record, "none", f"The memory holds no statement by {person.capitalize()} about {value}.")
    n = len(uids)
    phrase = PHRASES[_key(slot)][0].format(v=value) if _key(slot) in PHRASES else f"{_words(slot)} is {value}"
    record["outcome"] = _outcome(router, qid, f"{qid}[dr#recallStatus -> \"found\"].")
    proof = [f"{person} said it in {n} message(s) ({', '.join(uids)}): " + "; ".join(
        f"{u} on {counted[u]['said'][:10]}{' (archived)' if counted[u]['archived'] else ''}" for u in uids)]
    live = next((u for u in uids if not counted[u]["archived"]), None)  # one representative memory; the header lists all
    if live:
        proof.append(memory.explain(f"{counted[live]['id']}:dr#Memory"))
    record.update(status="answered", values=[str(n)], cites=uids, shown=uids, proof=_clip(proof),
        answer=f"{person.capitalize()} said {n} time{'s' if n != 1 else ''} that {phrase} ({', '.join(uids)}).")


def _runs(rows):
    """Rows grouped by their date (a date with two different values is a tie), as [(said, {folded: rows})] in order."""
    groups = []
    for r in rows:
        if not groups or groups[-1][0] != r["said"]:
            groups.append((r["said"], {}))
        groups[-1][1].setdefault(_fold(r["value"]), []).append(r)
    return groups


def _history(memory, router, qid, it, derived, record, sensitive=()):
    """Route 5 · history: what the slot was before the named value (or, with none named, before the current one).
    The person's own statements decide when there are any, otherwise all statements. Consecutive repeats of a value
    are one run; a date with two different values never gets an order (conflict). The answer names the earlier value
    only; both messages are cited."""
    person, slot, value = it["person"], it["slot"], it["value"].strip()
    status, message = _recall_context(memory, it, derived, sensitive)
    if status != "ok":
        return _finish(router, qid, record, status, message)
    rows = [r for r in _statements(memory, person, slot) if _is_evidence(r, "history")]
    rows = [r for r in rows if r["by"] == person] or rows  # prefer what the person said about themselves
    groups = _runs(rows)
    if value:  # the latest date on which the named value was stated
        target = max((i for i, (_, values) in enumerate(groups) if _fold(value) in values), default=None)
    else:
        target = len(groups) - 1 if groups else None
    if target is None:
        return _finish(router, qid, record, "none", f"The memory holds no statement for {person.capitalize()} naming {value}."
                       if value else f"The memory holds no {_words(slot)} history for {person.capitalize()}.")

    def tie(index):
        said, values = groups[index]
        return {"said": said[:10], "values": {k: [r["value"] for r in rs][0] for k, rs in values.items()},
                "uids": sorted({r["uid"] for rs in values.values() for r in rs}, key=_uid_key)}

    def conflict(index):
        t = tie(index)
        parts = [f"{v} ({', '.join(sorted({r['uid'] for r in groups[index][1][k]}, key=_uid_key))})" for k, v in t["values"].items()]
        record["outcome"] = _outcome(router, qid, f"{qid}[dr#recallStatus -> \"conflict\"].")
        record.update(status="conflict", sources=t["uids"], cites=[], shown=[],
                      answer=f"Statements about {person.capitalize()}'s {_words(slot)} on {t['said']} contradict: "
                             + " and ".join(parts) + "; the memory asks for clarification.")

    if len(groups[target][1]) > 1:
        return conflict(target)
    start = target
    while start > 0 and len(groups[start - 1][1]) == 1 and next(iter(groups[start - 1][1])) == next(iter(groups[target][1])):
        start -= 1
    if start == 0:
        return _finish(router, qid, record, "none", f"The memory holds no value of {_words(slot)} before that for {person.capitalize()}.")
    if len(groups[start - 1][1]) > 1:
        return conflict(start - 1)
    before = next(iter(groups[start - 1][1].values()))[-1]
    moved = next(iter(groups[start][1].values()))[0]
    shown = sorted({before["uid"], moved["uid"]}, key=_uid_key)
    old = before["value"]
    if old == old.lower():  # capitalise a plain lowercase value ("biel" -> "Biel"); leave "eBay" and "ABB" alone
        old = old[:1].upper() + old[1:]
    text = (f"{person.capitalize()} " + PHRASES[_key(slot)][1].format(v=old)) if _key(slot) in PHRASES \
        else f"{person.capitalize()}'s {_words(slot)} was {old}"
    record["outcome"] = _outcome(router, qid, f"{qid}[dr#recallStatus -> \"found\"].")
    proof = [f"{before['uid']} ({before['said'][:10]}{', archived' if before['archived'] else ''}): {before['value']}; "
             f"then {moved['uid']} ({moved['said'][:10]}{', archived' if moved['archived'] else ''}): {moved['value']}"]
    if not before["archived"]:
        proof.append(memory.explain(f"{before['id']}:dr#Memory"))
    record.update(status="answered", values=[before["value"]], cites=shown, shown=shown, proof=_clip(proof),
        answer=f"Before that, {text} ({before['uid']}).")


def _steps(memory, router, qid, it, record):
    """Route 2 · steps: FrameX returns the steps of the current version. No answer model."""
    name = literal(it["procedure"])
    found = memory.query(f"?R:dr#Procedure[dr#name -> {name}] AND ?R[dr#currentStep -> ?S] AND "
                         "?S[dr#stepNo -> ?K; dr#stepText -> ?T; dr#fromUtterance -> ?U]").get("bindings", [])
    steps = sorted({(int(decode(b["K"])), decode(b["T"]), decode(b["U"])) for b in found})
    unclear = memory.query(f"?R:dr#Procedure[dr#name -> {name}] AND ?R[dr#procedureUnclear -> true]")["status"] == "true"
    missing = sorted({int(decode(b["J"])) for b in memory.query(
        f"?R:dr#Procedure[dr#name -> {name}] AND ?R[dr#missingStep -> ?J]").get("bindings", [])})
    outcome = _outcome(router, qid, *([f"{qid}[dr#stepsFound -> true]."] if steps else []),
                       *([f"{qid}[dr#procUnclear -> true]."] if unclear else []),
                       *([f"{qid}[dr#stepsMissing -> true]."] if missing else []))
    record["outcome"] = outcome
    if outcome == "unknown" and steps and missing and not unclear:  # a gap in the numbering: name it, do not skip it
        which = ", ".join(str(j) for j in missing)
        record.update(status="unknown", sources=sorted({u for _, _, u in steps}, key=_uid_key),
                      answer=f"The memory holds {'steps' if len(missing) > 1 else 'a version'} of {it['procedure']} but "
                             f"step {which} is missing, so I will not guess it.")
    elif outcome == "answered":
        record.update(status="answered", values=[t for _, t, _ in steps],
                      answer=f"To {it['procedure']}: " + ", then ".join(t for _, t, _ in steps) + ".",
                      cites=sorted({u for _, _, u in steps}, key=lambda u: int(u[1:])))
    else:
        record.update(status=outcome, answer=(f"The memory holds conflicting descriptions of {it['procedure']}; tell me which one is right."
                                              if unclear else f"The memory holds no steps for {it['procedure']}."))
    record["shown"] = record["cites"]


def _episodes(memory, router, qid, it, question, call, record):
    """Episode route: the episodes dreaming accepted for this person. The model only picks which of them answer
    (by id, prompt select-1); the answer is their quotes, word for word."""
    found = memory.query(f"?E:dr#Episode[dr#about -> {it['person']}; dr#topic -> ?T; dr#quoted -> ?Q; "
                         "dr#fromUtterance -> ?U]").get("bindings", [])
    episodes = sorted({(decode(b["U"]), decode(b["T"]), decode(b["Q"])) for b in found}, key=lambda e: int(e[0][1:]))
    picked = []
    if episodes:
        user = f"Question: {question}\nEpisodes:\n" + "\n".join(f"[{uid}] {topic}: {quote}" for uid, topic, quote in episodes)
        output, receipt = call("select", prompt(PROMPTS["select"]), user, PROMPTS["select"])
        record["model_calls"].append(receipt)
        ids = output.get("pick", []) if isinstance(output, dict) and isinstance(output.get("pick"), list) else []
        picked = [e for e in episodes if e[0] in {str(i) for i in ids}]  # only ids the host numbered
    record["episodes_shown"] = [uid for uid, _, _ in episodes]
    outcome = _outcome(router, qid, *([f"{qid}[dr#episodesFound -> true]."] if picked else []))
    record["outcome"] = outcome
    if outcome == "answered":
        record.update(status="answered", values=[q for _, _, q in picked], cites=[u for u, _, _ in picked],
                      answer=f"{it['person'].capitalize()}: " + "; ".join(f"\"{q}\" ({u})" for u, _, q in picked)
                      + " (from dreaming).")
        record["shown"] = record["episodes_shown"]
    elif outcome == "unknown":
        record.update(status="unknown", answer="The memory holds no episode that answers this.")


def label_lines(memory, uids):
    """③ What the rules concluded about the statements of each message: current, superseded, in conflict.
    Retrieval shows these next to a passage, as rules: <flag>:<slot>."""
    out = {}
    for uid in uids:
        notes = []
        for flag in ("superseded", "conflicted", "current"):
            for b in memory.query(f"?M[dr#of -> {uid}; dr#{flag} -> true; dr#slot -> ?S]").get("bindings", []):
                notes.append(f"{flag}:{str(decode(b['S'])).removeprefix('slot#')}")
        if memory.query(f"?M[dr#of -> {uid}; dr#stepSuperseded -> true]").get("bindings"):
            notes.append("superseded:procedure")
        out[uid] = sorted(set(notes))
    return out


def search_and_answer(memory, question, call, search, today, record):
    """Route 3 · search: ① ② ④ by search(), ③ the rules label each line (when there is a memory session), ⑤ the
    answer model reads the lines."""
    ordered, messages, ms = search(question) if search else ([], {}, 0.0)
    record["retrieval_ms"] = ms
    record["retrieved"] = [{"uid": uid, "score": score} for uid, score in ordered]
    labels = label_lines(memory, [uid for uid, _ in ordered]) if memory is not None else {}
    lines = [dreamrag.message_line(messages[uid], "; ".join("rules: " + n for n in labels.get(uid, [])))
             for uid, _ in ordered]
    answer_from_lines(call, question, lines, today, record)


def answer_from_lines(call, question, lines, today, record):
    """⑤ The answer model reads the lines and writes JSON: answer, status, values, cited lines uN."""
    record["shown"] = sorted({m for text in lines for m in re.findall(r"\bu\d+\b", text)}, key=lambda u: int(u[1:]))
    memory_text = "\n".join(lines)
    record["context_tokens"] = dreamrag_retrieval.estimate_tokens(memory_text)
    user = f"Today: {today}\nMemory:\n{memory_text}\n\nQuestion: {question}"
    output, receipt = call("answer", prompt(PROMPTS["answer"]), user, PROMPTS["answer"])
    record["model_calls"].append(receipt)
    take_answer(record, output, receipt)


def take_answer(record, output, receipt):
    if not isinstance(output, dict):
        record.update(status="error", answer=receipt.get("error") or "no valid JSON answer", outcome="error")
        return
    status = output.get("status") if output.get("status") in ("answered", "unknown", "conflict") else "answered"
    values = output.get("values") if isinstance(output.get("values"), list) else []
    cites = output.get("cites") if isinstance(output.get("cites"), list) else []
    record.update(status=status, answer=str(output.get("answer", ""))[:600],
                  values=[str(v)[:200] for v in values][:20], cites=[str(c)[:12] for c in cites][:30],
                  outcome=record["outcome"] or status)


def check_citations(router, record, aid):
    """⑥ Citation check (rules): was every cited line shown to the model? The verdict is recorded."""
    facts = [f"{aid}:dr#Answer."] + [f"{aid}[dr#cites -> {literal(c)}]." for c in record["cites"]] + [
        f"{aid}[dr#shown -> {literal(u)}]." for u in record["shown"]]
    router.request("add", file=aid, source="\n".join(facts) + "\n")
    try:
        verdict = router.query(f"{aid}[dr#citation -> ?C]").get("bindings", [])
        uncited = router.query(f"{aid}[dr#uncited -> ?U]").get("bindings", [])
    finally:
        router.retract_source(aid)
    record["citation"] = decode(verdict[0]["C"]) if verdict else None
    record["uncited"] = [decode(b["U"]) for b in uncited]


# ======== the agent's memory (SQLite) through the same core ========
def _profile(db, profile, binary):
    from . import memory
    binding = memory.bind(db, profile, None, binary)
    if not dreamrag.is_kind(binding.get("kind")):
        raise ValueError("only a DreamRAG memory remembers messages and answers questions")
    return binding, json.loads(memory.profile_row(db, profile, binary)["schema_json"])


def _procedures(view, stored):
    known = sorted(view.get("procedures", {})) if stored.get("procedures", "open") == "open" else stored["procedures"]
    return known or ["(none yet: name a new one by a lowercase identifier such as renew_permit)"]


def remember_message(db, profile, text, binary, provider, *, speaker="me", said=None, call=None):
    """1 · Remember: a message enters the journal; the extraction model proposes rows (extract-1), Python checks
    every quote, and the memory rules decide each one. Returns the message uN and every row's decision."""
    from . import memory
    from .runtime import Refused
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > 16000:
        raise ValueError("a message is text of at most 16000 bytes")
    if not dreamrag.is_thing(speaker):
        raise ValueError("the speaker is a lowercase identifier, such as me or alice")
    if said is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ][0-9:.+-]{1,40})?", said):
        raise ValueError("the date is an ISO date such as 2026-09-10")
    binding, stored = _profile(db, profile, binary)
    view, _ = memory.project(db, binding, binary)
    call = call or provider_caller(provider)
    output, receipt = call("extract", extract_prompt(list(stored["keys"]), _procedures(view, stored)),
                           f"Speaker: {speaker}\nUtterance: {text}", PROMPTS["extract"])
    rows = output.get("rows", []) if isinstance(output, dict) and isinstance(output.get("rows"), list) else []
    rows = [r for r in rows if isinstance(r, dict)][:8]
    task = "message_" + uuid.uuid4().hex
    db.execute("BEGIN IMMEDIATE")
    try:  # the message enters the journal first, also when nothing is extracted from it
        revision = memory.profile_row(db, profile, binary)["revision"] + 1
        source, _ = memory._source(db, profile, task, text, revision, speaker, said)
        db.execute("UPDATE memory_profiles SET revision=? WHERE name=?", (revision, profile))
        db.execute("INSERT INTO memory_changes VALUES(?,?,?,?,?,?)",
                   (profile, revision, task, "utterance", memory.encode({"source": source, "speaker": speaker}), time.time()))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    decided, message = [], {"id": task, "goal": text}
    for n, row in enumerate(rows):
        quote = str(row.get("quote", ""))
        try:
            if row.get("kind") == "step":
                result, _ = memory.remember_step(db, message, f"row{n}", binding, {
                    "procedure": str(row.get("procedure", "")), "step": str(row.get("position", "")),
                    "text": str(row.get("text", "")), "quote": quote}, binary)
            else:
                result, _ = memory.remember(db, message, f"row{n}", binding, {
                    "key": str(row.get("slot", "")), "value": str(row.get("value", "")), "quote": quote}, binary,
                    about=str(row.get("subject", "")).lower() or speaker)
            decided.append(row | {"quoteFound": bool(quote) and quote in text, "accepted": result["accepted"],
                                  "reason": result["reason"]})
        except Refused as exc:
            decided.append(row | {"quoteFound": bool(quote) and quote in text, "accepted": False, "reason": str(exc)})
    dreamrag.export(db, profile, binary)
    uid = {u["source"]: u["uid"] for u in dreamrag.utterances(db, profile)}[source]
    return {"version": VERSION, "message": uid, "speaker": speaker, "rows": decided, "model_calls": [receipt]}


def answer(db, profile, question, binary, provider, *, request=None, task=None, call=None):
    """2 · Answer, on the agent's memory: interpretation, router, route; the answer with its trace. request: the
    agent's current request (people in focus for sensitive slots); task: its task, whose own message search skips."""
    from . import memory as memories
    if not isinstance(question, str) or not question.strip() or len(question.encode()) > 4000:
        raise ValueError("a question is text of at most 4000 bytes")
    binding, stored = _profile(db, profile, binary)
    view, evidence = memories.project(db, binding, binary, request if request is not None else question)
    call = call or provider_caller(provider)
    slots = [*stored["keys"], *stored.get("derived", {})]
    it, receipt = interpret(call, question, slots, _procedures(view, stored))
    claims = dreamrag.rows(db, profile)
    hidden = {r["source"] for r in claims if (r["about"], r["key"]) in {tuple(w) for w in evidence["withheld"]}}
    candidates = {u["uid"]: u for u in dreamrag.utterances(db, profile)
                  if u["active"] and u["task"] != task and u["source"] not in hidden and u["source_text"].strip()}

    def search(text):
        started = time.perf_counter()
        if not candidates:
            return [], {}, 0.0
        by_source = dreamrag.vectors(db, profile, list(candidates.values()), provider)
        vectors = {u["uid"]: by_source[u["source"]] for u in candidates.values()}
        [query] = dreamrag_retrieval.embed([text], stored.get("embedder", "hash"), provider)
        hits = dreamrag_retrieval.search(query, vectors, dreamrag_retrieval.CANDIDATES,
                                         dates={k: u["said"] for k, u in candidates.items()}, today=dreamrag.today(),
                                         strength=stored.get("forgetting_days"))
        ordered = dreamrag_retrieval.lost_in_the_middle(dreamrag_retrieval.mmr(hits, vectors, dreamrag_retrieval.PICK))
        return ordered, candidates, round((time.perf_counter() - started) * 1000, 2)

    record = new_record(question)
    record["model_calls"].append(receipt)
    with Client(binary) as client:
        client.load(evidence["program"])
        mem = Timed(client)
        with open_router(binary, mem, fallback=stored.get("fallback", "strict")) as raw_router:
            answer_question(mem, Timed(raw_router), question, it, call, today=dreamrag.today(),
                            derived=set(stored.get("derived", {})), search=search, record=record,
                            sensitive=set(stored.get("sensitive", [])))
    record["version"] = VERSION
    return record
