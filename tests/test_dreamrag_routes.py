"""Stream 2: the count and history routes of the DreamRAG answer core (audit_reports/stream2-plan.md, sections 1 a)-c),
3, 4 and 9 "Revision 2"). The tests drive the public API (answer_question over a memory session and a router session)
with the interpretation supplied directly, so no test calls a model: the `call` passed to the core raises
AssertionError, which proves "no answer model call". Run: .venv/Scripts/python.exe tests/test_dreamrag_routes.py

Assumptions common to all tests (the plan is the spec, these are the readings where it is silent):
- values holds the stored value of the row as the memory has it (livesIn rows here are stored in lowercase, as the
  generator does); worksAt comparisons fold the case.
- cites are the uids in numeric order (u9 before u10); for a run that spans several rows at least one row of the run
  is cited.
- the engine is the one of FRAMEX_BINARY, else .venv/bin/framex.exe, else .venv/bin/framex; PYTHONUTF8=1 is set for it.
"""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest

os.environ.setdefault("PYTHONUTF8", "1")  # the replay trap of plan section 1 (Windows encoding)

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "evaluation/dreamrag"
sys.path[:0] = [str(ROOT / "src"), str(BENCH)]

import datamemory  # noqa: E402
import dataset  # noqa: E402
import dream  # noqa: E402

from framex.tools import decode  # noqa: E402
from framex_agents import dreamrag, dreamrag_retrieval as retrieval  # noqa: E402
from framex_agents import dreamrag_pipeline as core  # noqa: E402


def find_binary():
    if os.environ.get("FRAMEX_BINARY"):
        return os.environ["FRAMEX_BINARY"]
    for name in ("framex.exe", "framex"):
        if (ROOT / ".venv/bin" / name).exists():
            return str(ROOT / ".venv/bin" / name)
    return str(ROOT / ".venv/bin/framex")


BINARY = find_binary()
TODAY = "2026-11-16"
DERIVED = {"giftIdea", "reminder"}
PEOPLE = ["alice", "bob", "carol", "dana"]
UNKNOWN_TEXT = "The memory does not say."


# ---- no model call ---------------------------------------------------------------------------------------------
def no_call(*args, **kwargs):
    raise AssertionError("the answer model was called")


def allow_call(*args, **kwargs):
    """Only for questions that fall through to search: the stub 'model' says unknown."""
    return {"status": "unknown", "answer": "x", "values": [], "cites": []}, {"error": None}


def empty_search(text):
    return [], {}, 0.0


# ---- synthetic conversations ---------------------------------------------------------------------------------------
def day(n):
    return (dt.date(2026, 1, 1) + dt.timedelta(days=n)).isoformat()


def row(subject, slot, value, quote):
    return {"subject": subject, "slot": slot, "value": value, "quote": quote}


class Talk:
    """A list of utterances with gold rows, in the format of conversation.jsonl; uids follow the order of the calls."""

    def __init__(self):
        self.items = []

    def say(self, speaker, date, text, *rows):
        uid = f"u{len(self.items) + 1}"
        self.items.append({"uid": uid, "date": date, "speaker": speaker, "text": text, "gold_rows": list(rows), "tags": []})
        return uid

    def like(self, person, date, text, item):
        return self.say(person, date, text, row(person, "likes", item, text.rstrip(".")))

    def moved(self, person, date, city):
        name = dataset.PLACES[city.lower()]
        return self.say(person, date, f"I moved to {name} last week.", row(person, "livesIn", city, f"moved to {name}"))

    def lives(self, person, date, city):
        name = dataset.PLACES[city.lower()]
        return self.say(person, date, f"I live in {name}.", row(person, "livesIn", city, f"live in {name}"))

    def report(self, by, about, date, city):
        text = f"{about.capitalize()} lives in {dataset.PLACES[city]} now."
        return self.say(by, date, text, row(about, "livesIn", city, text.rstrip(".")))

    def works(self, person, date, employer, text=None):
        text = text or f"I work at {employer}."
        return self.say(person, date, text, row(person, "worksAt", employer, text.rstrip(".").split("I just ")[-1]))

    def filler(self, n, date):
        for _ in range(n):
            self.say("alice", date, "Ok, noted.")


def folder_of(utterances, root):
    folder = Path(root)
    (folder / "conversation.jsonl").write_text("".join(json.dumps(u) + "\n" for u in utterances), encoding="utf-8")
    (folder / "questions.jsonl").write_text("", encoding="utf-8")
    (folder / "meta.json").write_text(json.dumps({"today": TODAY}), encoding="utf-8")
    (folder / "vocabulary.fx").write_text(dataset.vocabulary(PEOPLE), encoding="utf-8")
    return folder


class Env:
    """A memory session and a router session over synthetic utterances (or a dataset folder), and ask()."""

    def __init__(self, utterances=None, *, folder=None, dream_it=False, forget=(), fallback="strict", episodic=True,
                 extra_rules="", max_matches=None):
        self.utterances, self.folder, self.dream_it, self.forget = utterances, folder, dream_it, forget
        self.fallback, self.episodic, self.extra_rules, self.max_matches = fallback, episodic, extra_rules, max_matches
        self.tmp = tempfile.TemporaryDirectory()

    def __enter__(self):
        tmp = Path(self.tmp.name)
        folder = self.folder or folder_of(self.utterances, tmp)
        utterances, _, _ = datamemory.load_dataset(folder)
        extra = []
        if self.extra_rules:
            (tmp / "extra.fx").write_text(self.extra_rules, encoding="utf-8")
            extra = [tmp / "extra.fx"]
        rules = datamemory.default_rules(extra=extra)
        rows = datamemory.extraction(utterances, "gold")
        stored = None
        if self.dream_it:
            stored = dream.load_or_build(folder, rows, binary=BINARY, rule_files=rules, cache=False,
                                         max_matches=self.max_matches, forget=self.forget)
            assert stored["archived"], "the scenario must archive something"
        self.memory = datamemory.Memory(folder, rows, binary=BINARY, rules=rules, dream=stored, forget=self.forget,
                                        max_matches=self.max_matches).open()
        self.mem = core.Timed(self.memory.client)
        self.router = core.Timed(core.open_router(BINARY, self.mem, fallback=self.fallback, episodic=self.episodic,
                                                  client=datamemory.EngineClient))
        return self

    def __exit__(self, *args):
        self.router.client.close()
        self.memory.close()
        self.tmp.cleanup()

    def ask(self, kind, person, slot, value="", *, text="Question?", call=no_call, search=None, procedure="", **extra):
        it = {"kind": kind, "person": person, "slot": slot, "value": value, "procedure": procedure}
        return core.answer_question(self.mem, self.router, text, it, call, today=TODAY, derived=DERIVED, search=search,
                                    qid="q1", record=None, cite_always=True, **extra)


def cities_in(text):
    return {key for key, name in dataset.PLACES.items() if re.search(rf"\b{name}\b", text, re.IGNORECASE)}


class RecordMixin:
    def assertUnknown(self, record, route="count"):
        self.assertEqual((record["route"], record["status"], record["outcome"]), (route, "unknown", "unknown"), record)
        self.assertEqual(record["model_calls"], [])


# ---- count ---------------------------------------------------------------------------------------------------------
class CountTests(RecordMixin, unittest.TestCase):
    def test_repeats_and_paraphrases_are_counted(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        t.like("carol", day(2), "I really enjoy opera.", "opera")
        t.like("dana", day(3), "I like opera.", "opera")  # another person
        t.like("carol", day(4), "I like tea.", "tea")  # another value
        t.like("carol", day(5), "Opera is still my favourite.", "opera")
        with Env(t.items) as env:
            record = env.ask("count", "carol", "likes", "opera", text="How many times has Carol said they like opera?")
        self.assertEqual((record["route"], record["outcome"], record["status"]), ("count", "answered", "answered"))
        self.assertEqual(record["values"], ["3"])
        self.assertEqual(record["cites"], ["u1", "u2", "u5"])  # the counted uids, numeric order
        self.assertIn("3", record["answer"])
        self.assertEqual(record["model_calls"], [])
        self.assertEqual(record["citation"], "accepted")  # cited = shown (plan 3.3)

    def test_spelling_is_folded(self):
        t = Talk()
        t.like("carol", day(1), "I like Opera.", "Opera")
        t.like("carol", day(2), "I like opera.", "opera")
        t.lives("alice", day(3), "zurich")
        t.say("alice", day(4), "I live in Zürich.", row("alice", "livesIn", "Zürich", "live in Zürich"))
        with Env(t.items) as env:
            for spelled in ("opera", "Opera", "OPERA"):
                self.assertEqual(env.ask("count", "carol", "likes", spelled)["values"], ["2"], spelled)
            self.assertEqual(env.ask("count", "alice", "livesIn", "zurich")["values"], ["2"])
            self.assertEqual(env.ask("count", "alice", "livesIn", "Zürich")["values"], ["2"])

    def test_twelve_repeats_are_all_counted_while_search_keeps_eight_lines(self):
        t = Talk()
        for n in range(12):
            t.like("carol", day(n), "I like opera.", "opera")
        t.like("carol", day(20), "I like tea.", "tea")
        with Env(t.items) as env:
            record = env.ask("count", "carol", "likes", "opera")
        self.assertEqual(record["values"], ["12"])
        self.assertEqual(record["cites"], [f"u{n}" for n in range(1, 13)])  # u9 before u10: numeric, not alphabetical
        # control: the retrieval pipeline keeps at most 8 lines (mmr pick), so counting by search could not reach 12
        passages = {u["uid"]: retrieval.passage(u["date"], u["speaker"], u["text"]) for u in t.items}
        picked = retrieval.retrieve("How many times has Carol said they like opera?", passages)
        self.assertLessEqual(len(picked), 8)
        self.assertLess(len(picked), 12)

    def test_unknown_person_falls_through_instead_of_counting(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        for episodic, route in ((True, "search"), (False, "none")):
            with self.subTest(episodic=episodic), Env(t.items, episodic=episodic) as env:
                record = env.ask("count", "zed", "likes", "opera", call=allow_call, search=empty_search)
                self.assertEqual(record["route"], route, record)

    def test_unknown_slot_falls_through_instead_of_counting(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        for episodic, route in ((True, "search"), (False, "none")):
            with self.subTest(episodic=episodic), Env(t.items, episodic=episodic) as env:
                record = env.ask("count", "carol", "hobby", "opera", call=allow_call, search=empty_search)
                self.assertEqual(record["route"], route, record)

    def test_known_person_and_slot_without_a_value_is_unknown(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        with Env(t.items) as env:
            record = env.ask("count", "carol", "likes", "")
        self.assertUnknown(record)
        self.assertEqual((record["values"], record["cites"]), ([], []))

    def test_count_zero_is_unknown_and_never_says_zero(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        for fallback in ("strict", "contextual"):  # no "fallback" outcome for count (plan 9.5)
            with self.subTest(fallback=fallback), Env(t.items, fallback=fallback) as env:
                record = env.ask("count", "carol", "likes", "sushi")
                self.assertUnknown(record)
                self.assertEqual((record["values"], record["cites"]), ([], []))
                self.assertIsNone(re.search(r"\b0\b", record["answer"]), record["answer"])

    def test_a_statement_about_the_person_by_someone_else_is_not_counted(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        t.say("bob", day(2), "Carol likes opera.", row("carol", "likes", "opera", "Carol likes opera"))
        t.like("carol", day(3), "I love opera.", "opera")
        with Env(t.items) as env:
            record = env.ask("count", "carol", "likes", "opera")
        self.assertEqual(record["values"], ["2"])
        self.assertEqual(record["cites"], ["u1", "u3"])

    def test_a_forgotten_source_is_excluded(self):
        t = Talk()
        for n in range(3):
            t.like("carol", day(n), "I like opera.", "opera")
        with Env(t.items, forget=["u2"]) as env:
            record = env.ask("count", "carol", "likes", "opera")
        self.assertEqual(record["values"], ["2"])
        self.assertEqual(record["cites"], ["u1", "u3"])

    def test_archived_statements_are_still_counted_after_a_dream(self):
        # worksAt is a one-value slot: the earlier Migros statements are outdated and leave the active memory
        t = Talk()
        t.works("bob", day(1), "Migros")
        t.works("bob", day(2), "Migros")
        t.works("bob", day(3), "Coop", "I just joined Coop.")
        t.filler(50, day(10))  # a dream needs 50 new messages
        for dream_it in (False, True):
            with self.subTest(dream=dream_it), Env(t.items, dream_it=dream_it) as env:
                record = env.ask("count", "bob", "worksAt", "Migros")
                self.assertEqual((record["route"], record["status"], record["values"], record["cites"]),
                                 ("count", "answered", ["2"], ["u1", "u2"]), record)
                self.assertEqual(env.ask("count", "bob", "worksAt", "Coop")["values"], ["1"])

    def test_worksat_count_wording_does_not_say_likes(self):
        t = Talk()
        t.works("bob", day(1), "Migros")
        with Env(t.items) as env:
            record = env.ask("count", "bob", "worksAt", "Migros")
        self.assertEqual(record["values"], ["1"])
        self.assertNotIn("likes", record["answer"].lower())
        self.assertIn("migros", record["answer"].lower())

    def test_a_derived_slot_with_a_known_person_is_unknown_not_search(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        with Env(t.items) as env:  # call and search are not given: any fall-through would fail
            record = env.ask("count", "carol", "giftIdea", "opera")
        self.assertUnknown(record)


# ---- history -------------------------------------------------------------------------------------------------------
class HistoryTests(RecordMixin, unittest.TestCase):
    def three_moves(self):
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.moved("alice", day(2), "biel")
        t.moved("alice", day(3), "baden")
        return t

    def test_predecessor_of_the_named_value(self):
        with Env(self.three_moves().items) as env:
            record = env.ask("history", "alice", "livesIn", "baden", text="Where did Alice live before moving to Baden?")
            self.assertEqual((record["route"], record["outcome"], record["status"]), ("history", "answered", "answered"))
            self.assertEqual(record["values"], ["biel"])
            self.assertEqual(record["cites"], ["u2", "u3"])  # predecessor and target run
            self.assertEqual(record["model_calls"], [])
            self.assertEqual(env.ask("history", "alice", "livesIn", "biel")["values"], ["lucerne"])
            self.assertUnknown(env.ask("history", "alice", "livesIn", "lucerne"), "history")  # nothing before the first

    def test_no_value_named_gives_the_previous_city(self):
        with Env(self.three_moves().items) as env:
            record = env.ask("history", "alice", "livesIn", "")
        self.assertEqual((record["route"], record["status"], record["values"]), ("history", "answered", ["biel"]))
        self.assertEqual(record["cites"], ["u2", "u3"])

    def test_two_moves_to_the_same_city_use_the_latest_run(self):
        t = Talk()
        t.moved("alice", day(1), "biel")
        t.moved("alice", day(2), "lucerne")
        t.moved("alice", day(3), "zurich")
        t.moved("alice", day(4), "lucerne")
        with Env(t.items) as env:
            record = env.ask("history", "alice", "livesIn", "lucerne")
        self.assertEqual(record["values"], ["zurich"])  # the latest run's predecessor, not biel
        self.assertEqual(record["cites"], ["u3", "u4"])

    def test_consecutive_duplicates_are_collapsed(self):
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.lives("alice", day(2), "lucerne")  # the same city again: one run
        t.moved("alice", day(3), "biel")
        t.lives("alice", day(4), "biel")
        with Env(t.items) as env:
            record = env.ask("history", "alice", "livesIn", "biel")
            self.assertEqual((record["status"], record["values"]), ("answered", ["lucerne"]))
            self.assertTrue({"u1", "u2"} & set(record["cites"]), record["cites"])
            self.assertTrue({"u3", "u4"} & set(record["cites"]), record["cites"])
            self.assertUnknown(env.ask("history", "alice", "livesIn", "lucerne"), "history")  # nothing before it

    def test_third_party_restatements_of_the_same_city_are_collapsed(self):
        # carol has no statement of her own: all rows are used (plan 3.2), repeated restatements form one run
        t = Talk()
        t.report("bob", "carol", day(1), "lucerne")
        t.report("dana", "carol", day(2), "lucerne")
        t.report("bob", "carol", day(3), "biel")
        t.report("dana", "carol", day(4), "biel")
        with Env(t.items) as env:
            record = env.ask("history", "carol", "livesIn", "biel")
            self.assertEqual((record["status"], record["values"]), ("answered", ["lucerne"]))
            self.assertEqual(env.ask("history", "carol", "livesIn", "")["values"], ["lucerne"])

    def test_a_value_never_stated_and_a_single_city_are_unknown(self):
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.moved("bob", day(1), "zurich")
        t.moved("bob", day(2), "biel")
        with Env(t.items) as env:
            self.assertUnknown(env.ask("history", "bob", "livesIn", "baden"), "history")  # never lived there
            self.assertUnknown(env.ask("history", "alice", "livesIn", "lucerne"), "history")  # only one city ever
            self.assertUnknown(env.ask("history", "alice", "livesIn", ""), "history")

    def test_still_correct_after_a_dream(self):
        # earlier values are archived; the restatement by bob is the only live row of alice
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.moved("alice", day(2), "biel")
        t.moved("alice", day(3), "baden")
        t.report("bob", "alice", day(4), "baden")
        t.filler(50, day(10))
        for dream_it in (False, True):
            with self.subTest(dream=dream_it), Env(t.items, dream_it=dream_it) as env:
                record = env.ask("history", "alice", "livesIn", "baden")
                self.assertEqual((record["status"], record["values"]), ("answered", ["biel"]), record)
                self.assertTrue({"u2", "u3"} & set(record["cites"]), record["cites"])
                self.assertEqual(env.ask("history", "alice", "livesIn", "")["values"], ["biel"])
                self.assertEqual(env.ask("history", "alice", "livesIn", "biel")["values"], ["lucerne"])

    def test_a_forgotten_source_is_excluded(self):
        with Env(self.three_moves().items, forget=["u2"]) as env:
            record = env.ask("history", "alice", "livesIn", "baden")
        self.assertEqual(record["values"], ["lucerne"])  # biel was forgotten
        self.assertEqual(record["cites"], ["u1", "u3"])

    def test_own_statements_are_preferred_over_third_party_ones(self):
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.moved("alice", day(2), "biel")
        t.report("bob", "alice", day(3), "zurich")  # a wrong restatement after her own move
        with Env(t.items) as env:
            self.assertEqual(env.ask("history", "alice", "livesIn", "biel")["values"], ["lucerne"])
            record = env.ask("history", "alice", "livesIn", "")
        self.assertEqual(record["values"], ["lucerne"])  # never biel (zurich would make biel the previous city)

    def test_third_party_rows_are_the_fallback_when_the_person_said_nothing(self):
        t = Talk()
        t.report("bob", "carol", day(1), "lucerne")
        t.report("dana", "carol", day(2), "biel")
        with Env(t.items) as env:
            record = env.ask("history", "carol", "livesIn", "biel")
        self.assertEqual((record["status"], record["values"]), ("answered", ["lucerne"]))

    def test_the_answer_names_exactly_one_city(self):
        with Env(self.three_moves().items) as env:
            for value in ("baden", ""):
                record = env.ask("history", "alice", "livesIn", value)
                self.assertEqual(len(record["values"]), 1)
                self.assertEqual(cities_in(record["answer"]), {"biel"}, record["answer"])  # not lucerne, not baden

    def test_livesin_phrase(self):
        with Env(self.three_moves().items) as env:
            answer = env.ask("history", "alice", "livesIn", "baden")["answer"]
        # plan 9.4: "Before that, Alice lived in Biel (u3)."
        self.assertIn("Before that", answer)
        self.assertIn("Alice", answer)
        self.assertIn("lived in", answer)
        self.assertIn("Biel", answer)
        self.assertNotIn("likes", answer.lower())

    def test_worksat_history_names_only_the_predecessor(self):
        t = Talk()
        t.works("bob", day(1), "Migros")
        t.works("bob", day(2), "Coop", "I just joined Coop.")
        with Env(t.items) as env:
            record = env.ask("history", "bob", "worksAt", "Coop")
        self.assertEqual((record["status"], [v.lower() for v in record["values"]]), ("answered", ["migros"]))
        answer = record["answer"]
        self.assertIn("Before that", answer)
        self.assertIn("worked at", answer)
        self.assertIn("Migros", answer)
        self.assertNotIn("Coop", answer)  # the named value is not in the sentence
        self.assertNotIn("lived in", answer)
        self.assertNotIn("likes", answer.lower())
        self.assertEqual(record["cites"], ["u1", "u2"])

    def test_a_slot_outside_the_phrase_table_gets_generic_wording(self):
        extra = ('slot#pet:dr#Slot[dr#name -> "pet"; dr#functional -> true].\n'
                 'view#pet:dr#ViewSlot[dr#name -> "pet"].\n')
        t = Talk()
        t.say("alice", day(1), "I have a cat.", row("alice", "pet", "cat", "have a cat"))
        t.say("alice", day(2), "I now have a dog.", row("alice", "pet", "dog", "have a dog"))
        t.say("alice", day(3), "I now have a fish.", row("alice", "pet", "fish", "have a fish"))
        with Env(t.items, extra_rules=extra) as env:
            record = env.ask("history", "alice", "pet", "fish")
        self.assertEqual((record["route"], record["status"], record["values"]), ("history", "answered", ["dog"]), record)
        answer = record["answer"].lower()
        self.assertIn("dog", answer)
        self.assertNotIn("fish", answer)
        self.assertNotIn("likes", answer)
        self.assertNotIn("lived in", answer)
        self.assertEqual(record["cites"], ["u2", "u3"])

    def test_same_day_tie_in_the_target_group_is_a_conflict(self):
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.moved("alice", day(2), "biel")
        t.moved("alice", day(3), "baden")
        t.moved("alice", day(3), "aarau")  # two different own values on one date
        with Env(t.items) as env:
            record = env.ask("history", "alice", "livesIn", "baden")
        self.assertEqual((record["route"], record["status"], record["outcome"]), ("history", "conflict", "conflict"), record)
        self.assertEqual(record["model_calls"], [])

    def test_same_day_tie_in_the_predecessor_group_is_a_conflict(self):
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.moved("alice", day(2), "baden")
        t.moved("alice", day(2), "aarau")  # a tie right before the target
        t.moved("alice", day(3), "biel")
        with Env(t.items) as env:
            for value in ("biel", ""):  # named, and "the previous city"
                record = env.ask("history", "alice", "livesIn", value)
                self.assertEqual((record["status"], record["outcome"]), ("conflict", "conflict"), (value, record))

    def test_a_same_day_tie_that_is_not_adjacent_to_the_target_is_irrelevant(self):
        t = Talk()
        t.moved("alice", day(1), "lucerne")
        t.moved("alice", day(1), "zurich")  # an old tie, two groups before the target
        t.moved("alice", day(2), "biel")
        t.moved("alice", day(3), "baden")
        with Env(t.items) as env:
            record = env.ask("history", "alice", "livesIn", "baden")
        self.assertEqual((record["status"], record["values"]), ("answered", ["biel"]), record)

    @unittest.skip("Stream 1: skip non-authoritative / outranked rows through _is_evidence")
    def test_todo_stream1_a_rumour_never_becomes_the_previous_city(self):
        """Once dr#outranked exists, a rumour about a person with no statement of her own (so the self-said
        preference cannot hide it) must not become the previous city through the _is_evidence hook."""
        t = Talk()
        t.report("bob", "carol", day(1), "lucerne")
        t.report("dana", "carol", day(2), "zurich")  # an outranked rumour
        t.report("bob", "carol", day(3), "biel")
        with Env(t.items) as env:
            record = env.ask("history", "carol", "livesIn", "biel")
        self.assertEqual(record["values"], ["lucerne"])


# ---- the routing gate and the outcome rules --------------------------------------------------------------------------------
class RouterTests(unittest.TestCase):
    QUESTIONS = (
        'a:dr#Question[dr#kind -> "fact"; dr#personText -> "alice"; dr#slotText -> "livesIn"].\n'
        'b:dr#Question[dr#kind -> "fact"; dr#personText -> "nobody"; dr#slotText -> "livesIn"].\n'
        'c:dr#Question[dr#kind -> "procedure"; dr#procedureText -> "renew the parking permit"].\n'
        'd:dr#Question[dr#kind -> "history"; dr#personText -> "alice"; dr#slotText -> "livesIn"].\n'
        'a[dr#exactStatus -> "unknown"].\n')

    def routes(self, router, text):
        router.add(source=text)
        return {b["Q"]: decode(b["R"]) for b in router.query("?Q[dr#route -> ?R]")["bindings"]}

    def memory(self):
        folder = BENCH / "datasets" / "S"
        return datamemory.Memory(folder, datamemory.extraction(datamemory.load_dataset(folder)[0], "gold"), binary=BINARY)

    def test_the_existing_cases_with_history_now_routed_to_history(self):
        with self.memory() as memory:
            with core.open_router(BINARY, memory.client, fallback="contextual") as router:
                route = self.routes(router, self.QUESTIONS)
                self.assertEqual(route, {"a": "exact", "b": "search", "c": "steps", "d": "history"})
                self.assertEqual(router.query('a[dr#outcome -> "fallback"]')["status"], "true")  # exact unchanged

    def test_count_and_history_are_primary_only_for_a_known_person_and_a_known_slot(self):
        questions = (
            'e:dr#Question[dr#kind -> "count"; dr#personText -> "alice"; dr#slotText -> "likes"].\n'
            'f:dr#Question[dr#kind -> "count"; dr#personText -> "nobody"; dr#slotText -> "likes"].\n'
            'g:dr#Question[dr#kind -> "count"; dr#personText -> "alice"; dr#slotText -> "hobby"].\n'
            'h:dr#Question[dr#kind -> "history"; dr#personText -> "nobody"; dr#slotText -> "livesIn"].\n'
            'i:dr#Question[dr#kind -> "history"; dr#personText -> "alice"; dr#slotText -> "hobby"].\n'
            'k:dr#Question[dr#kind -> "count"; dr#personText -> "alice"; dr#slotText -> "giftIdea"].\n')  # a ViewSlot
        for fallback in ("strict", "contextual"):
            with self.memory() as memory:
                with core.open_router(BINARY, memory.client, fallback=fallback, episodic=True,
                                      client=datamemory.EngineClient) as router:
                    route = self.routes(router, self.QUESTIONS + questions)
                    self.assertEqual({q: route[q] for q in "dek"}, {"d": "history", "e": "count", "k": "count"}, fallback)
                    for q in "fghi":  # unknown person or unknown slot: nothing changes, hybrid searches
                        self.assertEqual(route.get(q), "search", (fallback, q))
        # rules strategy (episodic false): the gate is the same; the others have no route ("none" is the pipeline's word)
        with self.memory() as memory:
            with core.open_router(BINARY, memory.client, fallback="strict", episodic=False,
                                  client=datamemory.EngineClient) as router:
                route = self.routes(router, self.QUESTIONS + questions)
                self.assertEqual({q: route[q] for q in "dek"}, {"d": "history", "e": "count", "k": "count"})
                for q in "fghi":
                    self.assertIn(route.get(q), (None, "none"), q)

    def test_outcomes_of_count_and_history(self):
        # plan 9.5: found -> answered; incomplete, none -> unknown in every mode (no "fallback"); conflict -> conflict
        expected = {"found": "answered", "incomplete": "unknown", "none": "unknown", "conflict": "conflict"}
        for fallback in ("strict", "contextual"):
            with self.memory() as memory:
                with core.open_router(BINARY, memory.client, fallback=fallback, episodic=True,
                                      client=datamemory.EngineClient) as router:
                    ids, text = {}, ""
                    for kind in ("count", "history"):
                        for status in expected:
                            q = f"{kind}_{status}"
                            ids[q] = (status)
                            slot = "likes" if kind == "count" else "livesIn"  # history is routed for a one-value slot only
                            text += (f'{q}:dr#Question[dr#kind -> "{kind}"; dr#personText -> "alice"; dr#slotText -> "{slot}"].\n'
                                     f'{q}[dr#recallStatus -> "{status}"].\n')
                    router.add(source=text)
                    outcome = {}
                    for b in router.query("?Q[dr#outcome -> ?O]").get("bindings", []):
                        outcome.setdefault(b["Q"], set()).add(decode(b["O"]))
                    for q, status in ids.items():
                        self.assertEqual(outcome.get(q), {expected[status]}, (fallback, q))


# ---- sensitive slots ------------------------------------------------------------------------------------------------------
@contextlib.contextmanager
def sensitive_env(focus, contested=False):
    """A profile with the sensitive slot health (open people), journal and memory rules in one session; focus names
    the people the current request is about ("all" and [] are the other two cases of journal_source). health is a
    one-value slot: history is routed only for a one-value slot."""
    t = Talk()
    t.say("alice", day(1), "I had the flu.", row("alice", "health", "flu", "had the flu"))
    t.say("alice", day(2), "I still have the flu.", row("alice", "health", "flu", "still have the flu"))
    t.say("alice", day(3), "I get migraines.", row("alice", "health", "migraine", "get migraines"))
    t.say("alice", day(4), "I live in Zurich.", row("alice", "lives_in", "zurich", "live in Zurich"))
    t.say("alice", day(5), "I live in Zurich.", row("alice", "lives_in", "zurich", "live in Zurich"))
    t.say("bob", day(6), "I have asthma.", row("bob", "health", "asthma", "have asthma"))
    if contested:  # two people say different things about alice's health on the same day
        t.say("alice", day(8), "I have gout.", row("alice", "health", "gout", "have gout"))
        t.say("bob", day(8), "Alice has shingles.", row("alice", "health", "shingles", "has shingles"))
    rows = datamemory.extraction(t.items, "gold")
    spoken = [datamemory.message(u, n) for n, u in enumerate(t.items, 1)]
    claims = [c for u in t.items for c in datamemory.proposals(u, rows[u["uid"]])[0]]
    stored = dreamrag.schema(people="open", keys={"health": "single", "lives_in": "single"}, sensitive=["health"])
    text = (datamemory.MEMORY_RULES.read_text(encoding="utf-8") + "\n" + dreamrag.profile_source(stored) + "\n"
            + dreamrag.journal_source(claims, open_people=True, day=TODAY, focus=focus, spoken=spoken))
    client = datamemory.EngineClient(BINARY)
    mem = core.Timed(client)
    client.load(text)  # the router reads the people and slots of the memory when it opens
    router = core.Timed(core.open_router(BINARY, mem, fallback="strict", episodic=True, client=datamemory.EngineClient))
    try:

        def ask(kind, person, slot, value=""):
            it = {"kind": kind, "person": person, "slot": slot, "value": value, "procedure": ""}
            return core.answer_question(mem, router, "Question?", it, no_call, today=TODAY, derived=set(), search=None,
                                        qid="q1", record=None, cite_always=True, sensitive=("health",))
        yield ask
    finally:
        router.client.close()
        client.close()


class SensitiveSlotTests(RecordMixin, unittest.TestCase):
    def test_out_of_focus_person_gets_the_exact_routes_unknown(self):
        with sensitive_env(focus=["bob"]) as ask:  # the request is about bob, not alice
            for record in (ask("count", "alice", "health", "flu"), ask("history", "alice", "health", "migraine")):
                self.assertEqual((record["status"], record["answer"]), ("unknown", UNKNOWN_TEXT), record)
                self.assertEqual((record["values"], record["cites"]), ([], []))
            # a slot that is not sensitive is unaffected for the same out-of-focus person
            self.assertEqual(ask("count", "alice", "lives_in", "zurich")["values"], ["2"])

    def test_in_focus_person_gets_the_normal_answer(self):
        for focus in (["alice"], "all"):
            with self.subTest(focus=focus), sensitive_env(focus=focus) as ask:
                record = ask("count", "alice", "health", "flu")
                self.assertEqual((record["route"], record["status"], record["values"], record["cites"]),
                                 ("count", "answered", ["2"], ["u1", "u2"]), record)
                record = ask("history", "alice", "health", "migraine")
                self.assertEqual((record["status"], record["values"]), ("answered", ["flu"]), record)


class ConflictAnswerTests(RecordMixin, unittest.TestCase):
    """Follow-up UX-1: a conflict names each competing value with who said it, when, and in which message."""

    def test_the_conflict_answer_names_values_speakers_and_dates(self):
        t = Talk()
        t.lives("carol", day(1), "zurich")
        t.report("hanna", "carol", day(1), "bern")
        with Env(t.items) as env:
            record = env.ask("fact", "carol", "livesIn", call=no_call)
        self.assertEqual((record["route"], record["status"], record["outcome"]), ("exact", "conflict", "conflict"), record)
        for part in ("zurich (said by carol on 2026-01-02, u1)", "bern (said by hanna on 2026-01-02, u2)", "Which one is right?"):
            self.assertIn(part, record["answer"])
        self.assertEqual(record["sources"], ["u1", "u2"])
        self.assertEqual(record["values"], [])

    def test_a_contested_sensitive_slot_names_nothing_for_a_person_out_of_focus(self):
        with sensitive_env(focus=["bob"], contested=True) as ask:
            out = ask("fact", "alice", "health")
        self.assertEqual(out["status"], "conflict", out)
        for secret in ("gout", "shingles", "flu", "migraine"):
            self.assertNotIn(secret, out["answer"])
        with sensitive_env(focus=["alice"], contested=True) as ask:
            self.assertIn("gout", ask("fact", "alice", "health")["answer"])


# ---- the bundled datasets ------------------------------------------------------------------------------------------------
class DatasetRegressionTests(unittest.TestCase):
    """Every count and previous question of a bundled dataset, with the generator's structured question as the
    interpretation and gold extraction, is answered from the memory alone and equals the gold."""

    def check(self, size, dream_it, max_matches=None):
        folder = BENCH / "datasets" / size
        _, questions, _ = datamemory.load_dataset(folder)
        wanted = [q for q in questions if q["type"] in ("count", "previous")]
        self.assertTrue(wanted)
        with Env(folder=folder, dream_it=dream_it, max_matches=max_matches) as env:
            for q in wanted:
                st = q["structured"]
                record = env.ask(st["kind"], st["person"], st["slot"], st.get("value", ""), text=q["text"])
                expected = [str(q["gold"]["count"])] if q["type"] == "count" else [q["gold"]["value"]]
                with self.subTest(size=size, dream=dream_it, qid=q["qid"], type=q["type"]):
                    self.assertEqual(record["status"], "answered", record)
                    self.assertEqual(record["route"], "count" if q["type"] == "count" else "history")
                    self.assertEqual(record["values"], expected)
                    self.assertEqual(record["model_calls"], [])

    def test_dataset_S(self):
        self.check("S", False)
        self.check("S", True)

    def test_dataset_M(self):
        self.check("M", False)
        self.check("M", True)

    @unittest.skipUnless(os.environ.get("DREAMRAG_TEST_L"), "L is slow: set DREAMRAG_TEST_L=1 to run it")
    def test_dataset_L(self):
        self.check("L", False, max_matches=50_000_000)


class ReviewFollowUpTests(RecordMixin, unittest.TestCase):
    """Gaps a reviewer found after the first version: values in other scripts or punctuation, history on a slot with
    several values, forgetting together with a dream."""

    def test_values_in_other_scripts_and_punctuation_are_not_merged(self):
        t = Talk()
        t.like("carol", day(1), "I like Москва.", "Москва")
        t.like("carol", day(2), "I like Париж.", "Париж")
        t.like("carol", day(3), "I like !!!.", "!!!")
        t.like("carol", day(4), "I like Москва.", "Москва")
        with Env(t.items) as env:
            counts = {v: env.ask("count", "carol", "likes", v)["values"] for v in ("Москва", "Париж", "!!!", "???")}
            unknown = env.ask("count", "carol", "likes", "???")
        self.assertEqual({v: c for v, c in counts.items() if v != "???"}, {"Москва": ["2"], "Париж": ["1"], "!!!": ["1"]})
        self.assertUnknown(unknown)  # "???" was never said; it is not "!!!"

    def test_history_over_employers_in_other_scripts(self):
        t = Talk()
        for n, employer in enumerate(("Яндекс", "Сбер", "Озон")):
            t.works("bob", day(n + 1), employer)
        with Env(t.items) as env:
            self.assertEqual(env.ask("history", "bob", "worksAt", "Озон")["values"], ["Сбер"])
            self.assertEqual(env.ask("history", "bob", "worksAt", "Сбер")["values"], ["Яндекс"])

    def test_history_of_a_slot_with_several_values_falls_through_to_search(self):
        """"Before X" is ill-defined for likes: the gate sends the question to search (hybrid) or none (rules), as before."""
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        t.like("carol", day(2), "I like jazz.", "jazz")
        with Env(t.items) as env:
            record = env.ask("history", "carol", "likes", "jazz", call=allow_call, search=empty_search)
        self.assertEqual(record["route"], "search", record)
        with Env(t.items, episodic=False) as env:
            self.assertEqual(env.ask("history", "carol", "likes", "jazz")["route"], "none")
        t3 = Talk()
        t3.works("bob", day(1), "Migros")
        t3.works("bob", day(2), "Coop", "I just joined Coop.")
        with Env(t3.items) as env:
            self.assertEqual(env.ask("history", "bob", "worksAt", "Coop")["route"], "history")

    def test_a_forgotten_source_is_excluded_after_a_dream(self):
        t = Talk()
        t.works("bob", day(1), "Migros")
        t.works("bob", day(2), "Coop", "I just joined Coop.")
        t.works("bob", day(3), "Emmi", "I just joined Emmi.")
        t.filler(50, day(10))
        with Env(t.items, dream_it=True, forget=["u2"]) as env:
            self.assertEqual(env.ask("history", "bob", "worksAt", "Emmi")["values"], ["Migros"])  # Coop is gone
            self.assertUnknown(env.ask("count", "bob", "worksAt", "Coop"))

    def test_a_person_or_slot_that_is_not_an_identifier_is_not_looked_up(self):
        with Env(Talk().items or [{"uid": "u1", "date": day(1), "speaker": "alice", "text": "Ok.", "gold_rows": [], "tags": []}]) as env:
            record = env.ask("count", "Alice", "likes", "tea", search=empty_search, call=allow_call)
        self.assertNotEqual(record["route"], "count")  # the router needs a lowercase known person: search takes it


class StepsGateTests(RecordMixin, unittest.TestCase):
    """Follow-up MQ-4: a procedure with a gap in its numbering is not answered; the missing step is named."""

    NAME = "book a meeting room"

    def talk(self, positions):
        t = Talk()
        texts = {1: "open the room planner", 2: "pick a free slot", 3: "confirm with your badge number"}
        text = "To book a meeting room: " + ", then ".join(texts[k] for k in positions) + "."
        t.say("alice", day(1), text, *[{"kind": "step", "procedure": self.NAME, "position": k, "text": texts[k], "quote": texts[k]}
                                         for k in positions])
        return t

    def test_a_complete_procedure_is_answered(self):
        with Env(self.talk([1, 2, 3]).items) as env:
            record = env.ask("procedure", "", "", procedure=self.NAME)
        self.assertEqual((record["route"], record["status"], record["outcome"]), ("steps", "answered", "answered"), record)
        self.assertEqual(len(record["values"]), 3)

    def test_a_gap_is_named_not_skipped(self):
        with Env(self.talk([1, 3]).items) as env:
            record = env.ask("procedure", "", "", procedure=self.NAME)
        self.assertEqual((record["route"], record["status"], record["outcome"]), ("steps", "unknown", "unknown"), record)
        self.assertIn("step 2 is missing", record["answer"])
        self.assertEqual(record["values"], [])
        self.assertEqual(record["model_calls"], [])


# ---- Gemini audit findings 2-6 for the history and count routes ----------------------------------------------------------
class HistoryNothingFoundTests(RecordMixin, unittest.TestCase):
    """Finding 2: the answer of a history question with nothing found says what is missing, never "naming" an empty value."""

    def check_unknown(self, record, answer):
        self.assertEqual((record["route"], record["status"], record["outcome"]), ("history", "unknown", "unknown"), record)
        self.assertEqual((record["values"], record["cites"]), ([], []), record)
        self.assertEqual(record["answer"], answer)

    def test_no_value_and_no_rows_for_the_person_and_slot(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        t.works("alice", day(2), "Migros")
        with Env(t.items) as env:
            record = env.ask("history", "bob", "worksAt", "")  # bob never said anything about worksAt
        self.assertNotIn("naming", record["answer"])
        self.check_unknown(record, "The memory holds no employer history for Bob.")

    def test_a_named_value_that_was_never_stated(self):
        t = Talk()
        t.works("bob", day(1), "Migros")
        t.works("bob", day(2), "Coop", "I just joined Coop.")
        with Env(t.items) as env:
            record = env.ask("history", "bob", "worksAt", "Nowhere")
        self.assertNotIn(" by ", record["answer"])
        self.check_unknown(record, "The memory holds no statement for Bob naming Nowhere.")


class ArchivedGuardTests(RecordMixin, unittest.TestCase):
    """Finding 3: an archived row counts only while the message it came from is active (dr#active guard)."""

    def build(self):
        spoken = [
            {"source": "u0", "uid": "u0", "task": "u0", "source_text": "I work at ABB.", "source_order": 0, "active": True,
             "said": "2025-12-01", "speaker": "bob", "source_created": None},
            {"source": "u1", "uid": "u1", "task": "u1", "source_text": "I work at Migros.", "source_order": 1, "active": False,
             "said": "2026-01-01", "speaker": "bob", "source_created": None},
            {"source": "u2", "uid": "u2", "task": "u2", "source_text": "I just joined Coop.", "source_order": 2, "active": True,
             "said": "2026-02-01", "speaker": "bob", "source_created": None},
        ]
        claims = [{"id": "u2_1", "source": "u2", "about": "bob", "key": "worksAt", "value": "Coop", "quote": "joined Coop",
                   "quote_found": True}]
        journal = dreamrag.journal_source(claims, day=TODAY, spoken=spoken)
        archive = "\n".join([
            "world open.",
            'u0_1:dr#Archived[dr#archive -> "outdated"; dr#of -> u0; dr#about -> bob; dr#slot -> slot#worksAt; '
            'dr#value -> "ABB"; dr#validFrom -> "2025-12-01"; dr#saidBy -> bob; dr#superseded -> true].',
            'u1_1:dr#Archived[dr#archive -> "outdated"; dr#of -> u1; dr#about -> bob; dr#slot -> slot#worksAt; '
            'dr#value -> "Migros"; dr#validFrom -> "2026-01-01"; dr#saidBy -> bob; dr#superseded -> true].', ""])
        return (datamemory.MEMORY_RULES.read_text(encoding="utf-8") + "\n" + datamemory.PROFILE.read_text(encoding="utf-8")
                + "\n" + dataset.vocabulary(PEOPLE) + "\n" + journal + "\n" + archive)

    @contextlib.contextmanager
    def asking(self):
        client = datamemory.EngineClient(BINARY)
        mem = core.Timed(client)
        client.load(self.build())
        router = core.Timed(core.open_router(BINARY, mem, fallback="strict", episodic=True, client=datamemory.EngineClient))
        try:
            def ask(kind, value):
                it = {"kind": kind, "person": "bob", "slot": "worksAt", "value": value, "procedure": ""}
                return core.answer_question(mem, router, "Question?", it, no_call, today=TODAY, derived=set(), search=None,
                                            qid="q1", record=None, cite_always=True)
            yield ask
        finally:
            router.client.close()
            client.close()

    def test_an_archived_row_of_an_inactive_source_is_not_counted(self):
        with self.asking() as ask:
            self.assertUnknown(ask("count", "Migros"))  # u1 was forgotten
            record = ask("count", "ABB")
        self.assertEqual((record["status"], record["values"], record["cites"]), ("answered", ["1"], ["u0"]), record)

    def test_history_skips_the_archived_row_of_an_inactive_source(self):
        with self.asking() as ask:
            record = ask("history", "Coop")
        self.assertEqual((record["route"], record["status"], record["values"]), ("history", "answered", ["ABB"]), record)
        self.assertIn("u0", record["cites"])
        self.assertIn("u2", record["cites"])
        self.assertNotIn("u1", record["cites"])


class HistoryCapitalisationTests(RecordMixin, unittest.TestCase):
    """Finding 4: the earlier value is capitalised in the sentence only when it is all lowercase."""

    def test_a_mixed_case_value_keeps_its_case(self):
        t = Talk()
        t.works("bob", day(1), "eBay")
        t.works("bob", day(2), "Coop", "I just joined Coop.")
        with Env(t.items) as env:
            record = env.ask("history", "bob", "worksAt", "Coop")
        self.assertEqual((record["status"], record["values"]), ("answered", ["eBay"]), record)
        self.assertIn("eBay", record["answer"])
        self.assertNotIn("EBay", record["answer"])

    def test_an_all_lowercase_value_is_capitalised_in_the_sentence_only(self):
        t = Talk()
        t.lives("carol", day(1), "zurich")
        t.moved("carol", day(2), "biel")
        t.moved("carol", day(3), "bern")
        with Env(t.items) as env:
            record = env.ask("history", "carol", "livesIn", "bern")
        self.assertEqual((record["status"], record["values"]), ("answered", ["biel"]), record)
        self.assertIn("Biel", record["answer"])


class ProofTests(RecordMixin, unittest.TestCase):
    """Finding 5: the proof of a count lists the counted messages and carries a FrameX derivation, within a size cap."""

    def test_the_proof_lists_every_counted_uid_and_a_derivation(self):
        t = Talk()
        for n in range(12):
            t.like("carol", day(n), "I like opera.", "opera")
        with Env(t.items) as env:
            record = env.ask("count", "carol", "likes", "opera")
        self.assertEqual(record["values"], ["12"])
        proof = record["proof"]
        self.assertTrue(proof)
        # answer_question puts the router's own derivation first; our header line follows it and lists every counted uid
        header = next(line for line in proof.splitlines() if "said it in 12 message(s)" in line)
        for n in range(1, 13):
            self.assertRegex(header, rf"\bu{n}\b")
        self.assertIn(":dr#Memory", proof)

    def check_cap(self, n):
        t = Talk()
        for k in range(n):
            t.like("carol", day(k % 300), "I like opera.", "opera")
        with Env(t.items) as env:
            record = env.ask("count", "carol", "likes", "opera")
        self.assertEqual(record["values"], [str(n)])
        proof = record["proof"]
        self.assertLessEqual(len(proof), 8192)
        if "[proof truncated]" in proof:  # clipped: the marker is explicit and at the end
            self.assertTrue(proof.rstrip().endswith("[proof truncated]"), proof[-200:])

    def test_a_proof_over_300_statements_is_capped(self):
        self.check_cap(300)


class NonIdentifierSlotTests(RecordMixin, unittest.TestCase):
    """Finding 6: a slot or person that is not a FrameX identifier is never spliced into a query."""

    def test_recall_context_is_incomplete_for_non_identifiers(self):
        t = Talk()
        t.like("bob", day(1), "I like tea.", "tea")
        with Env(t.items) as env:
            for slot in ("has space", "Likes", "9lives", "a-b", ""):
                with self.subTest(slot=slot):
                    result = core._recall_context(env.mem, {"person": "bob", "slot": slot, "kind": "fact", "value": ""}, set(), ())
                    self.assertEqual(result[0], "incomplete", result)
            result = core._recall_context(env.mem, {"person": "bob", "slot": "likes", "kind": "fact", "value": ""}, set(), ())
            self.assertEqual(result[0], "ok", result)

    def test_count_of_a_non_identifier_slot_is_unknown_without_an_exception(self):
        t = Talk()
        t.like("bob", day(1), "I like tea.", "tea")
        with Env(t.items) as env:
            record = core.new_record("q")
            core._count(env.mem, env.router, "q1", {"kind": "count", "person": "bob", "slot": "has space", "value": "x",
                                                    "procedure": ""}, set(), record, ())
        self.assertEqual(record["status"], "unknown", record)
        self.assertTrue(record["answer"])
        self.assertEqual((record["values"], record["cites"]), ([], []), record)


class NoAnswerTests(RecordMixin, unittest.TestCase):
    """Follow-up MQ-7: a one-value slot with a different known value answers "No, <value> (uN)"; a slot with several
    values stays unknown (the `never` questions)."""

    def test_a_different_known_value_of_a_one_value_slot_is_a_no(self):
        t = Talk()
        t.lives("bob", day(1), "basel")
        with Env(t.items) as env:
            no = env.ask("fact", "bob", "livesIn", "bern")
            yes = env.ask("fact", "bob", "livesIn", "Basel")
            unknown = env.ask("fact", "carol", "livesIn", "bern")
        self.assertEqual((no["route"], no["status"], no["outcome"], no["values"], no["cites"]),
                         ("exact", "answered", "answered", ["no"], ["u1"]), no)
        self.assertIn("No, Bob's home: basel (u1), not bern", no["answer"])
        self.assertEqual((yes["status"], yes["values"]), ("answered", ["Basel"]), yes)  # a held value is unchanged
        self.assertEqual((unknown["status"], unknown["outcome"]), ("unknown", "unknown"), unknown)  # nothing known

    def test_a_slot_with_several_values_stays_unknown(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        with Env(t.items) as env:
            record = env.ask("fact", "carol", "likes", "tea")
        self.assertEqual((record["status"], record["outcome"]), ("unknown", "unknown"))  # the text is UX-2's


class DistinctUnknownTests(RecordMixin, unittest.TestCase):
    """Follow-up UX-2: unknown does not always read the same."""

    def test_the_unknowns_read_differently(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        t.lives("alice", day(2), "zurich")
        with Env(t.items) as env:
            never = env.ask("list", "bob", "likes")  # nothing said at all
            other = env.ask("fact", "carol", "likes", "tea")  # something else is known
            derived = env.ask("fact", "alice", "giftIdea")  # a derived slot without its ingredients
        self.assertEqual(never["answer"], UNKNOWN_TEXT)
        self.assertEqual(other["answer"], "The memory lists opera for Carol's likes, but not tea.")
        self.assertEqual(derived["answer"], "The memory cannot work out Alice's gift idea from what it knows.")
        for record in (never, other, derived):
            self.assertEqual((record["status"], record["outcome"]), ("unknown", "unknown"))

    def test_an_unsupported_question_and_a_procedure_without_steps(self):
        with Env([{"uid": "u1", "date": day(1), "speaker": "alice", "text": "Ok.", "gold_rows": [], "tags": []}],
                 episodic=False) as env:
            unsupported = env.ask("open", "alice", "", text="Does Alice have pets?")
            nothing = env.ask("procedure", "", "", procedure="book a meeting room")
        self.assertIn("do not cover this kind of question", unsupported["answer"])
        self.assertEqual(nothing["answer"], "The memory holds no steps for book a meeting room.")
        self.assertEqual(nothing["status"], "unknown")


class ReadableSlotNameTests(RecordMixin, unittest.TestCase):
    """Follow-up UX-3: answer texts say "home", not "livesIn" or "lives_in"; record["values"] is untouched."""

    def test_texts_use_readable_names_and_values_stay_raw(self):
        t = Talk()
        t.lives("bob", day(1), "basel")
        t.works("bob", day(2), "Migros")
        t.like("carol", day(3), "I like opera.", "opera")
        with Env(t.items) as env:
            home = env.ask("fact", "bob", "livesIn")
            job = env.ask("fact", "bob", "worksAt")
            likes = env.ask("list", "carol", "likes")
        self.assertEqual((home["answer"], home["values"]), ("Bob's home: basel (from the rules).", ["basel"]))
        self.assertEqual((job["answer"], job["values"]), ("Bob's employer: Migros (from the rules).", ["Migros"]))
        self.assertEqual((likes["answer"], likes["values"]), ("Carol's likes: opera (from the rules).", ["opera"]))
        for record in (home, job, likes):
            self.assertNotRegex(record["answer"], r"livesIn|worksAt|lives_in|works_at")

    def test_an_underscore_slot_gets_the_same_words_and_phrases(self):
        self.assertEqual((core._words("lives_in"), core._words("livesIn"), core._words("LIVES-IN")), ("home",) * 3)
        self.assertEqual(core._words("petName"), "pet name")
        self.assertEqual(core._words("pet_name"), "pet name")
        self.assertIn(core._key("works_at"), core.PHRASES)


class FirstPersonTests(RecordMixin, unittest.TestCase):
    """Follow-up RO-4: an interpreted person "I", "my" or "me" is the speaker, `me`, before routing."""

    ME = 'me:dr#Person[dr#name -> "me"].\n'

    def test_i_my_me_are_resolved_to_me(self):
        t = Talk()
        t.like("me", day(1), "I like opera.", "opera")
        t.like("me", day(2), "I really enjoy opera.", "opera")
        t.lives("me", day(3), "basel")
        with Env(t.items, extra_rules=self.ME) as env:
            for word in ("I", "i", "me", "my", "myself", "ich"):
                record = env.ask("count", word, "likes", "opera")
                self.assertEqual((record["route"], record["values"], record["resolved_person"]), ("count", ["2"], "me"), (word, record))
            home = env.ask("fact", "I", "livesIn")
        self.assertEqual((home["route"], home["values"]), ("exact", ["basel"]), home)
        self.assertEqual(home["interpretation"]["person"], "I")  # the record still shows what the model said

    def test_without_a_me_in_the_memory_nothing_changes(self):
        t = Talk()
        t.like("carol", day(1), "I like opera.", "opera")
        with Env(t.items) as env:
            record = env.ask("count", "I", "likes", "opera", call=allow_call, search=empty_search)
        self.assertEqual(record["route"], "search", record)  # an unknown person falls through, as before


if __name__ == "__main__":
    unittest.main()
