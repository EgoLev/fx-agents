"""DreamRAG: six memory strategies behind one question interface.

Each strategy answers a question and returns a record with the answer, the route, the memory lines shown to
the model, the citations and their verdict, every model call with its receipt and the time spent in FrameX
and retrieval. rules and hybrid are the System overview's memory: the agent's own answer core
(src/framex_agents/dreamrag_pipeline.py) with its router and routes; the other four are baselines that use
its answer model and citation check.

| Strategy | What the answer model reads |
|---|---|
| full-history | every message |
| last-k | the last 20 messages |
| summary | stacked summaries of 50-message chunks + the last 20 |
| similarity | 8 messages: top 20 by cosine, MMR, lost-in-the-middle order (search without the rules' labels) |
| rules | nothing: the router answers exact and steps questions, everything else is unknown |
| hybrid | the router: exact, steps, episodes, and search with the rules' labels for the rest |
"""
import json
import time
from pathlib import Path

import datamemory
import dream
import llm
from dataset import PROCEDURES

from framex_agents import dreamrag, dreamrag_pipeline as core, dreamrag_retrieval as retrieval

HERE = Path(__file__).resolve().parent
STRATEGIES = ("full-history", "last-k", "summary", "similarity", "rules", "hybrid")
LAST_K, CHUNK = 20, 50
PROMPTS = core.PROMPTS
DERIVED = {"giftIdea", "reminder"}  # derived slots of dataset-profile.fx: listed, never checked value by value


def resolve(name):
    """A rule file by name in this folder or the agent's policies, or a path of your own (an improvement)."""
    path = Path(name)
    for candidate in (path, HERE / name, datamemory.MEMORY_RULES.parent / name):
        if candidate.exists():
            return candidate
    return path


class Config(dict):
    DEFAULTS = {"strategy": "hybrid", "model": "openai/gpt-6-luna", "interpret": "model", "fallback": "strict",
                "embedder": "hash", "forgetting": None, "extraction": "gold", "noise": 0.15, "max_matches": None,
                "mode": "replay", "last_k": LAST_K, "pick": retrieval.PICK, "candidates": retrieval.CANDIDATES,
                "memory": "dreamrag.fx", "rules": [], "route": "dreamrag-route.fx", "dream": None}

    def __init__(self, **kw):
        unknown = set(kw) - set(self.DEFAULTS)
        if unknown:
            raise ValueError(f"unknown settings {sorted(unknown)}")
        super().__init__({**self.DEFAULTS, **kw})
        if self["strategy"] not in STRATEGIES:
            raise ValueError(f"strategy must be one of {STRATEGIES}")


class Embedder:
    """hash, or a provider's embedding model, recorded per dataset in datasets/<size>/embeddings-<model>.json and
    replayed. Live calls only with live=True."""

    def __init__(self, name="hash", store=None, live=False):
        self.name, self.live = name, live
        self.store = Path(store) if store else None
        self.cache = json.loads(self.store.read_text()) if name != "hash" and self.store and self.store.exists() else {}
        self.usage = {"prompt_tokens": 0, "cost": 0.0, "live_calls": 0}

    def vectors(self, items):
        """items: [(key, text)] -> {key: vector}"""
        if self.name == "hash":
            return {k: retrieval.hash_embed(t) for k, t in items}
        missing = [(k, t) for k, t in items if k not in self.cache]
        if missing:
            if not self.live:
                raise LookupError(f"{len(missing)} embeddings of {self.name} are not recorded; "
                                  f"run with --live to record them (first missing: {missing[0][0]})")
            service = llm.transport(self.name)
            vecs, usage = retrieval.provider_embed([t for _, t in missing], service["model"], service)
            self.usage["prompt_tokens"] += usage["prompt_tokens"]
            self.usage["cost"] += usage["cost"]
            self.usage["live_calls"] += 1
            for (k, _), v in zip(missing, vecs):
                self.cache[k] = [round(x, 4) for x in v]
            if self.store:
                self.store.write_text(json.dumps(self.cache, separators=(",", ":")))
        return {k: self.cache[k] for k, _ in items}


class Index:
    """Every message embedded once (System overview: "every message is also embedded")."""

    def __init__(self, utterances, embedder, *, forgetting=None):
        started = time.perf_counter()
        self.utterances = {u["uid"]: u for u in utterances}
        self.embedder, self.forgetting = embedder, forgetting
        self.vectors = embedder.vectors([(u["uid"], retrieval.passage(u["date"], u["speaker"], u["text"]))
                                         for u in utterances])
        self.build_ms = round((time.perf_counter() - started) * 1000, 1)

    def search(self, query_key, query, today, *, k):
        started = time.perf_counter()
        qv = self.embedder.vectors([(query_key, query)])[query_key]
        hits = retrieval.search(qv, self.vectors, k, dates={uid: u["date"] for uid, u in self.utterances.items()},
                                today=today, strength=self.forgetting)
        return hits, round((time.perf_counter() - started) * 1000, 2)


class System:
    """One dataset, one configuration. Open once, then ask questions."""

    def __init__(self, folder, config, *, binary="framex", models=None, extraction_file=None):
        self.folder, self.config, self.binary = Path(folder), config, binary
        self.utterances, self.questions, self.meta = datamemory.load_dataset(folder)
        self.today = self.meta["today"]
        self.models = models or llm.Models(config["mode"])
        self.call = llm.caller(self.models, config["model"])
        self.by_uid = {u["uid"]: u for u in self.utterances}
        self.messages = {u["uid"]: datamemory.message(u, n) for n, u in enumerate(self.utterances, 1)}
        self.build = {"model_calls": [], "framex": {}, "retrieval": {}}
        self.memory = self.router = self.index = self.summaries = None
        self.extraction_file = extraction_file

    def rule_files(self):
        return datamemory.default_rules(resolve(self.config["memory"]), [resolve(f) for f in self.config["rules"]])

    # ---- set-up ---------------------------------------------------------------------------------
    def open(self):
        s = self.config["strategy"]
        if s in ("rules", "hybrid"):
            rows = datamemory.extraction(self.utterances, self.config["extraction"], rate=self.config["noise"],
                                         path=self.extraction_file)
            stored = None
            if self.config["dream"]:  # "rules": consolidation only; a model id: also episodes
                model = None if self.config["dream"] == "rules" else self.config["dream"]
                stored = dream.load_or_build(self.folder, rows, binary=self.binary, rule_files=self.rule_files(),
                                             model=model, models=self.models, max_matches=self.config["max_matches"])
                self.build["model_calls"] += stored["calls"]
                self.build["dream"] = {"inputs": stored["inputs"], "nights": len(stored["nights"]),
                                       "dreamed_utterances": stored["dreamed"], "build_ms": stored["build_ms"],
                                       "night_ms_max": max((n["night_ms"] for n in stored["nights"]), default=None),
                                       "archived": len(stored["archived"]), "calls": len(stored["calls"])}
            self.memory = datamemory.Memory(self.folder, rows, binary=self.binary, max_matches=self.config["max_matches"],
                                            rules=self.rule_files(), dream=stored).open()
            self.build["framex"] = dict(self.memory.timings)
            self.memory_session = core.Timed(self.memory.client)
            self.router = core.Timed(core.open_router(self.binary, self.memory_session, fallback=self.config["fallback"],
                                                      episodic=s == "hybrid", route=resolve(self.config["route"]),
                                                      client=datamemory.EngineClient))
        else:  # the citation check of the baselines: the router's rules in a session of their own
            self.router = core.Timed(datamemory.EngineClient(self.binary))
            self.router.load(resolve(self.config["route"]).read_text()
                             + 'dr#config[dr#fallback -> "strict"; dr#episodic -> false].\n')
        if s in ("similarity", "hybrid"):
            name = self.config["embedder"]
            store = None if name == "hash" else self.folder / f"embeddings-{llm.slug(name)}.json"
            embedder = Embedder(name, store, live=self.config["mode"] != "replay")
            self.index = Index(self.utterances, embedder, forgetting=self.config["forgetting"])
            self.build["retrieval"] = {"embedder": name, "index_ms": self.index.build_ms,
                                       "embedding_usage": embedder.usage}
        if s == "summary":
            self.summaries = self.summarise()
        return self

    def close(self):
        if self.memory:
            self.memory.close()
        if self.router:
            self.router.client.close()

    def __enter__(self):
        return self.open()

    def __exit__(self, *args):
        self.close()

    def summarise(self):
        """Stacked summaries of 50-message chunks, made once per dataset and model."""
        out = []
        for start in range(0, len(self.utterances), CHUNK):
            chunk = self.utterances[start: start + CHUNK]
            output, receipt = self.models.call("summarize", self.config["model"], llm.prompt(PROMPTS["summarize"]),
                                               "\n".join(self.line(u["uid"]) for u in chunk), PROMPTS["summarize"])
            self.build["model_calls"].append(receipt)
            lines = output.get("summary", []) if isinstance(output, dict) else []
            out += [str(x) for x in lines if isinstance(x, (str, int, float))]
        return out

    def line(self, uid, note=""):
        return dreamrag.message_line(self.messages[uid], note)

    # ---- answering ---------------------------------------------------------------------------------
    def ask(self, question):
        s = self.config["strategy"]
        record = core.new_record(question["text"])
        record.update(qid=question["qid"], type=question["type"], strategy=s)
        started = time.perf_counter()
        if s in ("full-history", "last-k", "summary"):
            core.answer_from_lines(self.call, question["text"], self.context_lines(s), self.today, record)
            record["route"] = s
        elif s == "similarity":
            record["route"] = "search"
            core.search_and_answer(None, question["text"], self.call, self.searcher(question), self.today, record)
        else:
            it = self.interpret(record, question)
            core.answer_question(self.memory_session, self.router, question["text"], it, self.call, today=self.today,
                                 derived=DERIVED, search=self.searcher(question), qid=question["qid"], record=record,
                                 cite_always=s == "hybrid")
        if s not in ("rules", "hybrid"):
            core.check_citations(self.router, record, f"a_{question['qid']}")
            record["framex_ms"] = round(self.router.ms, 2)
            self.router.ms = 0.0
        else:
            self.memory_session.ms = self.router.ms = 0.0
        record["wall_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return record

    def context_lines(self, s):
        if s == "full-history":
            return [self.line(u["uid"]) for u in self.utterances]
        recent = [self.line(u["uid"]) for u in self.utterances[-self.config["last_k"]:]]
        if s == "last-k":
            return recent
        return ["Summary of earlier conversation:"] + self.summaries + ["Most recent lines:"] + recent

    def searcher(self, question):
        """① ② ④ of route 3 over the dataset's index, for the answer core."""
        if self.index is None:
            return None

        def search(text):
            hits, ms = self.index.search(f"q:{self.folder.name}:{question['qid']}", text, self.today,
                                         k=self.config["candidates"])
            picked = retrieval.mmr(hits, self.index.vectors, pick=self.config["pick"])
            return retrieval.lost_in_the_middle(picked), self.messages, ms
        return search

    def interpret(self, record, question):
        if self.config["interpret"] == "gold":
            st = question["structured"]
            out = {"kind": st["kind"], "person": st.get("person", ""), "slot": st.get("slot", ""),
                   "value": st.get("value", ""), "procedure": st.get("procedure", "")}
            record["interpretation"] = dict(out, source="gold (diagnostic control)")
            return out
        out, receipt = core.interpret(self.call, question["text"], core.DATASET_SLOTS, list(PROCEDURES))
        record["model_calls"].append(receipt)
        record["interpretation"] = dict(out, source="model")
        return out
