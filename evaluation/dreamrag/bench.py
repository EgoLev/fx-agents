"""Run DreamRAG strategies on a dataset and record every answer, call and timing.

    uv run python evaluation/dreamrag/bench.py run --dataset M --strategy hybrid --model openai/gpt-6-luna
    uv run python evaluation/dreamrag/bench.py run --dataset S --strategy all
    uv run python evaluation/dreamrag/bench.py extract --dataset S --model openai/gpt-6-luna
    uv run python evaluation/dreamrag/bench.py report evaluation/dreamrag/runs/*.json
    uv run python evaluation/dreamrag/bench.py explain --dataset M 'alice[livesIn -> "lucerne"]'
    uv run python evaluation/dreamrag/bench.py why --dataset M 'carol[livesIn -> "zurich"]'

Replay is the default: every model call comes from recorded/calls/ and no network is
used. --live calls the model for whatever is not recorded (needs OPENROUTER_API_KEY);
--max-usd stops a live run before it spends more.
"""

import argparse
import hashlib
import json
import os
import shutil
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import datamemory  # noqa: E402
import dream  # noqa: E402
import grade  # noqa: E402
import llm  # noqa: E402
import pipeline  # noqa: E402
from dataset import PROCEDURES  # noqa: E402

from framex_agents import dreamrag_pipeline as core  # noqa: E402

ROOT = HERE.parents[1]
DATASETS = HERE / "datasets"


def binary_path(given):
    """--binary, FRAMEX_BINARY, the engine of this checkout (.venv/bin/framex), or framex on PATH."""
    built = ROOT / ".venv/bin/framex"
    return given or os.environ.get("FRAMEX_BINARY") or (str(built) if built.exists() else shutil.which("framex") or "framex")


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


class Budget(Exception):
    pass


def run(args, strategy):
    folder = DATASETS / args.dataset
    config = pipeline.Config(strategy=strategy, model=args.model, interpret=args.interpret, fallback=args.fallback,
                             embedder=args.embedder, forgetting=args.forgetting, extraction=args.extraction,
                             noise=args.noise, max_matches=args.max_matches, mode=args.mode,
                             memory=args.memory, rules=args.rules, route=args.route, dream=args.dream)
    models = llm.Models(args.mode)
    extraction_file = folder / f"extractions-{llm.slug(args.extractor)}.jsonl" if args.extraction == "llm" else None
    binary = binary_path(args.binary)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    records = []
    with pipeline.System(folder, config, binary=binary, models=models, extraction_file=extraction_file) as system:
        questions = system.questions if not args.only else [q for q in system.questions if q["type"] in args.only]
        for question in questions:
            if models.spent > args.max_usd:
                raise Budget(f"spent {models.spent:.4f} USD, above --max-usd {args.max_usd}")
            try:
                record = system.ask(question)
            except llm.NotRecorded as exc:
                record = {"qid": question["qid"], "type": question["type"], "question": question["text"],
                          "strategy": strategy, "status": "not recorded", "answer": str(exc), "model_calls": []}
            verdict, why = grade.grade(question, record) if record.get("status") != "not recorded" else ("missing", "")
            record.update(grade=verdict, grade_note=why, gold=question["gold"])
            records.append(compact(record, strategy))
            if args.verbose:
                print(f"{question['qid']:>4} {question['type']:<9} {verdict:<9} {str(record.get('answer'))[:90]}")
        build = system.build
    result = {"schema": "dreamrag-run-1", "started": started, "dataset": system.meta, "config": dict(config),
              "extractor": args.extractor if args.extraction == "llm" else None,
              "engine": {"binary_hash": file_hash(binary), "path": os.path.relpath(binary, ROOT)},
              "prompts": {k: file_hash(core.PROMPT_DIR / f"{v}.txt") for k, v in pipeline.PROMPTS.items()},
              "rules": {str(name): file_hash(pipeline.resolve(name)) for name in
                        [config["memory"], "dataset-profile.fx", *config["rules"], config["route"]]},
              "build": build, "questions": records, "summary": summarise(records, build)}
    return result


def compact(record, strategy):
    """Long lists of shown ids are stored as count, first and last (the citation check has
    already used the full list)."""
    shown = record.get("shown")
    if isinstance(shown, list) and len(shown) > 60:
        note = ("every line from first to last in order" if strategy == "full-history" else
                "ids of the memory lines shown (summaries and recent lines); only count, first and last are stored")
        record["shown"] = {"count": len(shown), "first": shown[0], "last": shown[-1], "note": note}
    return record


def summarise(records, build):
    graded = [r for r in records if r.get("grade") != "missing"]
    by_type = {}
    for r in graded:
        t = by_type.setdefault(r["type"], {"correct": 0, "abstained": 0, "wrong": 0})
        t[r["grade"]] += 1
    calls = [c for r in graded for c in r.get("model_calls", [])]
    costs = [c["cost_usd"] for c in calls]
    per_question_cost = [sum(c["cost_usd"] or 0 for c in r.get("model_calls", [])) for r in graded]
    latency = [sum(c["latency_ms"] or 0 for c in r.get("model_calls", [])) for r in graded if r.get("model_calls")]
    build_calls = build.get("model_calls", [])
    return {
        "questions": len(records), "graded": len(graded), "missing": len(records) - len(graded),
        "correct": sum(r["grade"] == "correct" for r in graded),
        "abstained": sum(r["grade"] == "abstained" for r in graded),
        "wrong": sum(r["grade"] == "wrong" for r in graded),
        "by_type": by_type,
        "model_calls": len(calls),
        "input_tokens": sum(c["input_tokens"] or 0 for c in calls),
        "output_tokens": sum(c["output_tokens"] or 0 for c in calls),
        "tokens_missing": sum(c["input_tokens"] is None for c in calls),
        "cost_usd": round(sum(x for x in costs if x is not None), 6),
        "cost_missing": sum(x is None for x in costs),
        "cost_per_question_usd": round(statistics.mean(per_question_cost), 6) if per_question_cost else None,
        "build_cost_usd": round(sum(c["cost_usd"] or 0 for c in build_calls), 6),
        "build_calls": len(build_calls),
        "model_latency_ms_median": round(statistics.median(latency), 1) if latency else None,
        "framex_ms_median": round(statistics.median([r.get("framex_ms") or 0 for r in graded]), 2) if graded else None,
        "context_tokens_median": statistics.median([r["context_tokens"] for r in graded if r.get("context_tokens")])
        if any(r.get("context_tokens") for r in graded) else None,
        "citations": {v: sum(r.get("citation") == v for r in graded) for v in ("accepted", "rejected", "none")},
        "routes": {k: sum(r.get("route") == k for r in graded) for k in sorted({str(r.get("route")) for r in graded})},
        "errors": sum(r.get("status") == "error" for r in graded),
    }


def name_of(args, strategy):
    parts = [args.dataset, strategy, llm.slug(args.model)]
    if strategy in ("rules", "hybrid") and args.interpret == "gold":
        parts.append("goldq")
    if strategy in ("similarity", "hybrid") and args.embedder != "hash":
        parts.append(llm.slug(args.embedder))
    if strategy in ("rules", "hybrid") and args.extraction != "gold":
        parts.append(f"x-{args.extraction}" + (f"-{llm.slug(args.extractor)}" if args.extraction == "llm" else ""))
    if args.fallback != "strict" and strategy == "hybrid":
        parts.append(args.fallback)
    if args.forgetting and strategy in ("similarity", "hybrid"):
        parts.append(f"forget{args.forgetting:g}")
    if strategy in ("rules", "hybrid") and (args.memory != "dreamrag.fx" or args.rules or args.route != "dreamrag-route.fx"):
        parts.append("custom-" + "-".join(Path(f).stem for f in [args.memory, *args.rules, args.route]
                                           if Path(f).name not in ("dreamrag.fx", "dreamrag-route.fx")))
    if strategy in ("rules", "hybrid") and args.dream:
        parts.append("dream-" + llm.slug(args.dream))
    return "_".join(parts) + ".json"


def cmd_run(args):
    strategies = pipeline.STRATEGIES if args.strategy == "all" else [args.strategy]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for strategy in strategies:
        result = run(args, strategy)
        path = out / name_of(args, strategy)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
        s = result["summary"]
        print(f"{path.name}: correct {s['correct']}/{s['graded']} abstained {s['abstained']} wrong {s['wrong']} "
              f"cost {s['cost_usd']:.4f} USD (+ build {s['build_cost_usd']:.4f}) calls {s['model_calls']}"
              + (f" MISSING {s['missing']}" if s["missing"] else ""))


def cmd_extract(args):
    """Record a model's extraction of every utterance, then compare it with the gold rows."""
    folder = DATASETS / args.dataset
    utterances, _, _ = datamemory.load_dataset(folder)
    models = llm.Models(args.mode)
    system = core.extract_prompt(core.DATASET_SLOTS[:4], list(PROCEDURES))
    path = folder / f"extractions-{llm.slug(args.model)}.jsonl"
    def one(u):
        if models.spent > args.max_usd:
            raise Budget(f"spent {models.spent:.4f} USD, above --max-usd {args.max_usd}")
        output, receipt = models.call("extract", args.model, system, f"Speaker: {u['speaker']}\nUtterance: {u['text']}",
                                      pipeline.PROMPTS["extract"])
        rows = output.get("rows", []) if isinstance(output, dict) and isinstance(output.get("rows"), list) else []
        rows = [r for r in rows if isinstance(r, dict)]
        return receipt, json.dumps({"uid": u["uid"], "rows": rows, "error": receipt["error"]}, ensure_ascii=False)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        done = list(pool.map(one, utterances))  # in utterance order
    receipts, lines = [d[0] for d in done], [d[1] for d in done]
    path.write_text("\n".join(lines) + "\n")
    got = datamemory.recorded_rows(path)
    print(json.dumps(compare_extraction(utterances, got) | {
        "calls": len(receipts), "cost_usd": round(sum(r["cost_usd"] or 0 for r in receipts), 6),
        "errors": sum(bool(r["error"]) for r in receipts), "file": str(path.relative_to(HERE))}, indent=1))


def key(row):
    if row.get("kind") == "step":
        return ("step", str(row.get("procedure")), str(row.get("position")), grade.norm(row.get("text", "")))
    return ("fact", str(row.get("subject")), str(row.get("slot")), grade.norm(row.get("value", "")))


def compare_extraction(utterances, got):
    gold = {(u["uid"],) + key(r) for u in utterances for r in u["gold_rows"]}
    proposed = {(uid,) + key(r) for uid, rows in got.items() for r in rows}
    hit = gold & proposed
    return {"gold_rows": len(gold), "proposed_rows": len(proposed), "matching": len(hit),
            "precision": round(len(hit) / len(proposed), 3) if proposed else None,
            "recall": round(len(hit) / len(gold), 3) if gold else None,
            "quotes_not_verbatim": sum(1 for u in utterances for r in got.get(u["uid"], [])
                                       if str(r.get("quote", "")) not in u["text"])}


def cmd_trace(args):
    """explain: the proof of a fact back to its utterances; why: what blocks a fact."""
    folder = DATASETS / args.dataset
    utterances, _, _ = datamemory.load_dataset(folder)
    extraction_file = folder / f"extractions-{llm.slug(args.extractor)}.jsonl" if args.extraction == "llm" else None
    rows = datamemory.extraction(utterances, args.extraction, path=extraction_file)
    rules = datamemory.default_rules(pipeline.resolve(args.memory), [pipeline.resolve(f) for f in args.rules])
    stored = None
    if args.dream:  # the trace runs over the dreamed memory: what is archived and the episodes
        stored = dream.load_or_build(folder, rows, binary=binary_path(args.binary), rule_files=rules,
                                     model=None if args.dream == "rules" else args.dream, models=llm.Models("replay"),
                                     max_matches=args.max_matches)
    with datamemory.Memory(folder, rows, binary=binary_path(args.binary), max_matches=args.max_matches,
                           rules=rules, dream=stored) as memory:
        result = memory.client.explain(args.fact) if args.command == "explain" else memory.client.why_not(args.fact)
    print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=1))


def cmd_report(args):
    rows = []
    for path in args.files:
        data = json.loads(Path(path).read_text())
        s, c = data["summary"], data["config"]
        rows.append((data["dataset"]["size"], c["strategy"], c["model"].split("/")[-1], s["correct"], s["abstained"],
                     s["wrong"], s["graded"], s["cost_per_question_usd"], s["build_cost_usd"],
                     s["model_latency_ms_median"], s["framex_ms_median"], s["context_tokens_median"],
                     "{accepted} / {rejected} / {none}".format(**s["citations"]), Path(path).name))
    print("| size | strategy | model | correct | abstained | wrong | n | USD/question | build USD | model ms (median) "
          "| FrameX ms (median) | context tokens (median) | citations accepted / rejected / none | run |")
    print("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for r in sorted(rows):
        print("| " + " | ".join("–" if v is None else (f"{v:.5f}" if isinstance(v, float) and v < 1 else str(v))
                                for v in r) + " |")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dataset", default="S", choices=("S", "M", "L"))
    r.add_argument("--strategy", default="hybrid", choices=pipeline.STRATEGIES + ("all",))
    r.add_argument("--model", default="openai/gpt-6-luna")
    r.add_argument("--interpret", default="model", choices=("model", "gold"))
    r.add_argument("--fallback", default="strict", choices=("strict", "contextual"))
    r.add_argument("--embedder", default="hash")
    r.add_argument("--forgetting", type=float, help="MemoryBank strength S in days (off when absent)")
    r.add_argument("--extraction", default="gold", choices=("gold", "noisy", "llm"))
    r.add_argument("--extractor", default="openai/gpt-6-luna", help="model whose recorded extraction --extraction llm uses")
    r.add_argument("--noise", type=float, default=0.15)
    r.add_argument("--max-matches", type=int, help="raise the engine's match budget (needed for L)")
    r.add_argument("--only", nargs="*", help="question types to run")
    r.add_argument("--memory", default="dreamrag.fx",
                   help="the memory rules (the agent's policies/dreamrag.fx, or a copy of it to change)")
    r.add_argument("--rules", nargs="*", default=[], help="further rule files composed after the memory rules")
    r.add_argument("--route", default="dreamrag-route.fx", help="the router rules (policies/dreamrag-route.fx or a copy)")
    r.add_argument("--dream", help="dream before answering: 'rules' (consolidation only) or a model id "
                                   "(also episodes); see dream.py")
    r.add_argument("--out", default=str(HERE / "runs"))
    r.add_argument("-v", "--verbose", action="store_true")
    e = sub.add_parser("extract")
    e.add_argument("--dataset", default="S", choices=("S", "M", "L"))
    e.add_argument("--model", default="openai/gpt-6-luna")
    e.add_argument("--workers", type=int, default=8, help="parallel calls while recording")
    for p in (r, e):
        p.add_argument("--binary")
        p.add_argument("--live", dest="mode", action="store_const", const="live", default="replay")
        p.add_argument("--refresh", dest="mode", action="store_const", const="refresh")
        p.add_argument("--max-usd", type=float, default=2.0, help="stop a live run above this spend")
    for name, text in (("explain", "the proof of a fact, back to its utterances"), ("why", "what blocks a fact")):
        t = sub.add_parser(name, help=text)
        t.add_argument("fact", help="for example 'alice[livesIn -> \"lucerne\"]'")
        t.add_argument("--dataset", default="S", choices=("S", "M", "L"))
        t.add_argument("--extraction", default="gold", choices=("gold", "noisy", "llm"))
        t.add_argument("--extractor", default="openai/gpt-6-luna")
        t.add_argument("--memory", default="dreamrag.fx")
        t.add_argument("--rules", nargs="*", default=[])
        t.add_argument("--max-matches", type=int)
        t.add_argument("--dream", help="trace over the dream store ('rules' or the dreaming model)")
        t.add_argument("--binary")
    rp = sub.add_parser("report")
    rp.add_argument("files", nargs="+")
    args = parser.parse_args()
    {"run": cmd_run, "extract": cmd_extract, "report": cmd_report, "explain": cmd_trace,
     "why": cmd_trace}[args.command](args)


if __name__ == "__main__":
    main()
