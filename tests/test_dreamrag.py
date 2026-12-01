"""DreamRAG memory profiles: rules, storage, readable files and the switch (offline, real native rules)."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import os
from unittest.mock import patch

from framex_agents import catalog, memory, dreamrag, dreamrag_pipeline, dreamrag_retrieval
import time
from framex_agents.assistant import create_assistant
from framex_agents.runtime import Refused, database, run

BINARY = ROOT / ".venv/bin/framex"
DREAMRAG = ROOT / "src/framex_agents/profiles/dreamrag"   # the profile bin/startagent.sh sets up
FIXTURES = ROOT / "tests/fixtures/dreamrag"
SCHEMA = {"kind": "dreamrag", "people": ["me", "alice", "bob"],
          "keys": {"lives_in": "single", "birthday": "single", "likes": "many"}}


class DreamRAGTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = sqlite3.connect(self.root / "state.sqlite", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        memory.tables(self.db)
        self.created = memory.initialize(self.db, "family", SCHEMA, BINARY)
        self.binding = memory.bind(self.db, "family", None, BINARY)
        self.tasks = 0

    def say(self, goal, *proposals):
        """One user request (an utterance) and the model's remember actions on it."""
        self.tasks += 1
        task = {"id": f"task{self.tasks}", "goal": goal}
        results = []
        for n, (about, key, value, quote) in enumerate(proposals):
            binding = memory.bind(self.db, "family", None, BINARY)
            result, _ = memory.remember(self.db, task, f"call{self.tasks}_{n}", binding,
                                        {"key": key, "value": value, "quote": quote}, BINARY, about=about)
            results.append(result)
        return results

    def view(self):
        return memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)

    def test_rules_pass_their_regression_cases(self):
        run = subprocess.run([BINARY, "test", ROOT / "src/framex_agents/policies/dreamrag.fx",
                              FIXTURES / "profile.fx", FIXTURES / "dreamrag-test.fx"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_example_profile_is_what_the_module_generates(self):
        generated = dreamrag.profile_source(dreamrag.schema(SCHEMA["people"], SCHEMA["keys"]))
        example = (FIXTURES / "profile.fx").read_text()
        rules = lambda text: [line for line in text.splitlines() if line and not line.startswith("//")]
        self.assertEqual(rules(generated), rules(example))

    def test_move_conflict_rejection_and_forgetting(self):
        self.say("Alice lives in Zurich and likes jazz.",
                 ("alice", "lives_in", "Zurich", "Alice lives in Zurich"), ("alice", "likes", "jazz", "likes jazz"))
        moved = self.say("Alice moved to Bern. Bob's birthday is 3 May or 5 May, I forget.",
                         ("alice", "lives_in", "Bern", "Alice moved to Bern"),
                         ("bob", "birthday", "05-03", "3 May"), ("bob", "birthday", "05-05", "5 May"))
        self.assertTrue(all(r["accepted"] for r in moved))
        rejected = self.say("Alice also likes hiking.", ("alice", "likes", "opera", "loves opera"),
                            ("carol", "likes", "tea", "likes hiking"))
        self.assertEqual([r["reason"] for r in rejected],
                         ["quote not found in the message", "person not in the memory profile"])
        view, evidence = self.view()
        self.assertEqual(view["people"]["alice"], {"lives_in": ["Bern"], "likes": ["jazz"]})
        self.assertEqual(view["clarify"], [{"about": "bob", "slot": "birthday"}])
        self.assertEqual(view["states"]["birthday"], "conflict")
        self.assertTrue(view["needs_clarification"])
        settled = self.say("Bob's birthday is 5 May.", ("bob", "birthday", "05-05", "Bob's birthday is 5 May"))
        view, _ = self.view()
        self.assertEqual(view["people"]["bob"], {"birthday": ["05-05"]})
        self.assertFalse(view["needs_clarification"])
        memory.forget(self.db, "family", settled[0]["source"], "said by mistake", BINARY)
        view, evidence = self.view()
        self.assertNotIn("bob", view["people"])
        self.assertIn({"claim": settled[0]["claim"], "reason": "the message was forgotten"}, evidence["rejections"])
        # Saying it again later is a new request, and it counts again.
        self.say("Bob's birthday is 5 May.", ("bob", "birthday", "05-05", "Bob's birthday is 5 May"))
        view, evidence = self.view()
        self.assertEqual(view["people"]["bob"], {"birthday": ["05-05"]})
        states = [p["state"] for u in dreamrag.decisions(dreamrag.rows(self.db, "family"), evidence) for p in u["proposals"]]
        self.assertEqual(states[:2], ["current", "forgotten"])
        self.assertIn("forgotten: the request was withdrawn", (self.root / "memory/family/report.md").read_text())

    def test_files_alone_reproduce_the_view(self):
        self.say("Alice lives in Zurich.", ("alice", "lives_in", "Zurich", "Alice lives in Zurich"))
        self.say("Alice moved to Bern.", ("alice", "lives_in", "Bern", "Alice moved to Bern"))
        folder = self.root / "memory/family"
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["README.txt", "forgotten.txt", "journal.fx", "policy.fx", "profile.fx", "report.md", "view.fx", "view.json"])
        files = [folder / "policy.fx", folder / "profile.fx", folder / "journal.fx"]
        run = subprocess.run([BINARY, "query", *files, "?- ?X[lives_in -> ?V]."], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('"Bern"', run.stdout)
        self.assertNotIn('"Zurich"', run.stdout)
        shown = json.loads((folder / "view.json").read_text())
        self.assertEqual(shown["view"]["people"], {"alice": {"lives_in": ["Bern"]}})
        self.assertEqual((folder / "policy.fx").read_text(), dreamrag.POLICY.read_text())
        alone = subprocess.run([BINARY, "query", folder / "view.fx", "?- ?X[lives_in -> ?V]."], capture_output=True, text=True)
        self.assertEqual(alone.returncode, 0, alone.stderr)
        self.assertIn('"Bern"', alone.stdout)

    def test_a_dreamrag_proposal_names_its_person(self):
        with self.assertRaises(Refused):
            self.say("Alice lives in Zurich.", (None, "lives_in", "Zurich", "Alice lives in Zurich"))

    def test_classic_profiles_keep_their_binding_shape(self):
        memory.initialize(self.db, "classic", {"style": "single"}, BINARY)
        binding = memory.bind(self.db, "classic", None, BINARY)
        self.assertEqual(sorted(binding), ["keys", "policy_sha256", "profile", "revision", "schema_sha256", "version"])
        self.assertEqual(sorted(self.binding)[:2], ["keys", "kind"])

    def test_bounds(self):
        for people, keys in [([], {"a": "single"}), (["Alice"], {"a": "single"}), (["me"], {}), (["me"], {"lives-in": "single"}),
                             (["me"], {"a": "often"}), ("anyone", {"a": "single"}),
                             ("open", {f"k{n}": "single" for n in range(33)})]:
            with self.assertRaises(ValueError):
                dreamrag.schema(people, keys)



def remember(about, key, value, quote, basis="stated"):
    return {"kind": "remember", "about": about, "key": key, "value": value, "quote": quote, "basis": basis}


class DreamRAGAgentTests(unittest.TestCase):
    """The switch: an agent with a lite profile gets the lite remember action; without it nothing changes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "state.sqlite"
        self.workspace = self.root / "files"
        self.workspace.mkdir()
        self.db = database(self.path)
        self.addCleanup(self.db.close)
        env = patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join([str(ROOT / "src")]),
                                     "PRAXIS_BINARY": str(BINARY)})
        env.start()
        self.addCleanup(env.stop)
        memory.initialize(self.db, "family", SCHEMA, BINARY)
        memory.initialize(self.db, "classic", {"style": "single"}, BINARY)

    def task(self, goal, fixture, **kwargs):
        return create_assistant(self.db, goal, BINARY, self.workspace, fixture=fixture, **kwargs)

    def contexts(self, task):
        return [json.loads(row[0])["content"] for row in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (task,))]

    def config(self, task):
        return json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])

    def test_remember_about_people_then_recall_in_a_new_task(self):
        goal = "Remember: Alice moved to Bern and likes jazz."
        task = self.task(goal, [{"contract": {"mode": "memory", "keys": ["lives_in", "likes"]},
                                 "action": remember("alice", "lives_in", "Bern", "Alice moved to Bern")},
                                remember("alice", "likes", "jazz", "likes jazz"), {"kind": "finish", "text": "Noted."}],
                         memory_profile="family", allow_memory_write=True)
        result = run(self.db, self.path, task, BINARY)
        self.assertEqual(result["status"], "completed", result.get("stderr"))
        self.assertIn("+dreamrag-6", self.config(task)["tool_manifest"]["version"])
        about = dreamrag.rows(self.db, "family")
        self.assertEqual([(r["about"], r["key"], r["value"]) for r in about],
                         [("alice", "lives_in", "Bern"), ("alice", "likes", "jazz")])
        question = self.task("Where does Alice live?", [{"contract": {"mode": "answer", "paths": []},
                                                          "action": {"kind": "finish", "text": "Bern"}}],
                             memory_profile="family")
        self.assertEqual(run(self.db, self.path, question, BINARY)["status"], "completed")
        shown = self.contexts(question)[0]["memory"]
        self.assertEqual(shown["people"], {"alice": {"likes": ["jazz"], "lives_in": ["Bern"]}})
        self.assertEqual(json.loads((self.root / "memory/family/view.json").read_text())["view"]["people"], shown["people"])

    def test_a_memory_contract_may_name_other_slots_than_the_proposals(self):
        # Live, 22 November 2026: the contract planned "likes", the model proposed "relation".
        task = self.task("I have two daughters: Mia and Lina.", [
            {"contract": {"mode": "memory", "keys": ["likes"]}, "action": remember("me", "lives_in", "Bern", "Mia")},
            {"kind": "finish", "text": "Noted."}], memory_profile="family", allow_memory_write=True)
        result = run(self.db, self.path, task, BINARY)
        self.assertEqual(result["status"], "completed", result)

    def test_a_conflict_asks_before_any_other_work(self):
        task = self.task("Bob's birthday is 3 May or 5 May.", [
            {"contract": {"mode": "memory", "keys": ["birthday"]}, "action": remember("bob", "birthday", "05-03", "3 May")},
            remember("bob", "birthday", "05-05", "5 May"), {"kind": "ask", "text": "Which day is Bob's birthday?"}],
            memory_profile="family", allow_memory_write=True)
        self.assertEqual(run(self.db, self.path, task, BINARY)["status"], "awaiting_user")
        later = self.task("When is Bob's birthday?", [{"contract": {"mode": "answer", "paths": []},
                                                        "action": {"kind": "finish", "text": "never"}}], memory_profile="family")
        result = run(self.db, self.path, later, BINARY)
        self.assertEqual(result["status"], "awaiting_user")
        self.assertIn("bob birthday", result["answer"])

    def test_an_open_profile_remembers_in_an_ordinary_answer(self):
        memory.initialize(self.db, "dreamrag", {"kind": "dreamrag", "people": "open",
                                                "keys": {"lives_in": "single", "likes": "many"}}, BINARY)
        goal = "My sister Anna lives in Bern. Which train goes from Zurich to Bern?"
        task = self.task(goal, [{"contract": {"mode": "answer", "paths": []},
                                 "action": remember("anna", "lives_in", "Bern", "Anna lives in Bern")},
                                {"kind": "finish", "text": "The IC 8 every half hour."}],
                         memory_profile="dreamrag", allow_memory_write=True)
        result = run(self.db, self.path, task, BINARY)
        self.assertEqual(result["status"], "completed", result.get("stderr"))
        self.assertIn("Whatever the contract mode", json.dumps(self.config(task)["prompt"]))
        view, _ = memory.project(self.db, memory.bind(self.db, "dreamrag", None, BINARY), BINARY)
        self.assertEqual(view["people"], {"anna": {"lives_in": ["Bern"]}})
        journal = (self.root / "memory/dreamrag/journal.fx").read_text()
        self.assertIn('anna:dr#Person[dr#name -> "anna"]', journal)

    def test_without_write_permission_an_answer_does_not_remember(self):
        task = self.task("Alice lives in Bern. Hi!", [{"contract": {"mode": "answer", "paths": []},
                                                       "action": remember("alice", "lives_in", "Bern", "Alice lives in Bern")},
                                                      {"kind": "finish", "text": "Hi"}], memory_profile="family")
        run(self.db, self.path, task, BINARY)
        self.assertEqual(dreamrag.rows(self.db, "family"), [])
        self.assertNotIn("Whatever the contract mode", json.dumps(self.config(task)["prompt"]))

    def test_a_classic_profile_still_needs_a_memory_contract(self):
        task = self.task("My style is brief. Hi!", [{"contract": {"mode": "answer", "paths": []},
                                                     "action": {"kind": "remember", "key": "style", "value": "brief", "quote": "My style is brief"}},
                                                    {"kind": "finish", "text": "Hi"}],
                         memory_profile="classic", allow_memory_write=True)
        run(self.db, self.path, task, BINARY)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM memory_claims").fetchone()[0], 0)
        events = json.dumps([json.loads(r[0]) for r in self.db.execute("SELECT payload FROM events WHERE task=?", (task,))])
        self.assertIn("Remember requires a memory completion contract.", events)

    def reply(self, task, tool):
        rows = [json.loads(r[0]) for r in self.db.execute(
            "SELECT reply FROM calls WHERE task=? AND reply IS NOT NULL AND json_extract(request, '$.tool')=?", (task, tool))]
        return rows

    def remembered(self):
        for goal, value, quote in (("Alice lives in Zurich and likes jazz.", "Zurich", "Alice lives in Zurich"),
                                   ("Alice moved to Bern.", "Bern", "Alice moved to Bern")):
            extra = [remember("alice", "likes", "jazz", "likes jazz")] if value == "Zurich" else []
            task = self.task(goal, [{"contract": {"mode": "answer", "paths": []},
                                     "action": remember("alice", "lives_in", value, quote)}, *extra,
                                    {"kind": "finish", "text": "Noted."}], memory_profile="family", allow_memory_write=True)
            self.assertEqual(run(self.db, self.path, task, BINARY)["status"], "completed")

    def test_why_explains_a_value_with_its_history_and_proof(self):
        self.remembered()
        task = self.task("Why do you think Alice lives in Bern?", [
            {"contract": {"mode": "answer", "paths": []}, "action": {"kind": "why", "about": "alice", "key": "lives_in", "value": "*"}},
            {"kind": "finish", "text": "You told me she moved to Bern."}], memory_profile="family")
        result = run(self.db, self.path, task, BINARY)
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("+dreamrag-6", self.config(task)["tool_manifest"]["version"])
        [reply] = self.reply(task, "_praxis_explain")
        output = reply["output"]
        self.assertEqual(json.loads(output["values"]), ["Bern"])
        self.assertEqual([(r["utterance"], r["value"], r["state"]) for r in output["rows"]],
                         [("1", "Zurich", "superseded"), ("2", "Bern", "current")])
        self.assertIn("Alice moved to Bern", output["proof"])
        self.assertIn("dr#current", output["proof"])

    def test_why_refuses_an_unknown_slot(self):
        task = self.task("Why?", [{"contract": {"mode": "answer", "paths": []},
                                   "action": {"kind": "why", "about": "alice", "key": "shoe_size", "value": "*"}},
                                  {"kind": "finish", "text": "I cannot say."}], memory_profile="family")
        run(self.db, self.path, task, BINARY)
        [reply] = self.reply(task, "_praxis_explain")
        self.assertIn("not a slot of this memory", reply["error"])

    def test_a_conversation_continues_after_the_memory_changed_elsewhere(self):
        # 24 November 2026: "abschalten, dass mein memory mit jedem update invalid wird".
        first = self.task("Alice lives in Zurich.", [{"contract": {"mode": "answer", "paths": []},
                          "action": remember("alice", "lives_in", "Zurich", "Alice lives in Zurich")},
                          {"kind": "finish", "text": "Noted."}], memory_profile="family", allow_memory_write=True)
        self.assertEqual(run(self.db, self.path, first, BINARY)["status"], "completed")
        other = self.task("Bob likes tea.", [{"contract": {"mode": "answer", "paths": []},
                          "action": remember("bob", "likes", "tea", "Bob likes tea")},
                          {"kind": "finish", "text": "Noted."}], memory_profile="family", allow_memory_write=True)
        self.assertEqual(run(self.db, self.path, other, BINARY)["status"], "completed")
        later = self.task("And what does Bob like?", [{"contract": {"mode": "answer", "paths": []},
                          "action": {"kind": "finish", "text": "Tea."}}], memory_profile="family",
                          allow_memory_write=True, parent=first)
        self.assertEqual(run(self.db, self.path, later, BINARY)["status"], "completed")
        self.assertEqual(self.contexts(later)[0]["memory"]["people"]["bob"], {"likes": ["tea"]})

    def test_explain_a_held_value_and_why_not_a_replaced_one(self):
        # VL07: "explain alice livesIn bern" gives the proof, "why alice livesIn zurich" what blocks it.
        self.remembered()
        task = self.task("explain alice lives in Bern, and why does alice live in Zurich?", [
            {"contract": {"mode": "answer", "paths": []}, "action": {"kind": "why", "about": "alice", "key": "lives_in", "value": "Bern"}},
            {"kind": "why", "about": "alice", "key": "lives_in", "value": "Zurich"},
            {"kind": "finish", "text": "Bern rests on request 2; Zurich was replaced."}], memory_profile="family")
        self.assertEqual(run(self.db, self.path, task, BINARY)["status"], "completed")
        held, replaced = [r["output"] for r in self.reply(task, "_praxis_explain")]
        self.assertEqual((held["status"], replaced["status"]), ("holds", "not derived"))
        self.assertIn("Alice moved to Bern", held["proof"])
        self.assertIn("dr#current", replaced["proof"])
        self.assertIn(("1", "Zurich", "superseded"), [(r["utterance"], r["value"], r["state"]) for r in replaced["rows"]])

    def test_the_agent_drafts_a_rule_and_the_owner_applies_it(self):
        from framex_agents import memory_rules
        slots = json.dumps({"music_gift": "a record of music someone likes"})
        rules = "?X[music_gift -> ?G] <- ?X[likes -> ?G]."
        self.remembered()
        task = self.task("Write a rule for music gift ideas.", [
            {"contract": {"mode": "answer", "paths": []},
             "action": {"kind": "propose_rule", "rule": "music-gift", "slots": slots, "rules": "?M[dr#current -> true] <- ?M:dr#Memory."}},
            {"kind": "propose_rule", "rule": "music-gift", "slots": slots, "rules": rules},
            {"kind": "finish", "text": "Proposed; apply it under Memory."}], memory_profile="family", allow_memory_write=True)
        self.assertEqual(run(self.db, self.path, task, BINARY)["status"], "completed")
        refused, accepted = self.reply(task, "_praxis_propose_rule")
        self.assertIn("every rule head", refused["error"])  # a rule cannot touch the DreamRAG policy
        self.assertEqual(accepted["output"]["state"], "pending owner approval")
        self.assertIn({"about": "alice", "key": "music_gift", "value": "jazz", "change": "added"}, accepted["output"]["rows"])
        view, _ = memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)
        self.assertNotIn("music_gift", view["people"]["alice"])  # nothing changes before the owner applies it
        [pending] = memory_rules.listing(self.db, "family")
        self.assertEqual(memory_rules.decide(self.db, "family", pending["id"], "apply", BINARY)["state"], "applied")
        view, _ = memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)
        self.assertEqual(view["people"]["alice"]["music_gift"], ["jazz"])
        memory_rules.remove(self.db, "family", "music-gift", BINARY)
        view, _ = memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)
        self.assertNotIn("music_gift", view["people"]["alice"])

    def test_forget_withdraws_the_requests_behind_a_value(self):
        self.remembered()
        goal = "Please forget that Alice lives in Bern."
        task = self.task(goal, [{"contract": {"mode": "answer", "paths": []},
                                 "action": {"kind": "forget", "about": "alice", "key": "lives_in", "value": "Bern",
                                            "quote": "forget that Alice lives in Bern"}},
                                {"kind": "finish", "text": "Forgotten; Zurich is current again."}],
                         memory_profile="family", allow_memory_write=True)
        self.assertEqual(run(self.db, self.path, task, BINARY)["status"], "completed")
        [reply] = self.reply(task, "_praxis_forget")
        self.assertEqual(reply["output"]["forgotten"], 1)
        self.assertEqual(json.loads(reply["output"]["now"]), ["Zurich"])  # the older value is current again
        view, _ = memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)
        self.assertEqual(view["people"], {"alice": {"likes": ["jazz"], "lives_in": ["Zurich"]}})
        self.assertIn("forget that Alice lives in Bern", (self.root / "memory/family/forgotten.txt").read_text())

    def test_forget_fulfils_a_memory_contract(self):
        # Live, 24 November 2026: the model chose a memory contract for "Vergiss ..."; forgetting must complete it.
        self.remembered()
        task = self.task("Forget that Alice lives in Bern.", [{"contract": {"mode": "memory", "keys": ["lives_in"]},
                                 "action": {"kind": "forget", "about": "alice", "key": "lives_in", "value": "Bern",
                                            "quote": "Forget that Alice lives in Bern"}},
                                {"kind": "finish", "text": "Forgotten."}], memory_profile="family", allow_memory_write=True)
        result = run(self.db, self.path, task, BINARY)
        self.assertEqual(result["status"], "completed", result)

    def test_forget_every_value_lists_what_went_with_it(self):
        self.remembered()
        task = self.task("Forget where Alice lives.", [{"contract": {"mode": "answer", "paths": []},
                                 "action": {"kind": "forget", "about": "alice", "key": "lives_in", "value": "*",
                                            "quote": "Forget where Alice lives"}},
                                {"kind": "finish", "text": "Done; her liking jazz went with it."}],
                         memory_profile="family", allow_memory_write=True)
        self.assertEqual(run(self.db, self.path, task, BINARY)["status"], "completed")
        output = self.reply(task, "_praxis_forget")[0]["output"]
        self.assertEqual(output["forgotten"], 2)
        self.assertEqual(json.loads(output["now"]), [])
        self.assertIn({"about": "alice", "key": "likes", "value": "jazz", "utterance": "1", "requested": "no"}, output["rows"])

    def test_forget_needs_the_requests_words_and_write_permission(self):
        self.remembered()
        unquoted = self.task("Where does Alice live?", [{"contract": {"mode": "answer", "paths": []},
                                     "action": {"kind": "forget", "about": "alice", "key": "lives_in", "value": "Bern",
                                                "quote": "forget Bern"}},
                                    {"kind": "finish", "text": "Bern"}], memory_profile="family", allow_memory_write=True)
        run(self.db, self.path, unquoted, BINARY)
        events = json.dumps([json.loads(r[0]) for r in self.db.execute("SELECT payload FROM events WHERE task=?", (unquoted,))])
        self.assertIn("quote its exact words", events)
        self.assertEqual(self.reply(unquoted, "_praxis_forget"), [])
        readonly = self.task("Forget that Alice lives in Bern.", [{"contract": {"mode": "answer", "paths": []},
                                     "action": {"kind": "forget", "about": "alice", "key": "lives_in", "value": "Bern",
                                                "quote": "Forget that Alice lives in Bern"}},
                                    {"kind": "finish", "text": "I may not."}], memory_profile="family")
        run(self.db, self.path, readonly, BINARY)
        self.assertEqual(self.reply(readonly, "_praxis_forget"), [])
        view, _ = memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)
        self.assertEqual(view["people"]["alice"]["lives_in"], ["Bern"])

    def test_without_a_dreamrag_profile_the_manifest_is_unchanged(self):
        for options in ({}, {"memory_profile": "classic", "allow_memory_write": True}):
            task = self.task("Hello", [{"kind": "finish", "text": "Hi"}], **options)
            self.assertEqual(self.config(task)["tool_manifest"], catalog.manifest())
            self.assertNotIn("DreamRAG", json.dumps(self.config(task)["prompt"]))


class AgeTests(unittest.TestCase):
    """Ages: remember what was said and when; the rules derive what follows (src/framex_agents/profiles/dreamrag/age.fx)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = database(Path(self.temp.name) / "state.sqlite")
        self.addCleanup(self.db.close)
        memory.initialize(self.db, "family", {
            "kind": "dreamrag", "people": "open",
            "keys": {"age_said": "single", "birthday": "single", "born": "single"},
            "derived": {"born_year": "year of birth", "age_now": "age today", "age_now_range": "age today, without the birthday"},
            "descriptions": {"age_said": "an age as the user said it, a whole number"},
            "extension": (DREAMRAG / "age.fx").read_text()}, BINARY)
        self.n = 0
        self.today = "2026-11-22"
        patcher = patch.object(dreamrag, "today", lambda: self.today)
        patcher.start()
        self.addCleanup(patcher.stop)

    def say(self, day, goal, about, key, value, quote):
        self.n += 1
        result, _ = memory.remember(self.db, {"id": f"t{self.n}", "goal": goal}, f"c{self.n}",
                                    memory.bind(self.db, "family", None, BINARY),
                                    {"key": key, "value": value, "quote": quote}, BINARY, about=about)
        from datetime import datetime, timezone
        stamp = datetime.fromisoformat(day + "T12:00:00").replace(tzinfo=timezone.utc).timestamp()
        self.db.execute("UPDATE memory_changes SET created=? WHERE profile='family' AND revision=?", (stamp, result["revision"]))
        if self.db.in_transaction:
            self.db.commit()
        return result

    def mia(self):
        view, _ = memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)
        return view["people"].get("mia", {}), view

    def test_an_age_without_birthday_is_a_range(self):
        self.say("2026-11-22", "Mia ist 18 Jahre alt", "mia", "age_said", "18", "Mia ist 18")
        mia, view = self.mia()
        self.assertEqual(mia, {"age_said": ["18"], "age_now_range": ["18-19"]})
        self.assertEqual(view["today"], "2026-11-22")
        self.assertIn("age_now", view["derived"])
        self.today = "2027-12-01"   # a year and more later: a whole year has passed
        self.assertEqual(self.mia()[0]["age_now_range"], ["19-20"])

    def test_the_birthday_makes_it_exact(self):
        self.say("2026-11-22", "Mia ist 18 Jahre alt", "mia", "age_said", "18", "Mia ist 18")
        self.say("2026-11-22", "Ellas Geburtstag ist am 23. November", "mia", "birthday", "11-23", "Ellas Geburtstag ist am 23. November")
        mia, _ = self.mia()
        self.assertEqual((mia["born_year"], mia["age_now"]), (["2007"], ["18"]))
        self.assertNotIn("age_now_range", mia)
        self.today = "2026-11-23"   # tomorrow she is 19
        self.assertEqual(self.mia()[0]["age_now"], ["19"])

    def test_a_stated_year_of_birth(self):
        self.say("2026-11-22", "Lina ist 2010 geboren", "lina", "born", "2010", "Lina ist 2010 geboren")
        view, _ = memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY)
        self.assertEqual(view["people"]["lina"]["age_now_range"], ["15-16"])
        self.assertEqual(view["people"]["lina"]["born_year"], ["2010"])

    def test_a_derived_slot_is_not_proposed(self):
        result = self.say("2026-11-22", "Mia ist 18", "mia", "age_now", "18", "Mia ist 18")
        self.assertEqual(result["reason"], "slot not in the memory profile")


class RelationTests(unittest.TestCase):
    """Things and links: relations name things, types follow from domain and range, graph.fx derives links."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = database(Path(self.temp.name) / "state.sqlite")
        self.addCleanup(self.db.close)
        profile = json.loads((DREAMRAG / "dreamrag.json").read_text())
        profile["extension"] = (DREAMRAG / "age.fx").read_text() + (DREAMRAG / "graph.fx").read_text()
        memory.initialize(self.db, "graph", profile, BINARY)
        self.text = ("Ich bin Max Muster und leite den Lehrstuhl KI an der Uni Beispielstadt. "
                     "Meine Partnerin Sara und ich haben eine Tochter, Lina.")
        self.n = 0

    def say(self, about, key, value):
        self.n += 1
        return memory.remember(self.db, {"id": "t1", "goal": self.text}, f"c{self.n}", memory.bind(self.db, "graph", None, BINARY),
                               {"key": key, "value": value, "quote": "Max Muster"}, BINARY, about=about, basis="stated")[0]

    def test_links_types_and_derived_relations(self):
        for fact in [("me", "name", "Max Muster"), ("me", "leads", "lehrstuhl_ki"), ("lehrstuhl_ki", "part_of", "uni_bsp"),
                     ("uni_bsp", "label", "Uni Beispielstadt"), ("me", "partner", "sara"), ("me", "child", "lina")]:
            self.assertTrue(self.say(*fact)["accepted"])
        view, evidence = memory.project(self.db, memory.bind(self.db, "graph", None, BINARY), BINARY)
        self.assertEqual(view["types"], {"lehrstuhl_ki": ["Organization"], "lina": ["Person"], "me": ["Person"],
                                         "sara": ["Person"], "uni_bsp": ["Organization"]})
        self.assertEqual(view["people"]["me"]["belongs_to"], ["lehrstuhl_ki", "uni_bsp"])
        self.assertEqual(view["people"]["me"]["family"], ["lina", "sara"])
        self.assertEqual(view["people"]["lina"]["parent"], ["me"])
        source = dreamrag.view_source(view)
        self.assertIn("me[belongs_to -> lehrstuhl_ki", source)
        self.assertIn("\nuni_bsp:Organization.\n", source)  # a thing is named by its own identifier, not a prefixed id
        folder = Path(self.temp.name) / "memory/graph"
        run = subprocess.run([BINARY, "query", folder / "view.fx", "?- ?X:Organization."], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("uni_bsp", run.stdout)

    def test_a_relation_needs_an_identifier(self):
        with self.assertRaises(Refused):
            self.say("me", "works_at", "die Uni")

    def test_a_keyword_names_no_thing(self):
        with self.assertRaises(Refused):
            self.say("me", "lives_in", "world")
        self.assertFalse(dreamrag.is_thing("not"))
        self.assertFalse(dreamrag.is_thing("claim_0a1b"))
        self.assertTrue(dreamrag.is_thing("zurich"))


class SensitiveTests(unittest.TestCase):
    """The basis of each proposal, and sensitive slots shown only for the people a request names."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = database(Path(self.temp.name) / "state.sqlite")
        self.addCleanup(self.db.close)
        memory.initialize(self.db, "family", {"kind": "dreamrag", "people": "open",
                                              "keys": {"relation": "single", "health": "many"}, "sensitive": ["health"]}, BINARY)
        text = "Lina ist meine Tochter. Die Ärztin sagt, Lina braucht Therapie. Wir vermuten eine Überlastung."
        for n, (about, key, value, quote, basis) in enumerate([
                ("lina", "relation", "Tochter", "Lina ist meine Tochter", "stated"),
                ("lina", "health", "braucht Therapie (laut Ärztin)", "Die Ärztin sagt, Lina braucht Therapie", "assessment"),
                ("lina", "health", "Überlastung", "Wir vermuten eine Überlastung", "assumption")]):
            memory.remember(self.db, {"id": "t1", "goal": text}, f"c{n}", memory.bind(self.db, "family", None, BINARY),
                            {"key": key, "value": value, "quote": quote}, BINARY, about=about, basis=basis)

    def view(self, request=None):
        return memory.project(self.db, memory.bind(self.db, "family", None, BINARY), BINARY, request)[0]

    def test_the_owner_sees_everything_with_its_basis(self):
        view = self.view()
        self.assertEqual(sorted(view["people"]["lina"]["health"]), sorted(["Überlastung", "braucht Therapie (laut Ärztin)"]))
        self.assertEqual(sorted(c["basis"] for c in view["claims"]), ["assessment", "assumption", "stated"])
        self.assertEqual(view["withheld"], [])

    def test_a_request_without_the_person_does_not_see_sensitive_slots(self):
        view = self.view("Fasse mir diese Mail zusammen.")
        self.assertEqual(view["people"]["lina"], {"relation": ["Tochter"]})
        self.assertEqual(view["withheld"], [{"about": "lina", "slot": "health", "values": 2}])
        self.assertNotIn("Überlastung", json.dumps(view, ensure_ascii=False))
        self.assertIn("braucht Therapie (laut Ärztin)", self.view("Wie geht es Lina?")["people"]["lina"]["health"])

    def test_people_named_and_first_person(self):
        self.assertEqual(dreamrag.mentioned("Termin mit Nora wegen Lina", ["me", "nora_keller", "lina", "mia"]),
                         ["nora_keller", "lina"])
        self.assertEqual(dreamrag.mentioned("Wie geht es mir?", ["me", "mia"]), ["me"])
        self.assertEqual(dreamrag.mentioned("Miami", ["mia"]), [])

    def test_an_unknown_basis_is_refused(self):
        with self.assertRaises(Refused):
            memory.remember(self.db, {"id": "t2", "goal": "Mia mag Jazz"}, "c9", memory.bind(self.db, "family", None, BINARY),
                            {"key": "relation", "value": "x", "quote": "Mia"}, BINARY, about="mia", basis="rumour")


class DreamRAGServiceTests(unittest.TestCase):
    """The browser's memory panel: the owner's profiles with every decision, and withdrawing an utterance."""

    def test_memory_listing_and_forgetting(self):
        from framex_agents.service import NotFound, Service
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "ws").mkdir()
            db = database(root / "state.sqlite")
            memory.initialize(db, "dreamrag", {"kind": "dreamrag", "people": "open",
                                               "keys": {"lives_in": "single"}}, BINARY)
            memory.initialize(db, "other", {"style": "single"}, BINARY)
            binding = memory.bind(db, "dreamrag", None, BINARY)
            for n, (place, quote) in enumerate([("Zurich", "Anna lives in Zurich"), ("Bern", "Anna moved to Bern")]):
                memory.remember(db, {"id": f"t{n}", "goal": quote + "."}, f"c{n}", memory.bind(db, "dreamrag", None, BINARY),
                                {"key": "lives_in", "value": place, "quote": quote}, BINARY, about="anna")
            db.close()
            config = {"me": {"workspace": str(root / "ws"), "allow_write": False,
                             "allow_memory_write": True, "memories": ["dreamrag"], "memory_default": "dreamrag", "skills": []}}
            with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40}):
                service = Service(root / "state.sqlite", BINARY, config, fixtures={})
                try:
                    listing = service.memories("me")
                    self.assertEqual(listing["default"], "dreamrag")
                    [item] = listing["memories"]
                    self.assertEqual(item["view"]["people"], {"anna": {"lives_in": ["Bern"]}})
                    self.assertEqual([(u["number"], u["proposals"][0]["state"]) for u in item["utterances"]],
                                     [(2, "current"), (1, "superseded")])
                    with self.assertRaises(NotFound):
                        service.memory_forget("me", "other", {"source": "x", "reason": "r"})
                    service.memory_forget("me", "dreamrag", {"source": item["utterances"][0]["source"], "reason": "wrong"})
                    item = service.memories("me")["memories"][0]
                    self.assertEqual(item["view"]["people"], {"anna": {"lives_in": ["Zurich"]}})
                    self.assertFalse(item["utterances"][0]["active"])
                    # Clean slate: every request withdrawn, the memory is empty, the record stays.
                    self.assertEqual(service.memory_reset("me", "dreamrag", {"reason": "start afresh"})["withdrawn"], 1)
                    item = service.memories("me")["memories"][0]
                    self.assertEqual(item["view"]["people"], {})
                    self.assertEqual([u["active"] for u in item["utterances"]], [False, False])
                    self.assertEqual(service.memory_reset("me", "dreamrag", {"reason": "again"})["withdrawn"], 0)
                finally:
                    service.close()

    def test_the_owner_applies_and_removes_a_drafted_rule_in_the_panel(self):
        from framex_agents import memory_rules
        from framex_agents.service import Service
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "ws").mkdir()
            db = database(root / "state.sqlite")
            memory.initialize(db, "dreamrag", {"kind": "dreamrag", "people": "open",
                                               "keys": {"birthday": "single", "likes": "many"}}, BINARY)
            for n, (key, value, quote) in enumerate([("birthday", "12-01", "Bob's birthday is on 1 December"),
                                                     ("likes", "tea", "Bob likes tea")]):
                memory.remember(db, {"id": f"t{n}", "goal": quote + "."}, f"c{n}", memory.bind(db, "dreamrag", None, BINARY),
                                {"key": key, "value": value, "quote": quote}, BINARY, about="bob")
            slots = {"next_birthday": "the next birthday", "reminder": "a birthday at most 14 days ahead",
                     "gift_idea": "what someone with an upcoming birthday likes"}
            with patch.object(dreamrag, "today", lambda: "2026-11-24"):
                drafted = memory_rules.propose(db, "t9", "dreamrag", "birthday-reminder", json.dumps(slots),
                                               (FIXTURES / "birthday.fx").read_text(), BINARY)
            db.close()
            config = {"me": {"workspace": str(root / "ws"), "allow_write": False,
                             "allow_memory_write": True, "memories": ["dreamrag"], "skills": []}}
            with patch.dict(os.environ, {"PRAXIS_TEST_ME": "m" * 40}), patch.object(dreamrag, "today", lambda: "2026-11-24"):
                service = Service(root / "state.sqlite", BINARY, config, fixtures={})
                try:
                    [pending] = service.memories("me")["memories"][0]["rules"]["pending"]
                    self.assertEqual(pending["preview"]["added"], [["bob", "gift_idea", "tea"], ["bob", "next_birthday", "2026-12-01"],
                                                                   ["bob", "reminder", "2026-12-01"]])
                    self.assertEqual(service.memory_rule_change("me", "dreamrag", {"proposal": drafted["proposal"],
                                                                                   "decision": "apply"})["state"], "applied")
                    item = service.memories("me")["memories"][0]
                    self.assertEqual(item["view"]["people"]["bob"]["gift_idea"], ["tea"])
                    self.assertEqual([r["name"] for r in item["rules"]["approved"]], ["birthday-reminder"])
                    self.assertEqual(item["rules"]["pending"], [])
                    service.memory_rule_change("me", "dreamrag", {"remove": "birthday-reminder"})
                    item = service.memories("me")["memories"][0]
                    self.assertNotIn("gift_idea", item["view"]["people"]["bob"])
                    self.assertEqual(item["rules"]["approved"], [])
                finally:
                    service.close()


class IngestTests(unittest.TestCase):
    """Text import: the model's facts become proposals; the rules decide each (scripted model, no network)."""

    def test_a_text_becomes_proposals_the_rules_decide(self):
        from framex_agents.providers import ModelReply
        from framex_agents.service import Service
        text = "Ich wohne in Wil und bin mit Sara zusammen. Meine Töchter heissen Lina und Mia."
        facts = [{"about": "me", "key": "lives_in", "value": "Wil", "quote": "Ich wohne in Wil", "basis": "stated"},
                 {"about": "sara", "key": "relation", "value": "Partnerin", "quote": "bin mit Sara zusammen", "basis": "stated"},
                 {"about": "lina", "key": "relation", "value": "Tochter", "quote": "Meine Töchter heissen Lina", "basis": "stated"},
                 {"about": "mia", "key": "relation", "value": "Tochter", "quote": "nicht im Text", "basis": "stated"},
                 {"about": "mia", "key": "likes", "value": "x", "quote": "Mia", "basis": "rumour"}]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "ws").mkdir()
            db = database(root / "state.sqlite")
            memory.initialize(db, "dreamrag", {"kind": "dreamrag", "people": "open",
                                               "keys": {"lives_in": "single", "relation": "single", "likes": "many"}}, BINARY)
            db.close()
            config = {"me": {"workspace": str(root / "ws"), "allow_write": False,
                             "allow_memory_write": True, "memories": ["dreamrag"], "skills": []}}
            env = {"PRAXIS_TEST_ME": "m" * 40, "FRAMEX_MODEL_PROVIDER": "openai", "FRAMEX_MODEL": "scripted",
                   "FRAMEX_MODEL_ENDPOINT": "https://openrouter.ai/api/v1/chat/completions", "FRAMEX_MODEL_KEY_ENV": "NO_KEY",
                   "PRAXIS_MODEL_ADAPTER": "praxis-openrouter-tools-1", "PRAXIS_MODEL_TIMEOUT": "30", "PRAXIS_MODEL_OUTPUT_TOKENS": "1000"}
            with patch.dict(os.environ, env), patch("framex_agents.providers.JsonProvider.complete",
                                                    lambda self, prompt, context, schema=None: ModelReply({"facts": facts}, {}, 123)):
                service = Service(root / "state.sqlite", BINARY, config, fixtures={})
                try:
                    result = service.memory_ingest("me", "dreamrag", {"text": text})
                    view = service.memories("me")["memories"][0]["view"]
                finally:
                    service.close()
        self.assertEqual((result["proposed"], result["accepted"], result["tokens"]), (5, 3, 123))
        self.assertEqual([r["reason"] for r in result["facts"] if not r["accepted"]],
                         ["quote not found in the message", "basis must be one of stated, observation, assessment, assumption"])
        self.assertEqual(view["people"], {"me": {"lives_in": ["Wil"]}, "sara": {"relation": ["Partnerin"]},
                                          "lina": {"relation": ["Tochter"]}})


class FakeModel:
    """Scripted replies for the orange boxes (extraction, interpretation, answer, select, episodes), in order."""
    replies, seen = [], []

    def __init__(self, provider):
        pass

    def complete(self, prompt, context, schema=None):
        FakeModel.seen.append((prompt, context))
        return type("Reply", (), {"proposal": FakeModel.replies.pop(0), "tokens": {"input": 1, "output": 1}})()


class DiagramTests(unittest.TestCase):
    """The System overview (studio/EX10_Hackathon3/System-overview.pdf), box by box, on a memory of a small group."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = sqlite3.connect(self.root / "state.sqlite", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        memory.tables(self.db)
        memory.initialize(self.db, "group", self.schema(), BINARY)
        FakeModel.replies, FakeModel.seen = [], []
        model = patch("framex_agents.providers.JsonProvider", FakeModel)
        model.start()
        self.addCleanup(model.stop)

    def schema(self):
        return {"kind": "dreamrag", "people": ["alice", "bob", "dana"],
                "keys": {"lives_in": "single", "likes": "many", "health": "single"}, "sensitive": ["health"]}

    def say(self, text, speaker, date, *rows):
        FakeModel.replies.append({"rows": list(rows)})
        return dreamrag_pipeline.remember_message(self.db, "group", text, BINARY, {"model": "test"}, speaker=speaker, said=date)

    def ask(self, question, interpretation, *more):
        FakeModel.replies.append(dict({"kind": "open", "person": "", "slot": "", "value": "", "procedure": ""}, **interpretation))
        FakeModel.replies.extend(more)
        return dreamrag_pipeline.answer(self.db, "group", question, BINARY, {"model": "test"})

    def view(self):
        return memory.project(self.db, memory.bind(self.db, "group", None, BINARY), BINARY)

    def dana(self):
        self.say("I live in Zurich.", "dana", "2026-09-01", {"subject": "dana", "slot": "lives_in", "value": "Zurich", "quote": "I live in Zurich"})
        self.say("I moved to Bern last week.", "dana", "2026-09-10", {"subject": "dana", "slot": "lives_in", "value": "Bern", "quote": "I moved to Bern"})

    # ---- 1 · REMEMBER ----
    def test_a_message_is_extracted_quote_checked_journaled_and_decided(self):
        result = self.say("I moved to Bern last week.", "dana", "2026-09-10",
                          {"subject": "dana", "slot": "lives_in", "value": "Bern", "quote": "I moved to Bern"},
                          {"subject": "dana", "slot": "lives_in", "value": "Basel", "quote": "I moved to Basel"},
                          {"subject": "dana", "slot": "age", "value": "34", "quote": "last week"})
        self.assertEqual(result["message"], "u1")
        self.assertEqual([(r["quoteFound"], r["accepted"]) for r in result["rows"]], [(True, True), (False, False), (True, False)])
        self.assertEqual([r["reason"] for r in result["rows"][1:]], ["quote not found in the message", "slot not in the memory profile"])
        prompt, context = FakeModel.seen[0]
        self.assertIn("Resolve I, my and me to the speaker", prompt)
        self.assertEqual(context, "Speaker: dana\nUtterance: I moved to Bern last week.")
        journal = self.view()[1]["files"]["journal.fx"]
        self.assertIn('u1:dr#Utterance[dr#saidAt -> "2026-09-10"; dr#speaker -> dana;', journal)
        self.assertEqual(self.db.execute("SELECT embedder FROM dreamrag_vectors").fetchall()[0][0], "hash")  # embedded

    def test_supersede_by_date_and_a_same_date_conflict(self):
        self.dana()
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Bern"]})
        self.say("Actually I live in Basel.", "dana", "2026-09-10", {"subject": "dana", "slot": "lives_in", "value": "Basel", "quote": "I live in Basel"})
        view, _ = self.view()
        self.assertNotIn("dana", view["people"])  # two own statements on the same day: ask
        self.assertEqual(view["clarify"], [{"about": "dana", "slot": "lives_in"}])
        self.say("To be clear: I live in Bern.", "dana", "2026-09-12", {"subject": "dana", "slot": "lives_in", "value": "Bern", "quote": "I live in Bern"})
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Bern"]})

    # ---- authority: own statement beats hearsay (Stream 1, MQ-1) ----
    def hearsay(self, date, value):
        self.say(f"Dana lives in {value}.", "bob", date, {"subject": "dana", "slot": "lives_in", "value": value, "quote": f"Dana lives in {value}"})

    def test_hearsay_on_the_same_day_does_not_conflict_with_an_own_statement(self):
        self.dana()
        self.hearsay("2026-09-10", "Basel")
        view, _ = self.view()
        self.assertEqual((view["people"]["dana"], view["clarify"]), ({"lives_in": ["Bern"]}, []))

    def test_later_hearsay_does_not_override_an_own_statement(self):
        self.dana()
        self.hearsay("2026-11-20", "Basel")
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Bern"]})
        trace = self.ask("Where does Dana live?", {"kind": "fact", "person": "dana", "slot": "lives_in"})
        self.assertEqual((trace["outcome"], trace["sources"]), ("answered", ["u2"]))

    def test_a_later_own_statement_overrides_earlier_hearsay(self):
        self.hearsay("2026-08-01", "Basel")
        self.say("I moved to Bern last week.", "dana", "2026-09-10", {"subject": "dana", "slot": "lives_in", "value": "Bern", "quote": "I moved to Bern"})
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Bern"]})

    def test_hearsay_counts_while_the_person_said_nothing(self):
        self.hearsay("2026-09-01", "Basel")
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Basel"]})
        self.hearsay("2026-09-05", "Olten")  # later hearsay still supersedes earlier hearsay
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Olten"]})
        self.say("Dana lives in Chur.", "alice", "2026-09-05", {"subject": "dana", "slot": "lives_in", "value": "Chur", "quote": "Dana lives in Chur"})
        self.assertEqual(self.view()[0]["clarify"], [{"about": "dana", "slot": "lives_in"}])  # equal authority, same day

    def verdicts(self):
        evidence = self.view()[1]
        return {p["value"]: p["verdict"] for u in dreamrag.decisions(dreamrag.rows(self.db, "group"), evidence)
                for p in u["proposals"]}

    def test_overruled_hearsay_is_explained_as_overruled_not_as_replaced_by_a_later_message(self):
        self.dana()
        self.hearsay("2026-11-20", "Basel")
        verdicts = self.verdicts()
        self.assertEqual(verdicts["Basel"], "accepted, overruled by dana's own statement (u2)")
        self.assertEqual(verdicts["Zurich"], "accepted, replaced by a later utterance")  # ordinary supersession
        view, evidence = self.view()
        self.assertIn("overruled by dana's own statement (u2)", dreamrag.report(dreamrag.rows(self.db, "group"), view, evidence))

    def test_a_dream_archives_overruled_hearsay_with_its_reason_and_forgetting_brings_it_back(self):
        self.dana()
        self.hearsay("2026-11-20", "Basel")
        before, _ = self.view()
        dreamrag.dream(self.db, "group", BINARY, force=True)
        after, evidence = self.view()
        self.assertEqual(dreamrag.snapshot(after), dreamrag.snapshot(before))  # the memory holds the same
        self.assertIn("overruled by dana's own statement (u2)", self.verdicts()["Basel"])
        self.assertIn("archived when the memory dreamed", self.verdicts()["Basel"])
        for source in {r["source"] for r in dreamrag.rows(self.db, "group") if r["value"] in ("Zurich", "Bern")}:
            memory.forget(self.db, "group", source, "wrong", BINARY)  # forgetting resets the archive
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Basel"]})

    def test_same_day_own_conflict_stays_a_conflict_and_hearsay_that_day_is_overruled(self):
        self.dana()
        self.say("Actually I live in Olten.", "dana", "2026-09-10", {"subject": "dana", "slot": "lives_in", "value": "Olten", "quote": "I live in Olten"})
        self.hearsay("2026-09-10", "Basel")
        view, _ = self.view()
        self.assertEqual(view["clarify"], [{"about": "dana", "slot": "lives_in"}])
        self.assertIn("overruled", self.verdicts()["Basel"])

    def test_hearsay_still_adds_to_a_many_valued_slot(self):
        self.say("I like tea.", "dana", "2026-09-01", {"subject": "dana", "slot": "likes", "value": "tea", "quote": "I like tea"})
        self.say("Dana likes jazz.", "bob", "2026-09-02", {"subject": "dana", "slot": "likes", "value": "jazz", "quote": "Dana likes jazz"})
        self.assertEqual(sorted(self.view()[0]["people"]["dana"]["likes"]), ["jazz", "tea"])  # authority: one-value slots only

    def test_the_speaker_is_case_folded_so_an_own_statement_is_recognised(self):
        self.say("I moved to Bern.", "Dana", "2026-09-10", {"subject": "dana", "slot": "lives_in", "value": "Bern", "quote": "I moved to Bern"})
        self.hearsay("2026-11-20", "Basel")
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Bern"]})

    def test_impossible_and_future_dates_are_refused(self):
        for date in ("2026-13-45", "2026-02-30", "2099-01-01"):
            with self.assertRaises(ValueError, msg=date):
                self.say("Dana lives in Basel.", "bob", date, {"subject": "dana", "slot": "lives_in", "value": "Basel", "quote": "Dana lives in Basel"})
            FakeModel.replies.clear()
        self.assertEqual(dreamrag.rows(self.db, "group"), [])  # nothing entered the journal

    def test_forgetting_the_own_statement_lets_hearsay_count_again(self):
        self.dana()
        self.hearsay("2026-11-20", "Basel")
        for source in {r["source"] for r in dreamrag.rows(self.db, "group") if r["value"] in ("Zurich", "Bern")}:
            memory.forget(self.db, "group", source, "wrong", BINARY)
        self.assertEqual(self.view()[0]["people"]["dana"], {"lives_in": ["Basel"]})

    def test_procedures_versions_unclear_and_gaps(self):
        step = lambda k, t, q: {"kind": "step", "procedure": "renew_permit", "position": k, "text": t, "quote": q}
        self.say("To renew the permit, first fill in the form, then pay the fee.", "alice", "2026-09-01",
                 step(1, "fill in the form", "first fill in the form"), step(2, "pay the fee", "then pay the fee"))
        self.assertEqual(self.view()[0]["procedures"]["renew_permit"]["steps"],
                         [{"step": 1, "text": "fill in the form"}, {"step": 2, "text": "pay the fee"}])
        self.say("Now: step one log in, step three print it.", "alice", "2026-09-05",
                 step(1, "log in", "step one log in"), step(3, "print it", "step three print it"))
        entry = self.view()[0]["procedures"]["renew_permit"]
        self.assertEqual(([s["text"] for s in entry["steps"]], entry["missing"]), (["log in", "print it"], [2]))
        self.say("No, step one is to call the office.", "bob", "2026-09-05", step(1, "call the office", "step one is to call the office"))
        self.assertTrue(self.view()[0]["procedures"]["renew_permit"]["unclear"])  # two descriptions, same date

    # ---- 2 · ANSWER ----
    def test_route_1_exact_answers_from_the_rules_with_sources_from_the_proof(self):
        self.dana()
        trace = self.ask("Where does Dana live?", {"kind": "fact", "person": "dana", "slot": "lives_in"})
        self.assertEqual((trace["route"], trace["outcome"], trace["answer"], trace["sources"]),
                         ("exact", "answered", "Dana lives_in: Bern (from the rules).", ["u2"]))
        self.assertEqual([c["purpose"] for c in trace["model_calls"]], ["interpret"])  # no answer model
        self.assertIn('dr#route -> "exact"', trace["proof"])
        never = self.ask("What does Bob like?", {"kind": "list", "person": "bob", "slot": "likes"})
        self.assertEqual((never["route"], never["outcome"], never["answer"]), ("exact", "unknown", "The memory does not say."))
        self.say("Actually I live in Basel.", "dana", "2026-09-10", {"subject": "dana", "slot": "lives_in", "value": "Basel", "quote": "I live in Basel"})
        conflict = self.ask("Where does Dana live?", {"kind": "fact", "person": "dana", "slot": "lives_in"})
        self.assertEqual((conflict["outcome"], conflict["sources"]), ("conflict", ["u2", "u3"]))
        self.assertIn("asks for clarification", conflict["answer"])

    def test_contextual_mode_lets_search_try_an_unknown(self):
        self.db.execute("UPDATE memory_profiles SET schema_json=json_set(schema_json, '$.fallback', 'contextual')")
        self.say("Bob says he is into jazz lately.", "bob", "2026-09-01")
        trace = self.ask("What does Bob like?", {"kind": "list", "person": "bob", "slot": "likes"},
                         {"status": "answered", "answer": "Bob is into jazz.", "values": ["jazz"], "cites": ["u1"]})
        self.assertEqual((trace["route"], trace["outcome"], trace["citation"]), ("exact, then search", "fallback", "accepted"))

    def test_route_2_steps_without_an_answer_model(self):
        self.say("To renew the permit, first fill in the form, then pay the fee.", "alice", "2026-09-01",
                 {"kind": "step", "procedure": "renew_permit", "position": 1, "text": "fill in the form", "quote": "first fill in the form"},
                 {"kind": "step", "procedure": "renew_permit", "position": 2, "text": "pay the fee", "quote": "then pay the fee"})
        trace = self.ask("How do I renew the permit?", {"kind": "procedure", "procedure": "renew_permit"})
        self.assertEqual((trace["route"], trace["outcome"], trace["answer"], trace["sources"]),
                         ("steps", "answered", "To renew_permit: fill in the form, then pay the fee.", ["u1"]))
        self.assertEqual(len(trace["model_calls"]), 1)

    def test_route_3_search_labels_lines_reorders_and_checks_citations(self):
        self.dana()
        self.say("The plumber comes on Friday about the sink.", "alice", "2026-09-11")
        self.say("Dana's health is fine again.", "dana", "2026-09-12",
                 {"subject": "dana", "slot": "health", "value": "fine", "quote": "Dana's health is fine again"})
        trace = self.ask("Did Dana live in Zurich or in Bern?", {"kind": "open"},
                         {"status": "answered", "answer": "Dana said she moved to Bern.", "values": ["dana"], "cites": ["u2", "u9"]})
        self.assertEqual(trace["route"], "search")
        _, memory_lines = FakeModel.seen[-1]
        self.assertIn("[u2] 2026-09-10 dana: I moved to Bern last week. (rules: current:lives_in)", memory_lines)
        self.assertIn("[u1] 2026-09-01 dana: I live in Zurich. (rules: superseded:lives_in)", memory_lines)
        self.assertTrue({"u1", "u2"} <= set(trace["shown"]))
        self.assertEqual((trace["citation"], trace["uncited"]), ("rejected", ["u9"]))  # recorded, not enforced
        self.assertIn("Dana said", trace["answer"])

    def test_search_never_shows_a_withheld_sensitive_statement(self):
        self.say("Dana's health is poor.", "dana", "2026-09-12",
                 {"subject": "dana", "slot": "health", "value": "poor", "quote": "Dana's health is poor"})
        FakeModel.replies.extend([{"kind": "open", "person": "", "slot": "", "value": "", "procedure": ""},
                                  {"status": "unknown", "answer": "", "values": [], "cites": []}])
        trace = dreamrag_pipeline.answer(self.db, "group", "How is everyone's health?", BINARY, {"model": "test"},
                                         request="Tell me about the health of my friends.")
        self.assertEqual(trace["shown"], [])

    def test_the_episode_route_answers_with_the_quoted_words(self):
        self.say("I fly to Lisbon in May for a conference.", "alice", "2026-09-12")
        self.say("Alice flies to Rome.", "bob", "2026-09-13")
        FakeModel.replies.append({"episodes": [
            {"uid": "u1", "person": "alice", "topic": "trip", "detail": "Lisbon", "quote": "I fly to Lisbon in May"},
            {"uid": "u1", "person": "alice", "topic": "trip", "detail": "Porto", "quote": "I fly to Lisbon in May"},
            {"uid": "u1", "person": "alice", "topic": "trip", "detail": "Lisbon", "quote": "I fly to Lisbon soon"},
            {"uid": "u2", "person": "alice", "topic": "trip", "detail": "Rome", "quote": "Alice flies to Rome"}]})
        dream = dreamrag.dream(self.db, "group", BINARY, provider={"model": "test"}, force=True)
        self.assertEqual(dream["episodes_proposed"], 4)
        self.assertIn("[u1] 2026-09-12 alice: I fly to Lisbon in May for a conference.", FakeModel.seen[-1][1])
        reasons = sorted(dreamrag.archive_reasons(self.db, "group").values())
        self.assertEqual(reasons, ["detail not in the quote", "not the speaker's own story", "quote not found in the message"])
        trace = self.ask("What is Alice planning?", {"kind": "open", "person": "alice"}, {"pick": ["u1"]})
        self.assertEqual((trace["route"], trace["outcome"], trace["sources"]), ("episodes", "answered", ["u1"]))
        self.assertEqual(trace["answer"], 'Alice: "I fly to Lisbon in May" (u1) (from dreaming).')
        self.assertIn("Question: What is Alice planning?\nEpisodes:\n[u1] trip: I fly to Lisbon in May", FakeModel.seen[-1][1])
        none = self.ask("Does Alice have pets?", {"kind": "open", "person": "alice"}, {"pick": []},
                        {"status": "unknown", "answer": "The memory does not say.", "values": [], "cites": []})
        self.assertEqual((none["route"], none["outcome"]), ("episodes, then search", "fallback"))

    # ---- 3 · CONSOLIDATE / DREAM ----
    def test_when_at_least_50_messages_and_60_quiet_minutes(self):
        for n in range(49):
            self.say(f"Note {n} about the weather.", "bob", None)
        self.assertFalse(dreamrag.dream(self.db, "group", BINARY, now=time.time() + 3600 * 2)["due"])  # 49 messages
        self.say("One more note.", "bob", None)
        self.assertFalse(dreamrag.dream(self.db, "group", BINARY, now=time.time() + 30 * 60)["due"])  # not quiet enough
        self.assertTrue(dreamrag.dream(self.db, "group", BINARY, now=time.time() + 61 * 60)["dreamed"])
        self.assertEqual(dreamrag.dream(self.db, "group", BINARY, now=time.time() + 3 * 3600)["new_utterances"], 0)

    def test_archive_outdated_and_rejected_keeps_a_same_day_contradiction(self):
        self.dana()  # Zurich is outdated
        self.say("Actually I live in Basel. Carol likes tea.", "dana", "2026-09-10",
                 {"subject": "dana", "slot": "lives_in", "value": "Basel", "quote": "I live in Basel"},
                 {"subject": "carol", "slot": "likes", "value": "tea", "quote": "Carol likes tea"})  # rejected
        before, _ = self.view()
        dreamed = dreamrag.dream(self.db, "group", BINARY, force=True)
        after, evidence = self.view()
        self.assertEqual(dreamrag.snapshot(after), dreamrag.snapshot(before))  # what the memory holds stays the same
        self.assertEqual(sorted(evidence["archived"].values()), ["outdated", "rejected"])
        self.assertEqual(after["clarify"], [{"about": "dana", "slot": "lives_in"}])  # the contradiction stays active
        self.assertIn("dr#Archived[dr#archive -> \"outdated\"; dr#of -> u1", evidence["files"]["archive.fx"])
        self.assertEqual(dreamed["archived"], 2)
        bern = next(r["source"] for r in dreamrag.rows(self.db, "group") if r["value"] == "Bern")
        memory.forget(self.db, "group", bern, "wrong", BINARY)  # forgetting resets the archive
        self.assertEqual(self.view()[1]["archived"], {})

    def test_a_dream_that_would_change_the_memory_archives_nothing(self):
        memory.initialize(self.db, "history", {"kind": "dreamrag", "people": ["alice"], "keys": {"lives_in": "single"},
                                               "derived": {"lived_in": "earlier homes"},
                                               "extension": "?X[lived_in -> ?V] <- ?M:dr#Memory[dr#about -> ?X; "
                                                            "dr#value -> ?V; dr#superseded -> true]."}, BINARY)
        binding = memory.bind(self.db, "history", None, BINARY)
        for n, (goal, quote, value) in enumerate([("Alice lives in Zurich.", "Alice lives in Zurich", "Zurich"),
                                                  ("Alice moved to Bern.", "Alice moved to Bern", "Bern")]):
            memory.remember(self.db, {"id": f"h{n}", "goal": goal}, f"c{n}", binding,
                            {"key": "lives_in", "value": value, "quote": quote}, BINARY, about="alice")
        with self.assertRaisesRegex(ValueError, "would change what the memory holds"):
            dreamrag.dream(self.db, "history", BINARY, force=True)
        self.assertEqual(dreamrag.archived(self.db, "history"), {})

    # ---- migration ----
    def test_a_dreamrag_lite_profile_is_migrated_when_read(self):
        memory.initialize(self.db, "family", SCHEMA, BINARY)
        binding = memory.bind(self.db, "family", None, BINARY)
        memory.remember(self.db, {"id": "t1", "goal": "Alice lives in Zurich."}, "c1", binding,
                        {"key": "lives_in", "value": "Zurich", "quote": "Alice lives in Zurich"}, BINARY, about="alice")
        old = dreamrag.POLICY.read_text().replace("dr#", "lite#") + "\n// as released in November\n"
        stored = json.loads(memory.profile_row(self.db, "family", BINARY)["schema_json"])
        legacy = stored | {"kind": "dreamrag-lite", "extension": "?X[home -> ?V] <- ?X[lives_in -> ?V] AND ?X:lite#Person.",
                           "derived": {"home": "where someone lives"}}
        self.db.execute("UPDATE memory_profiles SET schema_json=?, policy=?, policy_hash=? WHERE name='family'",
                        (json.dumps(legacy), old, memory.digest(old)))
        binding = memory.bind(self.db, "family", None, BINARY)
        self.assertEqual(binding["kind"], "dreamrag")
        row = memory.profile_row(self.db, "family", BINARY)
        self.assertIn("dr#Person", json.loads(row["schema_json"])["extension"])
        self.assertEqual(row["policy_hash"], memory.digest(dreamrag.POLICY.read_text()))
        change = self.db.execute("SELECT payload FROM memory_changes WHERE profile='family' AND kind='migration'").fetchone()
        self.assertEqual(json.loads(change[0])["from_policy_sha256"], memory.digest(old))
        self.assertEqual(memory.project(self.db, binding, BINARY)[0]["people"]["alice"], {"lives_in": ["Zurich"], "home": ["Zurich"]})

    def test_the_former_table_name_is_renamed(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE memory_lite_claims (id TEXT PRIMARY KEY, about TEXT NOT NULL)")
        db.execute("INSERT INTO memory_lite_claims VALUES('claim_1', 'alice')")
        memory.tables(db)
        self.assertEqual(db.execute("SELECT about, basis FROM dreamrag_claims").fetchall(), [("alice", None)])


class RetrievalTests(unittest.TestCase):
    def test_lost_in_the_middle_puts_the_best_at_both_ends(self):
        self.assertEqual(dreamrag_retrieval.lost_in_the_middle([1, 2, 3, 4, 5]), [1, 3, 5, 4, 2])

    def test_mmr_follows_the_lecture_example(self):
        """VL07: relevance d1 .9, d2 .8, d3 .6, d4 .5; d2 is almost a copy of d1. MMR picks d1, d3, d2."""
        v = {"u1": [1.0, 0.0, 0.0], "u2": [0.9, (1 - 0.81) ** 0.5, 0.0], "u3": [0.2, 0.0, (1 - 0.04) ** 0.5],
             "u4": [0.4, 0.0, (1 - 0.16) ** 0.5]}
        picked = dreamrag_retrieval.mmr([("u1", 0.9), ("u2", 0.8), ("u3", 0.6), ("u4", 0.5)], v, pick=3)
        self.assertEqual([d for d, _ in picked], ["u1", "u3", "u2"])

    def test_the_hash_embedding_finds_shared_words(self):
        a, b = dreamrag_retrieval.hash_embed("I like opera."), dreamrag_retrieval.hash_embed("I really like opera!")
        self.assertAlmostEqual(dreamrag_retrieval.cosine(a, a), 1.0)
        self.assertGreater(dreamrag_retrieval.cosine(a, b), 0.5)
        self.assertEqual(dreamrag_retrieval.retrieve("tomato soup", {"u1": "Alice moved to Bern"}),
                         [("u1", 0.0)])  # nothing shared: a score of 0, still a candidate (threshold 0)

    def test_the_forgetting_curve_weights_old_messages_down(self):
        same = dreamrag_retrieval.hash_embed("Alice lives in Bern")
        hits = dreamrag_retrieval.search(dreamrag_retrieval.hash_embed("Alice Bern"), {"u1": same, "u2": same},
                                         dates={"u1": "2025-01-01", "u2": "2026-11-30"}, today="2026-12-01", strength=30)
        self.assertEqual([k for k, _ in hits], ["u2", "u1"])


class UpgradeAgentTests(unittest.TestCase):
    setUp, task, contexts, config = (DreamRAGAgentTests.setUp, DreamRAGAgentTests.task, DreamRAGAgentTests.contexts,
                                     DreamRAGAgentTests.config)

    def test_steps_reach_the_next_task_and_every_request_is_a_message(self):
        goal = "To renew my parking permit I first fill in the online form and then pay the fee."
        task = self.task(goal, [{"contract": {"mode": "answer", "paths": []},
                                 "action": {"kind": "remember_step", "procedure": "parking_permit", "step": "1",
                                            "text": "fill in the online form", "quote": "first fill in the online form"}},
                                {"kind": "remember_step", "procedure": "parking_permit", "step": "2", "text": "pay the fee",
                                 "quote": "then pay the fee"},
                                {"kind": "finish", "text": "Noted."}],
                         memory_profile="family", allow_memory_write=True)
        result = run(self.db, self.path, task, BINARY)
        self.assertEqual(result["status"], "completed", result.get("stderr"))
        names = [a["name"] for a in self.config(task)["tool_manifest"]["actions"]]
        self.assertTrue({"remember_step", "ask_memory"} <= set(names))
        chatter = self.task("The plumber comes on Friday about the leaking sink.",
                            [{"contract": {"mode": "answer", "paths": []}, "action": {"kind": "finish", "text": "OK"}}],
                            memory_profile="family", allow_memory_write=True)
        self.assertEqual(run(self.db, self.path, chatter, BINARY)["status"], "completed")
        spoken = dreamrag.utterances(self.db, "family")
        self.assertEqual([(u["uid"], u["speaker"]) for u in spoken], [("u1", "me"), ("u2", "me")])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM dreamrag_vectors").fetchone()[0], 2)
        question = self.task("How do I renew the parking permit?",
                             [{"contract": {"mode": "answer", "paths": []}, "action": {"kind": "finish", "text": "Form, fee."}}],
                             memory_profile="family")
        self.assertEqual(run(self.db, self.path, question, BINARY)["status"], "completed")
        shown = self.contexts(question)[0]["memory"]
        self.assertEqual([s["text"] for s in shown["procedures"]["parking_permit"]["steps"]],
                         ["fill in the online form", "pay the fee"])
        self.assertNotIn("passages", shown)  # retrieval belongs to route 3 of ask_memory
        # Without write permission a request is not recorded.
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM memory_sources WHERE task=?", (question,)).fetchone()[0], 0)

    def test_a_task_recorded_with_a_lite_manifest_keeps_it(self):
        self.assertEqual(catalog._with_dreamrag(catalog.manifest(), 5)["version"], "praxis-actions-8+memory-lite-5")
        catalog.validate_pinned(catalog._with_dreamrag(catalog.manifest(), 5))
        catalog.validate_pinned(catalog._with_dreamrag(catalog.manifest(), 6))


if __name__ == "__main__":
    unittest.main()
