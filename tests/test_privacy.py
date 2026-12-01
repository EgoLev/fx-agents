"""Stream 4 · privacy and control (offline, real native rules, scripted model).

forget by what the user sees (uN, claim ids), a dry run, purge that really removes the content, the forget request
itself, sensitive sources withheld for every proposal state, unambiguous names, the permission checks of the
service, settings kept through init and rule edits.
"""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import dreamrag, dreamrag_pipeline, memory, memory_actions, memory_rules  # noqa: E402
from framex_agents.runtime import database  # noqa: E402
from framex_agents.service import Service  # noqa: E402

BINARY = str(ROOT / ".venv/bin/framex")
SCHEMA = {"kind": "dreamrag", "people": ["me", "dana", "bob", "anna_meier", "anna_schmidt"], "sensitive": ["health"],
          "keys": {"lives_in": "single", "likes": "many", "health": "many"}}
OPEN = {"kind": "open", "person": "", "slot": "", "value": "", "procedure": ""}


class Scripted:
    """The model: the rows to extract, the interpretation to return; it records every prompt it is sent."""

    def __init__(self):
        self.rows, self.interpretation, self.prompts = [], OPEN, []

    def __call__(self, purpose, system, user, prompt_name):
        self.prompts.append((purpose, user))
        receipt = {"purpose": purpose, "model": "scripted", "prompt": prompt_name, "mode": "scripted", "tokens": 0,
                   "latency_ms": 0.0}
        if purpose == "extract":
            return {"rows": self.rows}, receipt
        if purpose == "interpret":
            return dict(self.interpretation), receipt
        return {"answer": "scripted", "status": "answered", "values": [], "cites": []}, receipt

    def memory_lines(self):
        return "\n".join(u.split("\nMemory:\n", 1)[-1].rsplit("\n\nQuestion:", 1)[0]
                         for p, u in self.prompts if p == "answer")


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.sqlite"
        self.db = database(self.path)
        self.addCleanup(self.db.close)
        memory.initialize(self.db, "p", SCHEMA, BINARY)
        self.model = Scripted()

    def say(self, text, speaker, date, *rows):
        self.model.rows = list(rows)
        return dreamrag_pipeline.remember_message(self.db, "p", text, BINARY, None, speaker=speaker, said=date,
                                                  call=self.model)["message"]

    def ask(self, question, interpretation=OPEN, request=None):
        self.model.interpretation, self.model.prompts = interpretation, []
        record = dreamrag_pipeline.answer(self.db, "p", question, BINARY, None, call=self.model, request=request)
        return record, self.model.memory_lines()

    def source(self, uid):
        return {u["uid"]: u["source"] for u in dreamrag.utterances(self.db, "p")}[uid]

    def home(self):
        return self.say("I live in Quintenfeld.", "dana", "2026-09-01",
                        {"subject": "dana", "slot": "lives_in", "value": "Quintenfeld", "quote": "I live in Quintenfeld."})

    def everywhere(self, sentinel):
        """Every place the sentinel is stored: sqlite text columns, the raw file and WAL, the profile's files."""
        self.db.commit()
        found = []
        for (table,) in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for col in [c[1] for c in self.db.execute(f"PRAGMA table_info({table})")]:
                if self.db.execute(f'SELECT 1 FROM "{table}" WHERE CAST("{col}" AS TEXT) LIKE ? LIMIT 1',
                                   (f"%{sentinel}%",)).fetchone():
                    found.append(f"{table}.{col}")
        for raw in (self.path, Path(str(self.path) + "-wal")):
            if raw.exists() and sentinel.encode() in raw.read_bytes():
                found.append(raw.name)
        folder = self.path.parent / "memory" / "p"
        found += [f.name for f in folder.glob("*") if sentinel in f.read_text(errors="ignore")]
        return found

    # ---- PR-4 · forget by what the user sees ----
    def test_forget_accepts_the_uN_an_answer_cites_and_claim_ids(self):
        u1 = self.home()
        self.say("I like jazz.", "bob", "2026-09-02", {"subject": "bob", "slot": "likes", "value": "jazz", "quote": "I like jazz."})
        record, _ = self.ask("Where does Dana live?", {**OPEN, "kind": "fact", "person": "dana", "slot": "lives_in"})
        self.assertEqual(record["cites"], [u1])
        self.assertEqual(memory.forget(self.db, "p", u1, "moved away", BINARY)["source"], self.source(u1))
        claim = self.db.execute("SELECT id FROM memory_claims WHERE value='jazz'").fetchone()[0]
        self.assertEqual(memory.resolve_source(self.db, "p", claim), self.source("u2"))
        self.assertEqual(memory.resolve_source(self.db, "p", self.source("u2")), self.source("u2"))
        for bad in ("u9", "u0", "dana", "source_" + "0" * 32):
            with self.assertRaisesRegex(ValueError, "unknown memory source .*u1"):
                memory.resolve_source(self.db, "p", bad)

    def test_dry_run_lists_the_collateral_and_changes_nothing(self):
        u1 = self.say("I live in Basel and I like jazz.", "dana", "2026-09-01",
                      {"subject": "dana", "slot": "lives_in", "value": "Basel", "quote": "I live in Basel"},
                      {"subject": "dana", "slot": "likes", "value": "jazz", "quote": "I like jazz"})
        revision = memory.profile_row(self.db, "p", BINARY)["revision"]
        preview = memory.forget(self.db, "p", u1, "check", BINARY, dry_run=True)
        self.assertEqual(sorted(f["key"] for f in preview["would_forget"]["facts"]), ["likes", "lives_in"])
        self.assertTrue(preview["active"])
        self.assertEqual(memory.profile_row(self.db, "p", BINARY)["revision"], revision)

    # ---- PR-2 · purge ----
    def test_purge_removes_the_content_everywhere_and_keeps_the_numbering(self):
        u1 = self.home()
        self.say("My knee surgery is on Tuesday.", "dana", "2026-09-02",
                 {"subject": "dana", "slot": "health", "value": "knee surgery", "quote": "My knee surgery is on Tuesday."})
        u3 = self.say("I like jazz.", "bob", "2026-09-03",
                      {"subject": "bob", "slot": "likes", "value": "jazz", "quote": "I like jazz."})
        self.ask("Where does Dana live?", {**OPEN, "kind": "fact", "person": "dana", "slot": "lives_in"})  # a view snapshot
        self.assertTrue(self.everywhere("Quintenfeld"))
        soft = memory.forget(self.db, "p", u1, "soft first", BINARY)
        self.assertIn("audit data retained", soft["scope"])
        self.assertTrue(self.everywhere("Quintenfeld"))  # soft forget keeps the record
        receipt = memory.forget(self.db, "p", u1, "delete it", BINARY, purge=True)  # an already withdrawn one too
        self.assertEqual(receipt["purged"]["vectors_deleted"], 1)
        memory.forget(self.db, "p", "u2", "delete it", BINARY, purge=True)
        self.assertEqual(self.everywhere("Quintenfeld"), [])
        self.assertEqual(self.everywhere("knee surgery"), [])
        self.assertEqual(self.source(u3), memory.resolve_source(self.db, "p", "u3"))  # numbering stable
        self.assertIn("jazz", json.dumps(memory.project(self.db, memory.bind(self.db, "p", None, BINARY), BINARY)[0]))
        record, _ = self.ask("Where does Dana live?", {**OPEN, "kind": "fact", "person": "dana", "slot": "lives_in"})
        self.assertEqual(record["status"], "unknown")

    def test_purge_keeps_a_value_another_message_still_holds(self):
        self.say("I live in Basel.", "dana", "2026-09-01",
                 {"subject": "dana", "slot": "lives_in", "value": "Basel", "quote": "I live in Basel."})
        self.say("I live in Basel too.", "bob", "2026-09-02",
                 {"subject": "bob", "slot": "lives_in", "value": "Basel", "quote": "I live in Basel too."})
        memory.forget(self.db, "p", "u1", "delete", BINARY, purge=True)
        view = memory.project(self.db, memory.bind(self.db, "p", None, BINARY), BINARY)[0]
        self.assertEqual(view["people"]["bob"]["lives_in"], ["Basel"])
        self.assertNotIn("dana", {p for p, slots in view["people"].items() if slots.get("lives_in")})

    def test_start_over_with_purge(self):
        self.home()
        self.say("I like jazz.", "bob", "2026-09-02", {"subject": "bob", "slot": "likes", "value": "jazz", "quote": "I like jazz."})
        result = memory.forget_all(self.db, "p", "start over", BINARY, purge=True)
        self.assertEqual(result["purged"], 2)
        self.assertEqual(self.everywhere("Quintenfeld") + self.everywhere("I like jazz"), [])

    # ---- PR-3 · the forget request itself ----
    def test_the_forget_request_is_withdrawn_too(self):
        self.home()
        goal = "Forget that I live in Quintenfeld."
        self.db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?)", ("t9", goal, "", "", "", "", "{}", time.time()))
        self.db.commit()
        binding = memory.bind(self.db, "p", None, BINARY)
        memory.recall(self.db, "t9", "c1", binding, BINARY, record=True)  # the request becomes an utterance
        own = self.db.execute("SELECT active FROM memory_sources WHERE task='t9'").fetchone()
        self.assertEqual(own[0], 1)
        memory_actions.forget(self.db, {"id": "t9", "goal": goal}, binding,
                              {"about": "dana", "key": "lives_in", "value": "Quintenfeld", "quote": goal}, BINARY)
        self.assertEqual(self.db.execute("SELECT active FROM memory_sources WHERE task='t9'").fetchone()[0], 0)
        _, sent = self.ask("Quintenfeld?")
        self.assertNotIn("Quintenfeld", sent)

    # ---- PR-1 · sensitive sources ----
    def test_a_rejected_sensitive_statement_stays_hidden_for_unnamed_people(self):
        self.say("My knee surgery is on Tuesday.", "dana", "2026-09-01",
                 {"subject": "dana", "slot": "health", "value": "knee surgery", "quote": "My knee surgery is on Tuesday."})
        self.say("Dana was diagnosed with Brightlung syndrome.", "bob", "2026-09-02",
                 {"subject": "dana", "slot": "health", "value": "Brightlung", "quote": "Dana has Brightlung"})  # rejected
        memory.forget(self.db, "p", "u1", "private", BINARY)  # dana has no current health value any more
        _, sent = self.ask("Who was diagnosed with a syndrome?", request="Who was diagnosed with a syndrome?")
        self.assertNotIn("Brightlung", sent)
        _, sent = self.ask("What happened to Dana?", request="What happened to Dana?")
        self.assertIn("Brightlung", sent)  # the request names dana: she is in focus

    def test_a_first_name_two_people_share_focuses_neither(self):
        people = ["me", "anna_meier", "anna_schmidt", "lina"]
        self.assertEqual(dreamrag.mentioned("How is Anna?", people), [])
        self.assertEqual(dreamrag.mentioned("How is Anna Meier?", people), ["anna_meier"])
        self.assertEqual(dreamrag.mentioned("How is Lina?", people), ["lina"])
        self.assertEqual(dreamrag.mentioned("How am I?", people), ["me"])

    # ---- PR-5 · the service checks write permission ----
    def test_forget_and_reset_need_memory_write_permission(self):
        service = object.__new__(Service)
        service.principals = {"guest": {"memories": ["p"], "allow_memory_write": False}}
        with self.assertRaises(PermissionError):
            service.memory_forget("guest", "p", {"source": "u1", "reason": "x"})
        with self.assertRaises(PermissionError):
            service.memory_reset("guest", "p", {"reason": "x"})

    # ---- RO-3 · settings survive init and rule edits ----
    def test_profile_settings_survive_init_and_rule_edits(self):
        memory.initialize(self.db, "s", {"kind": "dreamrag", "people": ["alice"], "keys": {"lives_in": "single"},
                                         "fallback": "contextual", "embedder": "hash", "forgetting_days": 60,
                                         "procedures": ["renew_permit"]}, BINARY)
        stored = json.loads(memory.profile_row(self.db, "s", BINARY)["schema_json"])
        settings = {k: stored.get(k) for k in ("fallback", "embedder", "forgetting_days", "procedures")}
        self.assertEqual(settings, {"fallback": "contextual", "embedder": "hash", "forgetting_days": 60,
                                    "procedures": ["renew_permit"]})
        edited = memory_rules.with_block(stored, "home", {"home": "where alice lives"},
                                         "?X[home -> ?V] <- ?X[lives_in -> ?V].")
        self.assertEqual({k: edited.get(k) for k in settings}, settings)
        self.assertEqual({k: memory_rules.without_block(edited, "home").get(k) for k in settings}, settings)


if __name__ == "__main__":
    unittest.main()
