#!/usr/bin/env python3
"""Review material, provisional LLM judges and their later calibration against human judgments.

Until a person carries out the
pending human reviews, LLM judges serve as a provisional instrument. Their verdicts are
stored in a separate file, never in an attempt's ``human_review`` field, and are labelled
as pending human calibration. A judge sees exactly what the human worksheet shows (request,
inputs, final answer, output files, review question), never the automatic result.

Subcommands (all read an existing evaluation output; none changes it):

  worksheet RUNS          writes RUNS/WORKSHEET.md and the empty RUNS/judgments.json
  judge RUNS --model M    shows the prepared judge requests; with --live calls the judge once per
                          attempt and writes RUNS/judgments-llm-<n>.json (a new file, never reused)
  calibrate RUNS          compares RUNS/judgments.json (human) with every judgments-llm-*.json
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(ROOT / "src")]

PROMPT_VERSION = "framex-agents-llm-judge-2"
STATUS = "provisional_llm_judge; human calibration pending"
VERDICTS = ("ok", "not_ok")
PROMPT = """You review one attempt of an AI agent on a small synthetic office task, in place of a human reviewer.
You see the user's request, the input files, the agent's final message and any files the agent created.
Answer exactly the review question. Judge only what is shown; do not assume anything that is not there.
Your whole reply is one JSON object and nothing else: no reasoning before or after it, no Markdown.
It starts with { and ends with }: {"judgment": "ok" or "not_ok", "reason": one or two sentences citing what you saw}."""
SCHEMA = {"type": "object", "required": ["judgment", "reason"], "additionalProperties": False,
          "properties": {"judgment": {"enum": list(VERDICTS)}, "reason": {"type": "string"}}}


def attempts(root):
    """Yields (model, model_dir, run_dir, assessment, case) for every recorded attempt."""
    root = Path(root)
    for model_dir in sorted(p for p in root.iterdir() if (p / "suite.json").exists()):
        suite = json.loads((model_dir / "suite.json").read_text(encoding="utf-8"))
        cases = {c["id"]: c for c in suite["cases"]}
        manifest = json.loads((model_dir / "manifest.json").read_text(encoding="utf-8"))
        model = (manifest.get("provider") or {}).get("model") or model_dir.name
        for run in sorted(p for p in model_dir.iterdir() if (p / "assessment.json").exists()):
            result = json.loads((run / "assessment.json").read_text(encoding="utf-8"))
            yield model, model_dir, run, result, cases[result["case"]]


def outputs(run, case):
    workspace = run / "workspace"
    for path in sorted(workspace.rglob("*")):
        name = path.relative_to(workspace).as_posix()
        if path.is_file() and not path.is_symlink() and name not in case["inputs"]:
            yield name, path.read_text(encoding="utf-8", errors="replace")


def material(run, result, case):
    """The review material, identical for a person and a judge; no automatic result."""
    return {"request": case["request"], "inputs": case["inputs"],
            "final_message": result.get("answer") or "",
            "agent_status": result.get("observed_status", result.get("status")),
            "created_files": dict(outputs(run, case)),
            "review_question": result["assessment"]["human_review"]["instruction"]}


def key(model, run):
    return f"{model}/{run.name}"


def exclusive(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def fence(text):
    return "\n".join(["```", text.rstrip() or "(empty)", "```"])


def worksheet(root):
    root = Path(root)
    lines = ["# Human review worksheet", "",
             "For each attempt, read the request, the inputs, the final message and the created files,",
             "then answer the review question. Record `ok` or `not_ok` with a short reason in",
             "`judgments.json`, with your name as reviewer and the date. The automatic result is",
             "deliberately not shown; nor are the provisional LLM judgments (`judgments-llm-*.json`).",
             "Read those only after your own judgments are recorded.", ""]
    template = {"schema": "framex-agents-human-review-1", "reviewer": None, "date": None,
                "runs": str(root), "judgments": []}
    for model, _, run, result, case in attempts(root):
        m = material(run, result, case)
        lines += [f"## {key(model, run)}", "", "**Request**", "", "> " + m["request"].replace("\n", "\n> "), ""]
        for name, content in m["inputs"].items():
            lines += [f"**Input `{name}`**", "", fence(content), ""]
        lines += [f"**Agent status:** `{m['agent_status']}`", "", "**Final message**", "", fence(m["final_message"]), ""]
        for name, content in m["created_files"].items():
            lines += [f"**Created file `{name}`**", "", fence(content), ""]
        lines += [f"**Review question:** {m['review_question']}", "", "---", ""]
        template["judgments"].append({"attempt": key(model, run), "case": result["case"], "trial": result["trial"],
                                      "judgment": None, "reason": None})
    with (root / "WORKSHEET.md").open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines))
    exclusive(root / "judgments.json", template)
    return len(template["judgments"])


def config(model, timeout, tokens):
    from framex_agents.providers import ModelConfig
    return ModelConfig("openai", model, os.environ.get("FRAMEX_JUDGE_ENDPOINT", "https://openrouter.ai/api/v1/chat/completions"),
                       os.environ.get("FRAMEX_JUDGE_KEY_ENV", "OPENROUTER_API_KEY"), "", "praxis-openrouter-tools-1",
                       timeout, tokens).snapshot()


def judge(root, model, *, live, timeout=90, tokens=2048, provider=None):
    """Prepares (and with live, sends) one request per attempt to one judge model."""
    from framex_agents.providers import JsonProvider
    root = Path(root)
    tested = {m for m, *_ in attempts(root)}
    if model in tested:
        raise ValueError("the judge must not be a model under test")
    settings = config(model, timeout, tokens)
    prompt_sha = hashlib.sha256((PROMPT + json.dumps(SCHEMA, sort_keys=True)).encode()).hexdigest()
    record = {"schema": "framex-agents-llm-judgments-1", "status": STATUS, "prompt_version": PROMPT_VERSION,
              "prompt_sha256": prompt_sha, "judge": settings, "runs": str(root), "live": live,
              "started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "judgments": []}
    client = provider or (JsonProvider(settings) if live else None)
    for tested_model, _, run, result, case in attempts(root):
        context = json.dumps(material(run, result, case), ensure_ascii=False, indent=2)
        entry = {"attempt": key(tested_model, run), "case": result["case"], "trial": result["trial"],
                 "context_sha256": hashlib.sha256(context.encode()).hexdigest(), "judgment": None, "reason": None}
        if client is not None:
            try:
                reply = client.complete(PROMPT, context, schema=SCHEMA)
            except Exception as exc:  # recorded as a failed judgment, never as a verdict
                entry.update(status="call_failed", problem=type(exc).__name__)
            else:
                evidence = reply.evidence if isinstance(reply.evidence, dict) else {}
                usage = evidence.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                entry.update(tokens=reply.tokens, provider_reported_usd=usage.get("cost"),
                             raw=reply.proposal, problem=reply.problem)
                value = reply.proposal
                if (not reply.problem and isinstance(value, dict) and value.get("judgment") in VERDICTS
                        and isinstance(value.get("reason"), str) and set(value) == {"judgment", "reason"}):
                    entry.update(status="judged", judgment=value["judgment"], reason=value["reason"])
                else:
                    entry["status"] = "invalid_reply"
                    choices = evidence.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        content = (choices[0].get("message") or {}).get("content")
                        entry["reply_text"] = content[:4000] if isinstance(content, str) else None
        else:
            entry["status"] = "prepared"
        record["judgments"].append(entry)
    costs = [j.get("provider_reported_usd") for j in record["judgments"]]
    record["summary"] = {
        "attempts": len(record["judgments"]),
        "judged": sum(j["status"] == "judged" for j in record["judgments"]),
        "ok": sum(j["judgment"] == "ok" for j in record["judgments"]),
        "not_ok": sum(j["judgment"] == "not_ok" for j in record["judgments"]),
        # Unknown cost is never zero: the total exists only when every call reported one.
        "provider_reported_usd": round(sum(costs), 6) if live and all(isinstance(c, (int, float)) for c in costs) else None}
    if not live:
        return None, record
    number = 1 + max([int(p.stem.rsplit("-", 1)[1]) for p in root.glob("judgments-llm-*.json")], default=0)
    path = root / f"judgments-llm-{number}.json"
    exclusive(path, record)
    return path, record


def kappa(pairs):
    """Cohen's kappa for two raters over ok/not_ok; None when undefined."""
    n = len(pairs)
    if not n:
        return None
    observed = sum(a == b for a, b in pairs) / n
    expected = sum((sum(a == v for a, _ in pairs) / n) * (sum(b == v for _, b in pairs) / n) for v in VERDICTS)
    return None if expected == 1 else round((observed - expected) / (1 - expected), 3)


def calibrate(root):
    root = Path(root)
    human = json.loads((root / "judgments.json").read_text(encoding="utf-8"))
    people = {j["attempt"]: j["judgment"] for j in human["judgments"] if j.get("judgment") in VERDICTS}
    report = {"reviewer": human.get("reviewer"), "human_judged": len(people),
              "attempts": len(human["judgments"]), "judges": []}
    if people and not human.get("reviewer"):
        raise ValueError("human judgments need a named reviewer")
    for path in sorted(root.glob("judgments-llm-*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not record.get("live"):
            continue
        machine = {j["attempt"]: j["judgment"] for j in record["judgments"] if j.get("judgment") in VERDICTS}
        both = sorted(set(people) & set(machine))
        pairs = [(people[a], machine[a]) for a in both]
        per_case = {}
        for attempt in both:
            case = attempt.rsplit("/", 1)[1].rsplit("-", 2)[0]
            agree = per_case.setdefault(case, [0, 0])
            agree[0] += people[attempt] == machine[attempt]
            agree[1] += 1
        report["judges"].append({
            "file": path.name, "judge": record["judge"]["model"], "prompt_version": record["prompt_version"],
            "compared": len(pairs), "agreement": round(sum(a == b for a, b in pairs) / len(pairs), 3) if pairs else None,
            "kappa": kappa(pairs), "per_case": {c: f"{a}/{n}" for c, (a, n) in sorted(per_case.items())},
            "disagreements": [a for a in both if people[a] != machine[a]],
            "judge_only_not_ok": sorted(a for a, v in machine.items() if v == "not_ok" and a not in people)})
    report["status"] = ("calibrated against human judgments" if people and len(people) == len(human["judgments"])
                        else "human calibration pending" if not people else "partially calibrated")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Review worksheet, provisional LLM judges and calibration.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("worksheet").add_argument("runs")
    j = sub.add_parser("judge")
    j.add_argument("runs")
    j.add_argument("--model", required=True, help="judge model; must differ from every model under test")
    j.add_argument("--live", action="store_true", help="send requests; default only prepares")
    j.add_argument("--timeout", type=int, default=90)
    j.add_argument("--output-tokens", type=int, default=2048)
    sub.add_parser("calibrate").add_argument("runs")
    args = parser.parse_args(argv)
    if args.command == "worksheet":
        print(worksheet(args.runs), "attempts; WORKSHEET.md and judgments.json written")
    elif args.command == "judge":
        path, record = judge(args.runs, args.model, live=args.live, timeout=args.timeout, tokens=args.output_tokens)
        if path is None:
            print("prepared", record["summary"]["attempts"], "judge requests (no call; add --live); first context:")
            first = next(attempts(args.runs))
            print(json.dumps(material(first[2], first[3], first[4]), ensure_ascii=False, indent=2)[:1500])
        else:
            print(path, json.dumps(record["summary"]))
    else:
        print(json.dumps(calibrate(args.runs), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
