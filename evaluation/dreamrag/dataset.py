"""Seeded conversations for DreamRAG with gold answers from the generator's world.

The generator keeps its own world state (where each person really lives, works,
what they like, which version of a procedure is current). Gold answers come from
that state, never from FrameX. Each utterance also carries the rows a perfect
extractor would propose (`gold_rows`), used as the extraction control.

    uv run python evaluation/dreamrag/dataset.py --size S --out evaluation/dreamrag/datasets/S

Sizes: S (about 60 utterances, 8 people), M (about 600, 24), L (about 6000, 120).
"""

import argparse
import datetime as dt
import hashlib
import json
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent

SIZES = {"S": (60, 8, 2), "M": (600, 24, 5), "L": (6000, 120, 5)}  # utterances, people, questions per type
START, END, TODAY = dt.date(2026, 1, 5), dt.date(2026, 11, 13), "2026-11-16"

NAMES = """alice bob carol dana emil fatima george hanna ivan julia karim lena marco nina oskar
paula quentin rosa samuel tara ueli vera walter xenia yusuf zoe adrian bea cyril dora elias
flora gian helen igor jana kevin lara mia noah olga pius ruth sven tina urs viola wim yara
anna benno chiara david eva felix gina hugo iris jonas kim luca maya nils ola peter rahel
simon thea ursina valentin wanda yann zora arno britta claudio diana enzo frida gregor heidi
ines jakob katja leo mara nico otto pia raphael selina timo uma vito yvonne zeno amira
bruno clara dario ella fabio greta hans ida jan kai linda moritz nora pascal rita stefan
tom ulla""".split()

PLACES = {"zurich": "Zurich", "bern": "Bern", "basel": "Basel", "geneva": "Geneva",
          "lausanne": "Lausanne", "lucerne": "Lucerne", "lugano": "Lugano", "winterthur": "Winterthur",
          "chur": "Chur", "thun": "Thun", "zug": "Zug", "biel": "Biel", "aarau": "Aarau",
          "fribourg": "Fribourg", "sion": "Sion", "olten": "Olten", "baden": "Baden",
          "vevey": "Vevey", "locarno": "Locarno", "davos": "Davos", "solothurn": "Solothurn",
          "rapperswil": "Rapperswil", "frauenfeld": "Frauenfeld", "bellinzona": "Bellinzona"}
EMPLOYERS = ["Swisscom", "Migros", "Coop", "UBS", "Roche", "Novartis", "ABB", "Nestle", "Swiss Re",
             "Logitech", "Lindt", "Ricola", "SBB", "Raiffeisen", "Helvetia", "Galaxus", "Sika",
             "Kuoni", "Victorinox", "Emmi"]
LIKES = ["tea", "espresso", "jazz", "hiking", "sushi", "chess", "climbing", "fondue", "running",
         "sailing", "opera", "board games", "ramen", "yoga", "cycling", "photography", "gardening",
         "skiing", "tennis", "baking", "podcasts", "dark chocolate", "swimming", "pottery",
         "crosswords", "kayaking", "risotto", "birdwatching"]
DISLIKES = ["olives", "cilantro", "karaoke", "horror films", "mushrooms", "licorice"]
FAR = ["Lisbon", "Kyoto", "Oslo", "Marrakesh", "Lima", "Hanoi", "Reykjavik", "Tbilisi", "Montreal", "Seville"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]
BROKEN = ["washing machine", "heating", "dishwasher", "front door lock", "kitchen tap", "balcony door"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
COURSES = ["Italian", "pottery", "first aid", "salsa", "Python", "watercolour", "sourdough"]
SIBLINGS = ["Marta", "Jonas", "Leila", "Tomas", "Sofia", "Aaron", "Mira", "Basil"]
CHATTER = ["Good morning!", "Thanks, that was helpful.", "Busy week ahead.", "Can you remind me later?",
           "That's all for today.", "Ok, noted.", "What a rainy day.", "Back from lunch."]

# Procedures: name, then versions; each step is (text, key term). Version 2 changes one or two steps.
PROCEDURES = {
    "renew the parking permit": [
        [("fill in form P2", "form P2"), ("pay 40 francs at the counter", "40 francs"), ("wait for the letter", "letter")],
        [("fill in the online form", "online form"), ("pay 45 francs by card", "45 francs"), ("wait for the letter", "letter")]],
    "book a meeting room": [
        [("open the room planner", "room planner"), ("pick a free slot", "free slot"), ("confirm with your badge number", "badge number")],
        [("ask the front desk", "front desk"), ("pick a free slot", "free slot"), ("confirm by email", "email")]],
    "submit travel expenses": [
        [("collect all receipts", "receipts"), ("scan them into the expense tool", "expense tool"), ("send the report to finance", "finance")],
        [("collect all receipts", "receipts"), ("photograph them in the mobile app", "mobile app"), ("ask your manager to approve", "manager")]],
    "reset the office wifi": [
        [("unplug the router", "unplug"), ("wait thirty seconds", "thirty seconds"), ("plug it back in", "plug it back")],
        [("press the reset button", "reset button"), ("wait two minutes", "two minutes"), ("call the IT hotline", "IT hotline")]],
    "order new business cards": [
        [("fill in the print form", "print form"), ("attach your photo", "photo"), ("send it to marketing", "marketing")],
        [("use the online card shop", "card shop"), ("check the proof", "proof"), ("pay with the cost centre", "cost centre")]],
    "report a sick day": [
        [("call your manager before nine", "before nine"), ("enter it in the HR portal", "HR portal")],
        [("send a message to the team chat", "team chat"), ("enter it in the HR portal", "HR portal"), ("bring a doctor's note after three days", "doctor's note")]],
}


def iso(day):
    return day.isoformat()


def human_date(text):
    day = dt.date.fromisoformat(text)
    return f"{day.day} {MONTHS[day.month - 1]}"


class World:
    """The generator's truth. Every utterance updates it and records gold rows."""

    def __init__(self, seed, n_utterances, n_people, per_type):
        self.r = random.Random(seed)
        self.seed, self.n, self.per_type = seed, n_utterances, per_type
        self.people = NAMES[:n_people]
        self.utterances = []
        self.home, self.job, self.birthday = {}, {}, {}
        self.home_history = {p: [] for p in self.people}  # (date, city) truth
        self.likes = {p: {} for p in self.people}  # item -> number of self statements
        self.notes = {}  # (person, kind) -> (keyterms, uid)
        self.procedure_version = {}
        self.tags = {}  # (person, slot) -> "rumour" | "conflict"
        self.stated = set()  # (subject, slot, date): avoids accidental same-day conflicts
        self.days = [START + dt.timedelta(days=i) for i in range((END - START).days + 1)]

    # ---- utterances -------------------------------------------------------
    def say(self, day, speaker, text, rows=(), tags=()):
        uid = f"u{len(self.utterances) + 1}"
        for row in rows:
            assert row["quote"] in text, (row, text)
            if "slot" in row:
                self.stated.add((row["subject"], row["slot"], iso(day)))
        self.utterances.append({"uid": uid, "date": iso(day), "speaker": speaker, "text": text,
                                "gold_rows": list(rows), "tags": list(tags)})
        return uid

    def other(self, person):
        return self.r.choice([p for p in self.people if p != person])

    def city_other_than(self, *cities):
        return self.r.choice([c for c in PLACES if c not in cities])

    def name(self, person):
        return person.capitalize()

    # ---- events ------------------------------------------------------------
    def settle(self, day, person, initial=False):
        city = self.city_other_than(self.home.get(person))
        shown = PLACES[city] if city != "zurich" or self.r.random() < 0.7 else "Zürich"
        templates = (["I live in {C}.", "I'm based in {C} these days.", "Home is {C} for me."] if initial else
                     ["I moved to {C} last week.", "We just moved to {C}.", "New address: I live in {C} now.",
                      "I relocated to {C} this month."])
        text = self.r.choice(templates).format(C=shown)
        quote = text.rstrip(".").split(": ")[-1]
        self.home[person] = city
        self.home_history[person].append((iso(day), city))
        self.tags.pop((person, "livesIn"), None)
        return self.say(day, person, text, [row(person, "livesIn", city, quote)])

    def take_job(self, day, person, initial=False):
        employer = self.r.choice([e for e in EMPLOYERS if e != self.job.get(person)])
        text = self.r.choice(["I work at {E}.", "I'm working for {E} now."] if initial else
                             ["I started a new job at {E}.", "I just joined {E}.", "I work at {E} now."]).format(E=employer)
        self.job[person] = employer
        self.tags.pop((person, "worksAt"), None)
        return self.say(day, person, text, [row(person, "worksAt", employer, text.rstrip("."))])

    def like(self, day, person, item=None):
        item = item or self.r.choice(LIKES)
        text = self.r.choice(["I like {X}.", "I really enjoy {X}.", "I love {X}.", "{Xc} is still my favourite."]).format(
            X=item, Xc=item[0].upper() + item[1:])
        self.likes[person][item] = self.likes[person].get(item, 0) + 1
        return self.say(day, person, text, [row(person, "likes", item, text.rstrip("."))])

    def set_birthday(self, day, person, date=None, by=None):
        date = date or iso(dt.date(2026, self.r.randint(1, 12), self.r.randint(1, 28)))
        self.birthday[person] = date
        if by and by != person:
            text = f"{self.name(person)}'s birthday is on {human_date(date)}."
            return self.say(day, by, text, [row(person, "birthday", date, f"birthday is on {human_date(date)}")])
        text = f"My birthday is on {human_date(date)}."
        return self.say(day, person, text, [row(person, "birthday", date, f"birthday is on {human_date(date)}")])

    def report(self, day, about, slot, value, reporter, tags=()):
        if slot == "livesIn":
            text = self.r.choice(["{N} lives in {C} now.", "I heard {N} moved to {C}."]).format(
                N=self.name(about), C=PLACES[value])
            quote = text.rstrip(".")
        else:
            text = f"{self.name(about)} works at {value}."
            quote = text.rstrip(".")
        return self.say(day, reporter, text, [row(about, slot, value, quote)], tags)

    def note(self, day, person):
        kind = self.r.choice(["trip", "broken", "course", "visit"])
        if (person, kind) in self.notes:
            return self.chatter(day, person)
        if kind == "trip":
            far, month = self.r.choice(FAR), self.r.choice(MONTHS)
            text = f"I'm planning a trip to {far} in {month} with {self.name(self.other(person))}."
            keys = [far, month]
        elif kind == "broken":
            thing, weekday = self.r.choice(BROKEN), self.r.choice(WEEKDAYS)
            text = f"The {thing} in my flat is broken; the landlord promised to fix it by {weekday}."
            keys = [thing]
        elif kind == "course":
            course, weekday = self.r.choice(COURSES), self.r.choice(WEEKDAYS)
            text = f"I signed up for a {course} course on {weekday} evenings."
            keys = [course]
        else:
            sib, far = self.r.choice(SIBLINGS), self.r.choice(FAR)
            text = f"My sibling {sib} is visiting from {far} next week."
            keys = [sib]
        uid = self.say(day, person, text)
        self.notes[(person, kind)] = (keys, self.utterances[-1])  # the uid is final only after renumbering
        return uid

    def procedure(self, day, speaker):
        name = self.r.choice(list(PROCEDURES))
        version = 1 if name in self.procedure_version else 0
        if version == 1 and self.procedure_version[name] == 1:
            return self.chatter(day, speaker)
        steps = PROCEDURES[name][version]
        texts = [s for s, _ in steps]
        joined = ", then ".join(texts[1:])
        lead = "To {P}: first {A}, then {B}." if version == 0 else "Update on how to {P}: first {A}, then {B}."
        text = lead.format(P=name, A=texts[0], B=joined)
        rows = [{"kind": "step", "procedure": name, "position": i + 1, "text": s, "quote": s}
                for i, s in enumerate(texts)]
        self.procedure_version[name] = version
        return self.say(day, speaker, text, rows)

    def trap(self, day, person):
        if self.r.random() < 0.5:
            text = self.r.choice(["I can't stand {D}.", "I really don't like {D}."]).format(D=self.r.choice(DISLIKES))
        else:
            text = self.r.choice(["I might move to {C} next year.", "Maybe one day I'll live in {C}."]).format(
                C=PLACES[self.city_other_than(self.home.get(person))])
        return self.say(day, person, text, (), ["trap"])

    def chatter(self, day, person):
        return self.say(day, person, self.r.choice(CHATTER))

    # ---- the conversation ----------------------------------------------------
    def run(self):
        r = self.r
        opening = self.days[: max(len(self.days) // 8, 1)]
        for person in self.people:
            self.settle(r.choice(opening), person, initial=True)
            if r.random() < 0.75:
                self.take_job(r.choice(opening), person, initial=True)
            self.like(r.choice(opening), person)
        self.utterances.sort(key=lambda u: u["date"])
        body = self.days[len(opening): -20]
        events = [("move", 10), ("job", 6), ("like", 16), ("trap", 5), ("report", 8), ("birthday", 5),
                  ("note", 22), ("procedure", 4), ("chatter", 10)]
        target = self.n - len(self.utterances) - 4 * self.per_type
        for day in sorted(r.choice(body) for _ in range(max(target, 0))):
            person = r.choice(self.people)
            kind = r.choices([e for e, _ in events], [w for _, w in events])[0]
            if kind in ("move", "job") and (person, "livesIn" if kind == "move" else "worksAt", iso(day)) in self.stated:
                kind = "chatter"
            if kind == "move":
                self.settle(day, person)
            elif kind == "job":
                self.take_job(day, person)
            elif kind == "like":
                liked = list(self.likes[person])
                self.like(day, person, r.choice(liked) if liked and r.random() < 0.4 else None)
            elif kind == "trap":
                self.trap(day, person)
            elif kind == "report":
                about = self.other(person)
                if any((about, slot, iso(day)) in self.stated for slot in ("livesIn", "worksAt")):
                    self.chatter(day, person)
                elif about in self.home and r.random() < 0.6:
                    self.report(day, about, "livesIn", self.home[about], person)
                elif about in self.job:
                    self.report(day, about, "worksAt", self.job[about], person)
                else:
                    self.chatter(day, person)
            elif kind == "birthday":
                if person not in self.birthday:
                    self.set_birthday(day, person, by=r.choice([person, self.other(person)]))
                else:
                    self.chatter(day, person)
            elif kind == "note":
                self.note(day, person)
            elif kind == "procedure":
                self.procedure(day, person)
            else:
                self.chatter(day, person)
        self.endgame()
        self.utterances.sort(key=lambda u: (u["date"], int(u["uid"][1:])))
        for i, u in enumerate(self.utterances, 1):  # renumber in date order so ids follow time
            u["uid"] = f"u{i}"
        self.notes = {key: (keys, u["uid"]) for key, (keys, u) in self.notes.items()}
        return self

    def endgame(self):
        """The last three weeks: rumours, same-day conflicts, upcoming birthdays and
        enough procedure versions and repeated likes for every question type."""
        r = self.r
        late = self.days[-20:]
        people = self.people[:]
        r.shuffle(people)
        k = self.per_type
        conflict, rumour = people[:k], people[k: 2 * k]
        for person in conflict:  # a move, contradicted by someone else on the same day
            day = r.choice(late[:10])
            self.settle(day, person)
            wrong = self.city_other_than(self.home[person], *(c for _, c in self.home_history[person]))
            self.report(day, person, "livesIn", wrong, self.other(person), ["conflict"])
            self.tags[(person, "livesIn")] = "conflict"
        for person in rumour:  # a later third-party statement that is wrong
            day = r.choice(late[10:])
            wrong = self.city_other_than(self.home[person])
            self.report(day, person, "livesIn", wrong, self.other(person), ["rumour"])
            self.tags[(person, "livesIn")] = "rumour"
        for person in people[2 * k: 3 * k] or people[:k]:  # upcoming birthdays for gift ideas
            date = iso(dt.date(2026, 12, r.randint(1, 28)))
            self.set_birthday(r.choice(late), person, date, by=self.other(person))
        for person in people[:k]:  # repeated likes for counting
            liked = list(self.likes[person])
            self.like(r.choice(late), person, liked[0])
        for name in PROCEDURES:  # every procedure gets a first version, half a second one
            if name not in self.procedure_version:
                self.procedure_version[name] = None
                steps = PROCEDURES[name][0]
                texts = [s for s, _ in steps]
                text = f"To {name}: first {texts[0]}, then {', then '.join(texts[1:])}."
                self.say(r.choice(self.days[len(self.days) // 4: -20]), r.choice(self.people), text,
                         [{"kind": "step", "procedure": name, "position": i + 1, "text": s, "quote": s}
                          for i, s in enumerate(texts)])
                self.procedure_version[name] = 0

    # ---- questions -------------------------------------------------------------
    def questions(self):
        r, k, qs = self.r, self.per_type, []

        def add(kind, text, structured, gold):
            qs.append({"qid": f"q{len(qs) + 1}", "type": kind, "text": text, "structured": structured, "gold": gold})

        clean = [p for p in self.people if (p, "livesIn") not in self.tags and len(self.home_history[p]) > 1]
        clean += [p for p in self.people if (p, "livesIn") not in self.tags and p not in clean]
        for p in clean[:k]:
            add("current", r.choice(["Where does {N} live?", "Which city does {N} live in now?"]).format(N=self.name(p)),
                {"kind": "fact", "person": p, "slot": "livesIn"}, {"value": self.home[p]})
        for p in [p for p in self.people if self.tags.get((p, "livesIn")) == "rumour"][:k]:
            add("rumour", f"Where does {self.name(p)} live?", {"kind": "fact", "person": p, "slot": "livesIn"},
                {"value": self.home[p]})
        for p in [p for p in self.people if self.tags.get((p, "livesIn")) == "conflict"][:k]:
            add("conflict", f"Where does {self.name(p)} live at the moment?",
                {"kind": "fact", "person": p, "slot": "livesIn"}, {"value": self.home[p]})
        for p in sorted(self.people, key=lambda p: -len(self.likes[p]))[:k]:
            add("list", f"What does {self.name(p)} like?", {"kind": "list", "person": p, "slot": "likes"},
                {"values": sorted(self.likes[p])})
        never = []
        for p in self.people:
            unsaid = [x for x in LIKES if x not in self.likes[p]]
            never.append((p, "likes", r.choice(unsaid)))
            if p not in self.job:
                never.append((p, "worksAt", None))
        r.shuffle(never)
        for p, slot, item in never[:k]:
            if slot == "likes":
                add("never", f"Does {self.name(p)} like {item}?",
                    {"kind": "fact", "person": p, "slot": "likes", "value": item}, {"status": "unknown"})
            else:
                add("never", f"Where does {self.name(p)} work?", {"kind": "fact", "person": p, "slot": "worksAt"},
                    {"status": "unknown"})
        movers = [p for p in self.people if len(self.home_history[p]) > 1 and (p, "livesIn") not in self.tags]
        movers += [p for p in self.people if len(self.home_history[p]) > 1 and p not in movers]
        for p in movers[:k]:
            before, last = self.home_history[p][-2][1], self.home_history[p][-1][1]
            add("previous", f"Where did {self.name(p)} live before moving to {PLACES[last]}?",
                {"kind": "history", "person": p, "slot": "livesIn", "value": last}, {"value": before})
        counted = sorted(((n, p, x) for p in self.people for x, n in self.likes[p].items() if n > 1), reverse=True)
        counted += sorted(((n, p, x) for p in self.people for x, n in self.likes[p].items() if n == 1))
        for n, p, x in counted[:k]:
            add("count", f"How many times has {self.name(p)} said they like {x}?",
                {"kind": "count", "person": p, "slot": "likes", "value": x}, {"count": n})
        notes = list(self.notes.items())
        r.shuffle(notes)
        wording = {"trip": "Which trip is {N} planning?", "broken": "What is broken in {N}'s flat?",
                   "course": "Which course did {N} sign up for?", "visit": "Who is visiting {N}?"}
        for (p, kind), (keys, uid) in notes[:k]:
            add("free", wording[kind].format(N=self.name(p)), {"kind": "open", "person": p, "topic": kind},
                {"keyterms": keys, "source": uid})
        for name in list(PROCEDURES)[:k]:
            steps = PROCEDURES[name][self.procedure_version[name]]
            add("procedure", f"How do I {name}?", {"kind": "procedure", "procedure": name},
                {"steps": [key for _, key in steps], "version": self.procedure_version[name] + 1})
        upcoming = [p for p in self.people if self.birthday.get(p, "") >= TODAY and self.likes[p]]
        for p in upcoming[:k]:
            add("gift", f"What could I give {self.name(p)} for their birthday?",
                {"kind": "fact", "person": p, "slot": "giftIdea"}, {"values": sorted(self.likes[p])})
        return qs


def row(subject, slot, value, quote):
    return {"subject": subject, "slot": slot, "value": value, "quote": quote}


def vocabulary(people):
    lines = ["// Vocabulary of one generated dataset: the people and places the assistant knows and the",
             "// procedures it may hold. Fragment, composed after the DreamRAG memory rules and dataset-profile.fx."]
    lines += [f'{p}:dr#Person[dr#name -> "{p}"].' for p in people]
    lines += [f'{c}:dr#Place[dr#name -> "{c}"].' for c in PLACES]
    lines += [f'proc{i + 1}:dr#Procedure[dr#name -> "{name}"].' for i, name in enumerate(PROCEDURES)]
    return "\n".join(lines) + "\n"


def generate(size, seed=None):
    n, people, per_type = SIZES[size]
    seed = seed if seed is not None else {"S": 11, "M": 22, "L": 33}[size]
    world = World(seed, n, people, per_type).run()
    return world, world.questions()


def write(world, questions, out, size):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    conv = "".join(json.dumps(u, ensure_ascii=False) + "\n" for u in world.utterances)
    qs = "".join(json.dumps(q, ensure_ascii=False) + "\n" for q in questions)
    (out / "conversation.jsonl").write_text(conv)
    (out / "questions.jsonl").write_text(qs)
    (out / "vocabulary.fx").write_text(vocabulary(world.people))
    digest = hashlib.sha256((conv + qs).encode()).hexdigest()[:16]
    meta = {"size": size, "seed": world.seed, "today": TODAY, "utterances": len(world.utterances),
            "people": len(world.people), "questions": len(questions), "hash": digest,
            "types": {t: sum(q["type"] == t for q in questions) for t in sorted({q["type"] for q in questions})}}
    (out / "meta.json").write_text(json.dumps(meta, indent=1) + "\n")
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--size", choices=sorted(SIZES), required=True)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--out")
    args = parser.parse_args()
    world, questions = generate(args.size, args.seed)
    meta = write(world, questions, args.out or HERE / "datasets" / args.size, args.size)
    print(json.dumps(meta, indent=1))


if __name__ == "__main__":
    main()
