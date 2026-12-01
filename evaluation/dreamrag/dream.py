"""Dreaming over a benchmark dataset (System overview, part 3 · CONSOLIDATE / DREAM).

The conversation is replayed day by day. At the end of each day the memory rules (dr#night[dr#dreamDue] in
src/framex_agents/policies/dreamrag.fx: at least 50 new messages and at least 60 quiet minutes) decide
whether to dream. A dream opens one FrameX session over the rules and the messages that still hold
something, plus the new ones, and:

1. shows the new messages that hold no memory to a model, if one is named (prompt dream-1, 40 messages per
   call); it proposes episodes, and the rules accept or reject each one (quote · detail · the speaker's own);
2. asks the rules which proposals leave the active memory (outdated or rejected); they go to the archive
   with their source, and a same-day contradiction stays active.

Python states facts, makes the one verbatim check for quotes, calls the model and writes down what the rules
decided. The agent's dreamrag.dream does the same for one person's memory in SQLite; here a whole dataset is
replayed. The result is derived: load_or_build rebuilds it from the dataset, the rules and the recorded model
calls, and keeps it in datasets/<size>/dreams/ (ignored by git). Forgetting a message means a new result.
"""
import hashlib
import json
import time
from pathlib import Path

import datamemory
import llm
from framex.tools import decode

from framex_agents import dreamrag

PROMPT = "dream-1"
QUIET_MINUTES = 480  # the night after the last message of a day
BATCH = 40           # messages shown to the model in one call


def line(u):
    return dreamrag.message_line(datamemory.message(u, 0))


class Dreamer:
    def __init__(self, folder, rows, *, binary, rule_files, model=None, models=None, max_matches=None, forget=()):
        self.folder = Path(folder)
        self.utterances, _, self.meta = datamemory.load_dataset(folder)
        self.utterances = [u for u in self.utterances if u["uid"] not in set(forget)]
        self.by_uid = {u["uid"]: u for u in self.utterances}
        self.rows, self.binary, self.max_matches = rows, binary, max_matches
        self.rule_files = [Path(f) for f in rule_files]
        self.model, self.models = model, models
        self.archived, self.reasons, self.flags, self.episodes = {}, {}, {}, []
        self.calls, self.nights = [], []

    def rules_text(self):
        return datamemory.rules_text(self.folder, self.rule_files, self.meta["today"])

    def due(self, client, new):
        client.request("add", source=f"dr#night[dr#newUtterances -> {new}; dr#quietMinutes -> {QUIET_MINUTES}].\n",
                       file="night")
        try:
            return client.query("dr#night[dr#dreamDue -> true]")["status"] == "true"
        finally:
            client.retract_source("night")

    def build(self):
        trigger = datamemory.EngineClient(self.binary)
        trigger.load(self.rules_text())
        pending, dreamed = [], 0
        try:
            for i, u in enumerate(self.utterances):
                pending.append(u)
                last_of_day = i + 1 == len(self.utterances) or self.utterances[i + 1]["date"] != u["date"]
                if last_of_day and self.due(trigger, len(pending)):
                    self.night(self.utterances[:i + 1], pending)
                    dreamed, pending = i + 1, []
        finally:
            trigger.close()
        return {"archived": self.archived, "reasons": self.reasons, "flags": self.flags, "episodes": self.episodes,
                "dreamed": dreamed,
                "nights": self.nights, "calls": self.calls}

    def holding(self, so_far):
        """The messages that still hold a proposal, a step or an episode outside the archive."""
        held = set()
        for u in so_far:
            claims, steps = datamemory.proposals(u, self.rows.get(u["uid"], []))
            if any(p["id"] not in self.archived for p in claims + steps):
                held.add(u["uid"])
        held |= {e["source"] for e in self.episodes if e["id"] not in self.archived}
        return held

    def night(self, so_far, pending):
        started = time.perf_counter()
        client = datamemory.EngineClient(self.binary, self.max_matches, request_timeout=600,
                                         max_transcript_bytes=256 * 1024 * 1024)
        try:
            client.load(self.rules_text())
            only = self.holding(so_far) | {u["uid"] for u in pending}
            text = datamemory.journal(so_far, self.rows, gone=self.archived, episodes=self.episodes, only=only,
                                      flags=self.flags)
            for n, part in enumerate(datamemory.chunks(text)):
                client.request("add", source=part, file=f"store{n}")
            client.request("add", source="".join(f"{u['uid']}[dr#pending -> true].\n" for u in pending), file="pending")
            loaded = time.perf_counter()
            proposed = self.propose_episodes(client) if self.model else []
            if proposed:
                client.request("add", file="episodes", source="".join(
                    f"{e['id']}:dr#EpisodeProposal[dr#of -> {e['source']}; dr#subjectText -> {datamemory.q(e['about'])}; "
                    f"dr#topicText -> {datamemory.q(e['topic'])}; dr#detailText -> {datamemory.q(e['detail'])}; "
                    f"dr#quote -> {datamemory.q(e['quote'])}; dr#quoteFound -> {str(e['quote_found']).lower()}].\n"
                    for e in proposed))
            decided = self.decide(client)
            decided.update(load_ms=round((loaded - started) * 1000, 1),
                           night_ms=round((time.perf_counter() - started) * 1000, 1),
                           date=pending[-1]["date"], new_utterances=len(pending), episodes_proposed=len(proposed))
            self.nights.append(decided)
        finally:
            client.close()

    def propose_episodes(self, client):
        answer = client.query("?U[dr#dreamInput -> true]")
        uids = sorted({decode(b["U"]) for b in answer.get("bindings", [])}, key=lambda x: int(x[1:]))
        out = []
        for start in range(0, len(uids), BATCH):
            batch = {uid: self.by_uid[uid] for uid in uids[start: start + BATCH]}
            output, receipt = self.models.call("dream", self.model, llm.prompt(PROMPT),
                                               "\n".join(line(u) for u in batch.values()), PROMPT)
            self.calls.append(receipt)
            for uid, rows in dreamrag.episode_rows(output, batch).items():
                for n, row in enumerate(rows, start=1):
                    quote = str(row.get("quote", ""))
                    out.append({"id": f"{uid}_e{n}", "source": uid, "about": str(row.get("person", "")).lower(),
                                "topic": str(row.get("topic", "")), "detail": str(row.get("detail", "")),
                                "quote": quote, "quote_found": bool(quote) and quote in batch[uid]["text"]})
        self.episodes += out
        return out

    def decide(self, client):
        def bindings(goal):
            return client.query(goal).get("bindings", [])
        new = {}
        for b in bindings("?P[dr#archive -> ?A]"):
            if decode(b["P"]) not in self.archived:
                new[decode(b["P"])] = decode(b["A"])
        for b in bindings("?P[dr#archive -> ?A] AND ?P[dr#rejected -> ?R]"):
            if decode(b["P"]) in new:
                self.reasons.setdefault(decode(b["P"]), []).append(decode(b["R"]))
        for flag in ("superseded", "conflicted"):  # the verdicts the archive keeps
            for b in bindings(f"?P[dr#archive -> ?A] AND ?P[dr#{flag} -> true]"):
                if decode(b["P"]) in new:
                    self.flags.setdefault(decode(b["P"]), []).append(flag)
        for pid in new:
            self.flags.setdefault(pid, [])
        self.archived.update(new)
        return {"archived": len(new), "archive_total": len(self.archived)}


def inputs_hash(text, rule_files, model):
    h = hashlib.sha256(text.encode())
    for f in [*rule_files, Path(__file__), Path(datamemory.__file__), Path(dreamrag.__file__)]:
        h.update(Path(f).read_bytes())
    h.update(str(model).encode())
    if model:
        h.update(llm.prompt(PROMPT).encode())
    return h.hexdigest()[:16]


def load_or_build(folder, rows, *, binary, rule_files, model=None, models=None, max_matches=None, cache=True,
                  forget=()):
    """The dream result for these inputs: read from datasets/<size>/dreams/ when its input hash matches,
    otherwise built (recorded model calls replay) and written there."""
    folder = Path(folder)
    utterances, _, _ = datamemory.load_dataset(folder)
    utterances = [u for u in utterances if u["uid"] not in set(forget)]
    key = inputs_hash(datamemory.journal(utterances, rows), rule_files, model)
    path = folder / "dreams" / f"{key}.json"
    if cache and path.exists():
        return json.loads(path.read_text())
    started = time.perf_counter()
    result = Dreamer(folder, rows, binary=binary, rule_files=rule_files, model=model, models=models,
                     max_matches=max_matches, forget=forget).build()
    result.update(inputs=key, model=model, rules=[Path(f).name for f in rule_files],
                  build_ms=round((time.perf_counter() - started) * 1000, 1))
    if cache:
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False) + "\n")
    return result
