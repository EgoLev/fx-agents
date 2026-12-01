"""The DreamRAG benchmark (evaluation/dreamrag) on the agent's own memory rules: the generator is deterministic,
the rules decide routes and citations, dreaming changes no answer, and the bundled runs replay offline to their
recorded numbers. No test calls a model."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "evaluation/dreamrag"
sys.path[:0] = [str(ROOT / "src"), str(BENCH)]

import bench  # noqa: E402
import datamemory  # noqa: E402
import dataset  # noqa: E402
import dream  # noqa: E402
import grade  # noqa: E402
import pipeline  # noqa: E402
from framex.tools import decode  # noqa: E402

from framex_agents import dreamrag_pipeline as core  # noqa: E402

BINARY = str(ROOT / ".venv/bin/framex")
RULES = datamemory.default_rules()


def folder_with(utterances, people, today="2026-03-01"):
    folder = Path(tempfile.mkdtemp())
    (folder / "conversation.jsonl").write_text("".join(json.dumps(u) + "\n" for u in utterances))
    (folder / "questions.jsonl").write_text("")
    (folder / "meta.json").write_text(json.dumps({"today": today}))
    (folder / "vocabulary.fx").write_text(dataset.vocabulary(people))
    return folder


def session(text, binary=BINARY):
    client = datamemory.EngineClient(binary)
    client.load("".join(p.read_text() + "\n" for p in RULES) + text)
    return client


class DatasetTests(unittest.TestCase):
    def test_datasets_are_reproducible(self):
        for size in ("S", "M"):
            world, questions = dataset.generate(size)
            with tempfile.TemporaryDirectory() as out:
                meta = dataset.write(world, questions, out, size)
                self.assertEqual(meta, json.loads((BENCH / "datasets" / size / "meta.json").read_text()))
                self.assertEqual((Path(out) / "vocabulary.fx").read_text(),
                                 (BENCH / "datasets" / size / "vocabulary.fx").read_text())

    def test_gold_rows_quote_their_utterance_and_every_type_is_asked(self):
        for size in ("S", "M", "L"):
            utterances, _, meta = datamemory.load_dataset(BENCH / "datasets" / size)
            for u in utterances:
                for row in u["gold_rows"]:
                    self.assertIn(row["quote"], u["text"])
            self.assertEqual(set(meta["types"]), {"current", "rumour", "conflict", "list", "never", "previous", "count",
                                                  "free", "procedure", "gift"})

    def test_the_prompts_are_the_recorded_ones(self):
        """For the datasets' slots the agent's prompt texts are exactly those the calls were recorded with."""
        interpret = core.interpret_prompt(core.DATASET_SLOTS, list(dataset.PROCEDURES))
        self.assertIn('"slot": "livesIn" | "worksAt" | "birthday" | "likes" | "giftIdea" | ""', interpret)
        self.assertIn("renew the parking permit; book a meeting room", interpret)
        other = core.interpret_prompt(["lives_in", "likes"], ["renew_permit"])
        self.assertIn('"slot": "lives_in" | "likes" | ""', other)
        self.assertNotIn("giftIdea", other)


class RulesTests(unittest.TestCase):
    def run_rules(self, size, **settings):
        config = pipeline.Config(strategy="rules", interpret="gold", **settings)
        with pipeline.System(BENCH / "datasets" / size, config, binary=BINARY) as system:
            return {q["qid"]: (q, system.ask(q)) for q in system.questions}

    def test_rules_answer_what_the_schema_covers_and_abstain_elsewhere(self):
        # previous and count are answered by the history and count routes (Stream 2); they were "abstained" before
        expected = {"current": "correct", "list": "correct", "never": "correct", "procedure": "correct",
                    "gift": "correct", "conflict": "abstained", "previous": "correct", "count": "correct",
                    "free": "abstained", "rumour": "wrong"}
        for q, record in self.run_rules("S").values():
            self.assertEqual(grade.grade(q, record)[0], expected[q["type"]], (q, record))
            if record["status"] == "answered":
                self.assertTrue(record["cites"])
                self.assertEqual(record["citation"], "accepted")

    def test_an_improvement_is_a_rule_file_composed_after_the_memory_rules(self):
        extra = Path(tempfile.mkdtemp()) / "selfreport.fx"
        extra.write_text("?M[selfReport -> true] <- ?M:dr#Memory[dr#about -> ?X; dr#saidBy -> ?X].\n")
        results = self.run_rules("S", rules=[str(extra)])
        self.assertEqual({grade.grade(q, r)[0] for q, r in results.values() if q["type"] == "current"}, {"correct"})
        config = pipeline.Config(strategy="rules", interpret="gold", rules=[str(extra)])
        with pipeline.System(BENCH / "datasets" / "S", config, binary=BINARY) as system:
            self.assertTrue(system.memory.query("?M[selfReport -> true]")[0]["bindings"])

    def test_router_rules_decide_the_memory(self):
        with datamemory.Memory(BENCH / "datasets" / "S", datamemory.extraction(
                datamemory.load_dataset(BENCH / "datasets" / "S")[0], "gold"), binary=BINARY) as memory:
            with core.open_router(BINARY, memory.client, fallback="contextual") as router:
                router.add(source='a:dr#Question[dr#kind -> "fact"; dr#personText -> "alice"; dr#slotText -> "livesIn"].\n'
                                  'b:dr#Question[dr#kind -> "fact"; dr#personText -> "nobody"; dr#slotText -> "livesIn"].\n'
                                  'c:dr#Question[dr#kind -> "procedure"; dr#procedureText -> "renew the parking permit"].\n'
                                  'd:dr#Question[dr#kind -> "history"; dr#personText -> "alice"; dr#slotText -> "livesIn"].\n'
                                  'e:dr#Question[dr#kind -> "history"; dr#personText -> "nobody"; dr#slotText -> "livesIn"].\n'
                                  'f:dr#Question[dr#kind -> "count"; dr#personText -> "alice"; dr#slotText -> "likes"; dr#valueText -> "tea"].\n'
                                  'g:dr#Question[dr#kind -> "count"; dr#personText -> "alice"; dr#slotText -> "nothing"].\n'
                                  'a[dr#exactStatus -> "unknown"].\n')
                route = {b["Q"]: decode(b["R"]) for b in router.query("?Q[dr#route -> ?R]")["bindings"]}
                # Stream 2: history (d) used to be routed to search; history and count have their own routes for a
                # known person and slot, and an unknown person (e) or slot (g) still falls through to search
                self.assertEqual(route, {"a": "exact", "b": "search", "c": "steps", "d": "history", "e": "search",
                                         "f": "count", "g": "search"})
                # contextual mode: an unknown exact answer falls back to search
                self.assertEqual(router.query('a[dr#outcome -> "fallback"]')["status"], "true")
                router.add(source='x:dr#Answer[dr#cites -> "u1"; dr#cites -> "u9"; dr#shown -> "u1"].\n'
                                  'y:dr#Answer[dr#cites -> "u1"; dr#shown -> "u1"].\nz:dr#Answer.\n')
                verdict = {b["A"]: decode(b["C"]) for b in router.query("?A[dr#citation -> ?C]")["bindings"]}
                self.assertEqual(verdict, {"x": "rejected", "y": "accepted", "z": "none"})

    def test_procedure_versions_and_gaps(self):
        utterances = [
            {"uid": "u1", "date": "2026-01-01", "speaker": "alice", "text": "To book a meeting room: first open the room planner, then pick a free slot."},
            {"uid": "u2", "date": "2026-02-01", "speaker": "bob", "text": "Update on how to book a meeting room: first ask the front desk, then confirm by email."}]
        rows = {"u1": [{"kind": "step", "procedure": "book a meeting room", "position": 1, "text": "open the room planner", "quote": "open the room planner"},
                       {"kind": "step", "procedure": "book a meeting room", "position": 2, "text": "pick a free slot", "quote": "pick a free slot"}],
                "u2": [{"kind": "step", "procedure": "book a meeting room", "position": 1, "text": "ask the front desk", "quote": "ask the front desk"},
                       {"kind": "step", "procedure": "book a meeting room", "position": 3, "text": "confirm by email", "quote": "confirm by email"},
                       {"kind": "step", "procedure": "fly to the moon", "position": 1, "text": "x", "quote": "first"}]}
        with datamemory.Memory(folder_with(utterances, ["alice", "bob"]), rows, binary=BINARY) as memory:
            found = memory.query('?R:dr#Procedure[dr#name -> "book a meeting room"] AND ?R[dr#currentStep -> ?S] AND '
                                 '?S[dr#stepNo -> ?K; dr#stepText -> ?T]')[0]["bindings"]
            self.assertEqual(sorted((int(b["K"]), decode(b["T"])) for b in found), [(1, "ask the front desk"), (3, "confirm by email")])
            self.assertTrue(memory.query('?R:dr#Procedure[dr#name -> "book a meeting room"] AND ?R[dr#missingStep -> 2]')[0]["bindings"])
            self.assertEqual(memory.query('u2_s3[dr#rejected -> "procedure not in the memory profile"]')[0]["status"], "true")

    def test_grading(self):
        q = lambda t, g: {"type": t, "gold": g}  # noqa: E731
        self.assertEqual(grade.grade(q("current", {"value": "zurich"}), {"status": "answered", "values": ["Zürich"]})[0], "correct")
        self.assertEqual(grade.grade(q("current", {"value": "zurich"}), {"status": "unknown", "values": []})[0], "abstained")
        self.assertEqual(grade.grade(q("never", {"status": "unknown"}), {"status": "answered", "values": ["no"]})[0], "wrong")
        self.assertEqual(grade.grade(q("count", {"count": 3}), {"status": "answered", "values": ["3"]})[0], "correct")
        self.assertEqual(grade.grade(q("procedure", {"steps": ["form P2", "40 francs"]}),
                                     {"status": "answered", "values": ["pay 40 francs", "fill in form P2"]})[0], "wrong")
        self.assertEqual(grade.grade(q("gift", {"values": ["tea", "jazz"]}), {"status": "answered", "answer": "A jazz record"})[0], "correct")


class DreamTests(unittest.TestCase):
    """Dreaming: the rules decide when to dream, what leaves the active memory and which proposed episodes become
    memory; a dream changes no answer the memory gives."""

    def test_a_rule_decides_when_to_dream(self):
        client = session("")
        try:
            for new, quiet, due in ((49, 480, False), (50, 480, True), (50, 30, False)):
                client.request("add", source=f"dr#night[dr#newUtterances -> {new}; dr#quietMinutes -> {quiet}].\n", file="n")
                self.assertEqual(client.query("dr#night[dr#dreamDue -> true]")["status"] == "true", due, (new, quiet))
                client.retract_source("n")
        finally:
            client.close()

    def snapshot(self, memory, people, uids):
        out = {}
        for p in people:
            for slot in ("livesIn", "worksAt", "birthday", "likes", "giftIdea", "reminder"):
                out[f"{p}.{slot}"] = memory.values(p, slot)[:2]
            out[f"{p}.clarify"] = sorted(str(decode(b["S"])) for b in memory.query(
                f"{p}[dr#needsClarification -> ?S]")[0].get("bindings", []))
        for name in dataset.PROCEDURES:
            out[name] = sorted((decode(b["K"]), decode(b["T"])) for b in memory.query(
                f'?R:dr#Procedure[dr#name -> "{name}"] AND ?R[dr#currentStep -> ?S] AND ?S[dr#stepNo -> ?K; dr#stepText -> ?T]')[0].get("bindings", []))
        out["labels"] = core.label_lines(memory.client, uids)
        return out

    def test_dreaming_changes_no_answer_of_the_memory(self):
        """Views, clarifications, reminders, gift ideas, procedures and the rules' labels on every line are the same
        with and without dreaming, on S."""
        folder = BENCH / "datasets" / "S"
        utterances, _, _ = datamemory.load_dataset(folder)
        rows = datamemory.extraction(utterances, "gold")
        people = [line.split(":")[0] for line in (folder / "vocabulary.fx").read_text().splitlines() if ":dr#Person" in line]
        stored = dream.load_or_build(folder, rows, binary=BINARY, rule_files=RULES, cache=False)
        self.assertTrue(stored["nights"])
        self.assertTrue(stored["archived"])
        uids = [u["uid"] for u in utterances]
        snaps = []
        for store in (None, stored):
            with datamemory.Memory(folder, rows, binary=BINARY, dream=store) as memory:
                snaps.append(self.snapshot(memory, people, uids))
        self.assertEqual(snaps[0], snaps[1])

    def test_the_archive_keeps_what_left_the_active_memory(self):
        """Outdated memories leave the active memory and keep person, slot, value and date (?M:dr#Archived)."""
        folder = BENCH / "datasets" / "M"
        utterances, questions, _ = datamemory.load_dataset(folder)
        rows = datamemory.extraction(utterances, "gold")
        stored = dream.load_or_build(folder, rows, binary=BINARY, rule_files=RULES, cache=False)
        with datamemory.Memory(folder, rows, binary=BINARY, dream=stored) as memory:
            for q in [q for q in questions if q["type"] == "previous"]:
                person, before = q["structured"]["person"], q["gold"]["value"]
                answer, _ = memory.query(f'?M[dr#about -> {person}; dr#slot -> slot#livesIn; dr#value -> "{before}"; '
                                         f'dr#validFrom -> ?T] AND (?M:dr#Archived OR ?M:dr#Memory)')
                self.assertTrue(answer.get("bindings"), (person, before))

    def test_episode_proposals_need_a_quote_a_detail_in_it_and_the_speaker(self):
        facts = """
alice:dr#Person[dr#name -> "alice"]. bob:dr#Person[dr#name -> "bob"].
u1:dr#Utterance[dr#text -> "I'm planning a trip to Lisbon in May."; dr#speaker -> alice; dr#saidAt -> "2026-03-01"; dr#active -> true].
ok:dr#EpisodeProposal[dr#of -> u1; dr#subjectText -> "alice"; dr#topicText -> "trip"; dr#detailText -> "Lisbon in May";
    dr#quote -> "a trip to Lisbon in May"; dr#quoteFound -> true].
noquote:dr#EpisodeProposal[dr#of -> u1; dr#subjectText -> "alice"; dr#topicText -> "trip"; dr#detailText -> "Lisbon";
    dr#quote -> "a journey to Lisbon"; dr#quoteFound -> false].
nodetail:dr#EpisodeProposal[dr#of -> u1; dr#subjectText -> "alice"; dr#topicText -> "trip"; dr#detailText -> "Oslo";
    dr#quote -> "a trip to Lisbon in May"; dr#quoteFound -> true].
other:dr#EpisodeProposal[dr#of -> u1; dr#subjectText -> "bob"; dr#topicText -> "trip"; dr#detailText -> "Lisbon";
    dr#quote -> "a trip to Lisbon in May"; dr#quoteFound -> true].
"""
        client = session(facts)
        try:
            self.assertEqual(client.query("ok:dr#Episode[dr#about -> alice]")["status"], "true")
            for name, reason in (("noquote", "quote not found in the message"), ("nodetail", "detail not in the quote"),
                                 ("other", "not the speaker's own story")):
                self.assertNotEqual(client.query(f"{name}:dr#Episode")["status"], "true", name)
                self.assertEqual(client.query(f"{name}[dr#rejected -> {json.dumps(reason)}]")["status"], "true", name)
                self.assertEqual(client.query(f'{name}[dr#archive -> "rejected"]')["status"], "true", name)
        finally:
            client.close()

    def test_a_contradiction_stays_active_until_it_is_settled(self):
        facts = """
alice:dr#Person[dr#name -> "alice"]. bob:dr#Person[dr#name -> "bob"].
u1:dr#Utterance[dr#speaker -> alice; dr#saidAt -> "2026-03-01"; dr#active -> true].
u2:dr#Utterance[dr#speaker -> bob; dr#saidAt -> "2026-03-01"; dr#active -> true].
p1:dr#Proposal[dr#of -> u1; dr#subjectText -> "alice"; dr#slotText -> "livesIn"; dr#valueText -> "zurich"; dr#quote -> "Zurich"; dr#quoteFound -> true].
p2:dr#Proposal[dr#of -> u2; dr#subjectText -> "alice"; dr#slotText -> "livesIn"; dr#valueText -> "bern"; dr#quote -> "Bern"; dr#quoteFound -> true].
"""
        client = session(facts)
        try:
            self.assertEqual(client.query("alice[dr#needsClarification -> slot#livesIn]")["status"], "true")
            self.assertEqual(client.query("?P[dr#archive -> ?A]").get("bindings", []), [])
        finally:
            client.close()


class ReplayTests(unittest.TestCase):
    ROUTED = ("hybrid", "rules")  # the strategies whose questions the router (and so Stream 2's routes) decides
    CHANGED = ("count", "previous")  # answered by the count and history routes since Stream 2

    def test_bundled_runs_replay_to_their_recorded_numbers(self):
        """Every bundled run on S replays offline (no network). The baselines that never use the router keep their
        grades and costs exactly. Hybrid and rules keep the grades of the 8 unchanged question types, cost no more,
        and answer count and previous from the rules (Stream 2) whenever the recorded interpretation is the gold one."""
        runs = sorted((BENCH / "runs").glob("S_*.json"))
        self.assertTrue(runs, "no bundled runs")
        questions = {q["qid"]: q for q in datamemory.load_dataset(BENCH / "datasets" / "S")[1]}
        asserted = 0  # count/previous answers checked against the new routes: at least one, or the branch is vacuous
        for path in runs:
            recorded = json.loads(path.read_text(encoding="utf-8"))
            c = recorded["config"]
            args = type("Args", (), dict(dataset="S", model=c["model"], interpret=c["interpret"], fallback=c["fallback"],
                                         embedder=c["embedder"], forgetting=c["forgetting"], extraction=c["extraction"],
                                         noise=c["noise"], max_matches=c["max_matches"], mode="replay",
                                         extractor=recorded.get("extractor") or "openai/gpt-6-luna", binary=BINARY,
                                         only=None, verbose=False, max_usd=0.0, memory=c["memory"], rules=c["rules"],
                                         route=c["route"], dream=c.get("dream")))()
            again = bench.run(args, c["strategy"])
            self.assertTrue(all(call["mode"] == "replay" for r in again["questions"] for call in r["model_calls"]))
            before = {r["qid"]: r["grade"] for r in recorded["questions"]}
            if c["strategy"] not in self.ROUTED:
                self.assertEqual({r["qid"]: r["grade"] for r in again["questions"]}, before, path.name)
                self.assertEqual(again["summary"]["cost_usd"], recorded["summary"]["cost_usd"], path.name)
                continue
            for r in again["questions"]:
                if r["type"] not in self.CHANGED:
                    self.assertEqual(r["grade"], before[r["qid"]], (path.name, r["qid"]))
                    continue
                gold, it = questions[r["qid"]]["structured"], r["interpretation"]
                if all((it.get(k) or "") == (gold.get(k) or "") for k in ("kind", "person", "slot", "value")):
                    self.assertEqual(r["grade"], "correct", (path.name, r["qid"], r["answer"]))
                    self.assertEqual(r["route"], "count" if r["type"] == "count" else "history")
                    self.assertEqual(len(r["model_calls"]), 1, "only the interpretation call remains")
                    asserted += 1
            self.assertLessEqual(again["summary"]["cost_usd"], recorded["summary"]["cost_usd"] + 1e-9, path.name)
        self.assertGreater(asserted, 0, "no count/previous question was checked")


if __name__ == "__main__":
    unittest.main()
