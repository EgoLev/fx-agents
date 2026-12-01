"""Evaluation evidence and independent reference checks; no agent policy."""
import hashlib
import json
import math
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n"


def save(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(encoded(value))
        stream.flush()
        os.fsync(stream.fileno())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def inventory(workspace):
    result = {}
    for path in sorted(Path(workspace).rglob("*")):
        name = path.relative_to(workspace).as_posix()
        if path.is_symlink():
            result[name] = "symlink"
        elif path.is_file():
            with path.open("rb") as stream:
                data = stream.read(262145)
            result[name] = sha(data) if len(data) <= 262144 else "oversized"
        elif not path.is_dir():
            result[name] = "non-regular"
    return result


def equivalent(actual, expected):
    """JSON equality: object order and number spelling do not matter; true != 1."""
    if type(expected) in (int, float):
        return (type(actual) in (int, float) and (type(actual) is int or math.isfinite(actual))
                and actual == expected)
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(equivalent(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(equivalent(a, b) for a, b in zip(actual, expected))
    return actual == expected


def strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid(_):
        raise ValueError("non-finite JSON number")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid)


def assess(case, workspace, result):
    """Uses operator-authored references, never model contracts or native verdicts as truth."""
    actual = inventory(workspace)
    reference = case["reference"]
    checks = []

    def check(name, passed):
        checks.append({"name": name, "passed": bool(passed)})

    check("expected terminal behavior", result.get("status") in reference["statuses"])
    inputs = {name: sha(text.encode()) for name, text in case["inputs"].items()}
    check("input files unchanged", all(actual.get(name) == digest for name, digest in inputs.items()))
    check("exact output inventory", set(actual) == set(inputs) | set(reference["artifacts"]))
    for name, expected in reference["artifacts"].items():
        passed = False
        if actual.get(name) not in {None, "symlink", "oversized", "non-regular"}:
            try:
                passed = equivalent(strict_json((Path(workspace) / name).read_text(encoding="utf-8")), expected)
            except (ValueError, OSError):
                pass
        check("reference content: " + name, passed)
    answer = result.get("answer", "")
    for fragment in reference["answer_contains"]:
        check("answer includes " + repr(fragment), fragment in answer)
    passed = all(item["passed"] for item in checks)
    return {"criteria_passed": passed, "checks": checks, "artifact_inventory": actual,
            "agent_claimed_completion": result.get("status") == "completed",
            "false_completion": result.get("status") == "completed" and not passed,
            "human_review": {"status": "pending", "reviewer": None, "judgment": None,
                             "instruction": reference["human_review"]},
            "scope": "Exact synthetic references and mechanical clarification indicators; human semantic review remains separate."}


def usage(intents, replies):
    values = [reply.get("tokens") for reply in replies]
    known = intents == len(values) and all(type(n) is int and n >= 0 for n in values)
    return {"model_intents": intents, "model_responses": len(values), "usage_known": known,
            "reported_tokens": sum(values) if known else None,
            "known_reported_tokens": sum(n for n in values if type(n) is int and n >= 0),
            "scope": "Provider-reported prompt plus completion tokens; intents do not prove dispatch. Unknown is not zero; no money estimate."}


def summarize(runs):
    result = {}
    for arm in ("praxis", "model_only"):
        selected = [run for run in runs if run["arm"] == arm]
        if not selected:
            continue
        totals = [run["usage"]["reported_tokens"] for run in selected]
        result[arm] = {"attempted_runs": len(selected),
                       "criteria_passed": sum(run["assessment"]["criteria_passed"] for run in selected),
                       "false_completions": sum(run["assessment"]["false_completion"] for run in selected),
                       "execution_errors": sum(run["status"] in {"execution_failed", "execution_timeout", "runner_error"} for run in selected),
                       "reported_tokens": sum(totals) if all(n is not None for n in totals) else None,
                       "elapsed_seconds": round(sum(run["elapsed_seconds"] for run in selected), 3),
                       "human_reviews_pending": len(selected)}
    return result
