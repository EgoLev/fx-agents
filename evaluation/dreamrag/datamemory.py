"""The DreamRAG memory over a benchmark dataset: the agent's own memory rules, a dataset's messages and the
proposals an extraction made from them.

The same rules decide as in the agent (src/framex_agents/policies/dreamrag.fx), with the dataset's profile
(dataset-profile.fx) and vocabulary (datasets/<size>/vocabulary.fx). The journal is written by the agent's
own dreamrag.journal_source, so a message here is a message there: uN with its date, speaker and text, its
proposals with their quote check. Only the bulk is different: a dataset of 6000 messages is loaded into one
FrameX session at once instead of message by message into SQLite.

Extraction sources (what proposes the rows; System overview, box "Extraction (LLM)"):
  gold    the generator's rows, a perfect extractor (control)
  noisy   the gold rows with seeded errors at a given rate (a weaker extractor)
  llm     rows a model proposed, recorded in datasets/<size>/extractions-<model>.jsonl (bench.py extract)
"""
import hashlib
import json
import random
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex import Client  # noqa: E402

from framex_agents import dreamrag  # noqa: E402

MEMORY_RULES = ROOT / "src/framex_agents/policies/dreamrag.fx"
PROFILE = HERE / "dataset-profile.fx"
ROUTE = ROOT / "src/framex_agents/policies/dreamrag-route.fx"
MAX_ROWS = 8  # proposals per message, as in the agent's extraction


class EngineClient(Client):
    """The FrameX client with a raised match budget. The engine's default budget (1,000,000 matches per
    evaluation) is a deliberate resource limit; the pairwise supersession rule exceeds it on L. A raised
    budget is recorded with every measurement."""

    def __init__(self, binary, max_matches=None, **kw):
        super().__init__(binary, **kw)
        if max_matches:
            self.process.kill()
            self.process.wait()
            self.process = subprocess.Popen([str(binary), "serve", "--max-matches", str(int(max_matches))],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                            encoding="utf-8", bufsize=1)


def q(text):
    return json.dumps(text, ensure_ascii=False)


def load_dataset(folder):
    folder = Path(folder)
    utterances = [json.loads(line) for line in (folder / "conversation.jsonl").read_text().splitlines() if line]
    questions = [json.loads(line) for line in (folder / "questions.jsonl").read_text().splitlines() if line]
    meta = json.loads((folder / "meta.json").read_text())
    return utterances, questions, meta


# ---- extraction sources --------------------------------------------------------------------------
def noisy_rows(utterances, rate, seed=7):
    """Seeded errors of the kinds a weaker extractor makes (dropped rows, paraphrased quotes, wrong slots and
    subjects, rows from the generator's trap sentences)."""
    r = random.Random(seed)
    out = {}
    for u in utterances:
        rows = []
        for row in u["gold_rows"]:
            if r.random() >= rate:
                rows.append(dict(row))
                continue
            kind = r.choice(["drop", "paraphrase", "slot", "subject"])
            if kind == "paraphrase":
                rows.append(dict(row, quote=row["quote"].lower().replace("i ", "they ", 1) + " (paraphrased)"))
            elif kind == "slot" and "slot" in row:
                rows.append(dict(row, slot={"livesIn": "home", "worksAt": "employer", "likes": "enjoys",
                                            "birthday": "bornOn"}[row["slot"]]))
            elif kind == "subject" and "subject" in row:
                rows.append(dict(row, subject=u["speaker"] if row["subject"] != u["speaker"] else "someone"))
        if "trap" in u["tags"] and r.random() < rate:
            words = u["text"].rstrip(".").split()
            # a row from a trap sentence
            if "move" in words:
                city = words[words.index("to") + 1]
                rows.append({"subject": u["speaker"], "slot": "livesIn", "value": city.lower(),
                             "quote": f"move to {city}"})
            else:
                rows.append({"subject": u["speaker"], "slot": "likes", "value": words[-1],
                             "quote": " ".join(words[-2:])})
        out[u["uid"]] = rows
    return out


def recorded_rows(path):
    rows = {}
    for line in Path(path).read_text().splitlines():
        if line:
            record = json.loads(line)
            rows[record["uid"]] = record.get("rows", [])
    return rows


def extraction(utterances, source, *, rate=0.15, seed=7, path=None):
    if source == "gold":
        return {u["uid"]: u["gold_rows"] for u in utterances}
    if source == "noisy":
        return noisy_rows(utterances, rate, seed)
    if source == "llm":
        return recorded_rows(path)
    raise ValueError(f"unknown extraction source {source}")


# ---- the journal, in the agent's own format ------------------------------------------------------------
def message(u, order):
    """A dataset utterance as the agent's journal knows a message."""
    return {"source": u["uid"], "uid": u["uid"], "task": u["uid"], "source_text": u["text"], "source_order": order,
            "active": True, "said": u["date"], "speaker": u["speaker"], "source_created": None}


def proposals(u, rows):
    """The rows proposed for one message as journal proposals. Python makes one check here: is the quote word
    for word in the message (quoteFound)?"""
    claims, steps = [], []
    n = s = 0
    for row in rows[:MAX_ROWS]:
        quote = str(row.get("quote", ""))
        found = bool(quote) and quote in u["text"]  # the one check Python makes
        if row.get("kind") == "step":
            s += 1
            try:
                number = int(row.get("position", 0))
            except (TypeError, ValueError):
                number = 0
            steps.append({"id": f"{u['uid']}_s{s}", "source": u["uid"], "procedure": str(row.get("procedure", "")),
                          "step_no": number, "text": str(row.get("text", "")), "quote": quote, "quote_found": found})
        else:
            n += 1
            claims.append({"id": f"{u['uid']}_{n}", "source": u["uid"], "about": str(row.get("subject", "")),
                           "key": str(row.get("slot", "")), "value": str(row.get("value", "")), "quote": quote,
                           "quote_found": found})
    return claims, steps


def journal(utterances, rows, *, gone=(), episodes=(), only=None, flags=None):
    """journal.fx for a dataset (dreamrag.journal_source) and the archive (dreamrag.archive_source).
    gone: {proposal id: archive kind} of earlier dreams; episodes: episode proposals of dreams; only: the uids
    to state (a night's session states only messages that still hold something, and the new ones); flags: the
    verdicts archived proposals had (dr#superseded, dr#conflicted)."""
    spoken, claims, steps = [], [], []
    for order, u in enumerate(utterances, 1):
        if only is not None and u["uid"] not in only:
            continue
        spoken.append(message(u, order))
        c, s = proposals(u, rows.get(u["uid"], []))
        claims += c
        steps += s
    stated = {m["source"] for m in spoken}
    episodes = [e for e in episodes if e["source"] in stated]
    text = dreamrag.journal_source([c for c in claims if c["id"] not in gone], spoken=spoken,
                                   procedure_steps=[s for s in steps if s["id"] not in gone],
                                   proposed_episodes=[e for e in episodes if e["id"] not in gone])
    if gone:
        text += dreamrag.archive_source(dict(gone), claims, steps, list(episodes), spoken,
                                        flags or {}).replace("world open.\n", "", 1)
    return text


def chunks(text, limit=900_000):
    """Split a journal at message boundaries into parts below the request limit of one load."""
    head, _, rest = text.partition("\n// message ")
    pieces = [head] + ["// message " + p for p in rest.split("\n// message ")] if rest else [head]
    parts, current, size = [], [], 0
    for piece in pieces:
        if current and size + len(piece.encode()) > limit:
            parts.append("\n".join(current) + "\n")
            current, size = [], 0
        current.append(piece)
        size += len(piece.encode())
    if current:
        parts.append("\n".join(current) + "\n")
    return parts


def rules_text(folder, rules, today):
    """The memory rules, the dataset profile, further rule files, the vocabulary and today."""
    return ("".join(Path(path).read_text() + "\n" for path in rules) + (Path(folder) / "vocabulary.fx").read_text()
            + f"dr#clock[dr#today -> {q(today)}].\n")


def default_rules(memory=None, extra=()):
    return [Path(memory or MEMORY_RULES), PROFILE, *[Path(r) for r in extra]]


class Memory:
    """One FrameX session over the memory rules, the dataset profile, the vocabulary and the journal."""

    def __init__(self, folder, rows, *, binary="framex", today=None, upto=None, timeout=600, max_matches=None,
                 rules=None, dream=None, forget=()):
        self.folder = Path(folder)
        self.utterances, self.questions, self.meta = load_dataset(folder)
        if upto is not None:
            self.utterances = self.utterances[:upto]
        self.utterances = [u for u in self.utterances if u["uid"] not in set(forget)]  # forgotten: not in the journal
        self.rows, self.today, self.binary = rows, today or self.meta["today"], binary
        self.timeout, self.max_matches = timeout, max_matches
        self.rules = [Path(r) for r in (rules or default_rules())]
        self.dream = dream  # a dream store (dream.py): what is archived and the episodes accepted or rejected
        self.client = None
        self.timings = {}

    def open(self):
        started = time.perf_counter()
        self.client = EngineClient(self.binary, self.max_matches, request_timeout=self.timeout,
                                   max_transcript_bytes=256 * 1024 * 1024)
        self.timings["max_matches"] = self.max_matches or "default"
        self.client.load(rules_text(self.folder, self.rules, self.today))
        dreamed = self.dream or {}
        text = journal(self.utterances, self.rows, gone=dreamed.get("archived", {}), episodes=dreamed.get("episodes", []),
                       flags=dreamed.get("flags", {}))
        if self.dream:
            self.timings["dream"] = {"archived": len(dreamed["archived"]), "episodes": len(dreamed["episodes"]),
                                     "inputs": dreamed.get("inputs")}
        self.timings["journal_bytes"] = len(text.encode())
        self.timings["journal_hash"] = hashlib.sha256(text.encode()).hexdigest()[:16]
        loaded = time.perf_counter()
        parts = chunks(text)
        for n, part in enumerate(parts):  # one request carries at most 1 MiB
            self.client.request("add", source=part, file=f"journal{n}")
        self.timings["journal_requests"] = len(parts)
        self.timings["load_rules_ms"] = round((loaded - started) * 1000, 1)
        self.timings["load_journal_ms"] = round((time.perf_counter() - loaded) * 1000, 1)
        return self

    def close(self):
        if self.client:
            self.client.close()
            self.client = None

    def __enter__(self):
        return self.open()

    def __exit__(self, *args):
        self.close()

    def query(self, text):
        started = time.perf_counter()
        answer = self.client.query(text)
        return answer, round((time.perf_counter() - started) * 1000, 2)

    def values(self, person, slot):
        from framex.tools import decode
        answer, ms = self.query(f"{person}[{slot} -> ?V]")
        return answer["status"], sorted(str(decode(b["V"])) for b in answer.get("bindings", [])), ms
