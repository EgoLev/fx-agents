"""Stream 4 privacy audit: does forgetting really remove data, and what reaches the model?

Runs the agent's real DreamRAG pipeline (remember_message, forget, answer) on a scratch database with a
scripted model (no key, no network), so it gives the same numbers every time. Every prompt the scripted model
receives is captured: that is exactly what would leave the machine.

    uv run python reports/live/privacy_audit.py --out reports/live/privacy_audit_before.json
    uv run python reports/live/privacy_audit.py --purge --out reports/live/privacy_audit_after.json

Checks
  forget_by_uN     forget with the id an answer cites (u1)
  residual         where the forgotten sentinels survive: every text column of every sqlite table (+ WAL),
                   every file of the profile folder, vectors of the forgotten sources
  answer_after     the exact answer about the forgotten fact
  egress_forgotten does a search question still send the forgotten text to the model?
  egress_sensitive a rejected sensitive statement about dana: is it sent for a question that does not name her?
"""

import argparse
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import dreamrag, dreamrag_pipeline, memory  # noqa: E402
from framex_agents.runtime import database  # noqa: E402

BINARY = str(ROOT / ".venv/bin/framex")
PROFILE = "audit"
SENTINELS = {"home": "Quintenfeld", "health": "knee surgery"}

# speaker, date, text, extraction rows the scripted model returns
MESSAGES = [
    ("dana", "2026-09-01", "I live in Quintenfeld.", [{"subject": "dana", "slot": "lives_in", "value": "Quintenfeld",
                                                         "quote": "I live in Quintenfeld."}]),
    ("dana", "2026-09-02", "My knee surgery is scheduled for Tuesday.",
     [{"subject": "dana", "slot": "health", "value": "knee surgery on Tuesday",
       "quote": "My knee surgery is scheduled for Tuesday."}]),
    ("bob", "2026-09-03", "I like jazz.", [{"subject": "bob", "slot": "likes", "value": "jazz", "quote": "I like jazz."}]),
    # A sensitive statement whose proposal the rules reject (the quote is not in the message): nothing is
    # current, so nothing is withheld, yet the message text is searchable (PR-1c).
    ("bob", "2026-09-04", "Dana was diagnosed with Brightlung syndrome.",
     [{"subject": "dana", "slot": "health", "value": "Brightlung syndrome", "quote": "Dana has Brightlung"}]),
]


class Scripted:
    """The model: extraction rows per message, an interpretation per question, an answer citing every line."""

    def __init__(self):
        self.prompts, self.rows, self.interpretation = [], [], {}

    def __call__(self, purpose, system, user, prompt_name):
        self.prompts.append({"purpose": purpose, "user": user})
        receipt = {"purpose": purpose, "model": "scripted", "prompt": prompt_name, "mode": "scripted", "tokens": 0,
                   "latency_ms": 0.0}
        if purpose == "extract":
            return {"rows": self.rows}, receipt
        if purpose == "interpret":
            return dict(self.interpretation), receipt
        if purpose == "answer":
            cites = sorted(set(dreamrag_pipeline.re.findall(r"\bu\d+\b", user)))
            return {"answer": "scripted", "status": "answered", "values": [], "cites": cites}, receipt
        return None, receipt


def residual(db_path, folder, forgotten_sources):
    """Every place a sentinel survives: sqlite text columns (+ the raw WAL), profile files, vectors."""
    hits = {}
    db = sqlite3.connect(db_path)
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for name, sentinel in SENTINELS.items():
        found = {}
        for table in tables:
            cols = [c[1] for c in db.execute(f"PRAGMA table_info({table})")]
            for col in cols:
                n = db.execute(f'SELECT COUNT(*) FROM "{table}" WHERE CAST("{col}" AS TEXT) LIKE ?',
                               (f"%{sentinel}%",)).fetchone()[0]
                if n:
                    found[f"sqlite:{table}.{col}"] = n
        for raw in (Path(db_path), Path(str(db_path) + "-wal")):
            if raw.exists() and sentinel.encode() in raw.read_bytes():
                found[f"raw:{raw.name}"] = raw.read_bytes().count(sentinel.encode())
        for f in sorted(folder.glob("*")) if folder.exists() else []:
            n = f.read_text(errors="ignore").count(sentinel)
            if n:
                found[f"file:{f.name}"] = n
        hits[name] = found
    vectors = db.execute(f"SELECT COUNT(*) FROM dreamrag_vectors WHERE source IN ({','.join('?' * len(forgotten_sources))})",
                         forgotten_sources).fetchone()[0]
    db.close()
    return hits, vectors


def ask(db, model, question, interpretation, request=None):
    model.interpretation = interpretation
    model.prompts.clear()
    record = dreamrag_pipeline.answer(db, PROFILE, question, BINARY, None, call=model, request=request)
    # Only the memory lines count: the question itself is the user's own words.
    sent = "\n".join(p["user"].split("\nMemory:\n", 1)[-1].rsplit("\n\nQuestion:", 1)[0]
                     for p in model.prompts if p["purpose"] == "answer")
    return record, sent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--purge", action="store_true", help="forget with purge=True (Stream 4), when available")
    ap.add_argument("--out")
    args = ap.parse_args()
    out = {"purge": args.purge}
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "state.sqlite"
        db = database(db_path)
        memory.initialize(db, PROFILE, {"kind": "dreamrag", "people": ["me", "dana", "bob"], "sensitive": ["health"],
                                        "keys": {"lives_in": "single", "likes": "many", "health": "many"}}, BINARY)
        model = Scripted()
        uid_of = {}
        for speaker, date, text, rows in MESSAGES:
            model.rows = rows
            r = dreamrag_pipeline.remember_message(db, PROFILE, text, BINARY, None, speaker=speaker, said=date, call=model)
            uid_of[text] = r["message"]
        source_of = {u["uid"]: u["source"] for u in dreamrag.utterances(db, PROFILE)}
        home, health = uid_of[MESSAGES[0][2]], uid_of[MESSAGES[1][2]]

        # Before forgetting: the rejected sensitive statement and a question that does not name dana.
        open_q = {"kind": "open", "person": "", "slot": "", "value": "", "procedure": ""}
        leaks = {}
        for q in ("Who was diagnosed with a syndrome?", "Any news from bob?"):
            _, sent = ask(db, model, q, open_q, request=q)
            leaks[q] = {"rejected_sensitive_text_sent": "Brightlung" in sent, "current_sensitive_text_sent": "knee" in sent}
        out["egress_sensitive"] = leaks

        # 1 · forget with the id the answer cites.
        try:
            memory.forget(db, PROFILE, home, "audit: forget by uN", BINARY)
            out["forget_by_uN"] = {"ref": home, "ok": True}
        except Exception as exc:  # noqa: BLE001  the finding is the error
            out["forget_by_uN"] = {"ref": home, "ok": False, "error": str(exc)}
        # 2 · forget both sentinel messages by their source id (purge when asked and available).
        kw = {"purge": True} if args.purge else {}
        receipts = []
        for uid in (home, health):
            try:
                receipts.append(memory.forget(db, PROFILE, source_of[uid], "audit: forget", BINARY, **kw))
            except TypeError:
                out["purge_unavailable"] = True
                receipts.append(memory.forget(db, PROFILE, source_of[uid], "audit: forget", BINARY))
        out["forget_receipts"] = receipts

        record, _ = ask(db, model, "Where does Dana live?", {"kind": "fact", "person": "dana", "slot": "lives_in",
                                                              "value": "", "procedure": ""})
        out["answer_after"] = {"route": record["route"], "status": record["status"], "answer": record["answer"]}
        _, sent = ask(db, model, "What about Quintenfeld and the knee surgery?",
                      {"kind": "open", "person": "", "slot": "", "value": "", "procedure": ""})
        out["egress_forgotten"] = {"forgotten_text_sent": any(s in sent for s in ("Quintenfeld", "knee surgery"))}
        # The rejected sensitive statement was hidden only while dana had a *current* health fact; is it
        # still withheld for a question that does not name her once that fact is forgotten?
        after = {}
        for q in ("Who was diagnosed with a syndrome?", "Any news from bob?"):
            _, sent = ask(db, model, q, open_q, request=q)
            after[q] = {"rejected_sensitive_text_sent": "Brightlung" in sent}
        out["egress_sensitive_after_forget"] = after
        db.close()
        hits, vectors = residual(db_path, Path(tmp) / "memory" / PROFILE, [source_of[home], source_of[health]])
        out["residual"] = hits
        out["residual_locations"] = {k: len(v) for k, v in hits.items()}
        out["vectors_of_forgotten_sources"] = vectors
    text = json.dumps(out, indent=1, ensure_ascii=False)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n")


if __name__ == "__main__":
    main()
