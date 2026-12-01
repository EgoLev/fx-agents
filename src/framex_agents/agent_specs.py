"""Agent specifications: named, operator-authored agents a principal can run with one action.

A principal may register a directory of specs (`"agents": "/abs/dir"` in service.json).
Each `NAME.json` (format framex-agents-spec-1) states what the agent does in words, the
request it sends, and the explicit per-request options (permissions, commands, skills,
steps, timeout); the rule files it relies on are listed for display. Running a spec is an
ordinary message through the same admission as any other request: a spec grants nothing
beyond the principal's ceilings. Runs are recognised by their delivery key prefix
`spec-NAME-`, so the measured cost per agent comes from the journal, never from a model.
"""
import json
from pathlib import Path
import re
import secrets

from .chatgpt import call_cost

NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
FIELDS = {"format", "name", "title", "description", "request", "options", "rules", "schedule_hint", "notes"}
OPTIONS = {"allow_write", "allow_edit", "allow_search", "allow_commands", "skill_names", "steps", "timeout",
           "token_limit", "memory_profile", "memory_keys", "allow_memory_write", "model", "allow_mcp"}


def load(root):
    specs = []
    for path in sorted(Path(root).glob("*.json")) if Path(root).is_dir() else []:
        try:
            spec = json.loads(path.read_text())
        except ValueError:
            continue
        if (not isinstance(spec, dict) or spec.get("format") != "framex-agents-spec-1" or set(spec) - FIELDS
                or not NAME.fullmatch(str(spec.get("name"))) or spec["name"] != path.stem
                or not isinstance(spec.get("request"), str) or not isinstance(spec.get("options", {}), dict)
                or set(spec.get("options", {})) - OPTIONS):
            continue
        specs.append(spec)
    return specs


def usage(db, task):
    """Reported tokens and cost of one task's model calls; unknown cost stays None."""
    tokens, cost, known, calls, model = 0, 0.0, True, 0, None
    for (payload,) in db.execute("SELECT payload FROM events WHERE task=? AND kind='result'", (task,)):
        value = json.loads(payload)
        if "propose" not in value.get("call", ""):
            continue
        evidence = value.get("reply", {}).get("evidence") or {}
        calls += 1
        tokens += evidence.get("usage_tokens") or 0
        model = (evidence.get("provider") or {}).get("model", model)
        reported = call_cost(evidence)
        if reported is None:
            known = False
        else:
            cost += reported
    span = db.execute("SELECT MIN(created), MAX(created) FROM events WHERE task=?", (task,)).fetchone()
    return {"model_calls": calls, "tokens": tokens, "usd": round(cost, 6) if known and calls else (0.0 if not calls else None),
            "seconds": round(span[1] - span[0], 1) if span[0] is not None else None, "model": model}


def stats(db, owner, name):
    # Exactly this agent's runs: "spec-NAME-" plus 16 hex digits. A LIKE "spec-NAME-%" also matched
    # every agent whose name starts with NAME- (morning-briefing took morning-briefing-fx's runs).
    rows = db.execute("SELECT id,conversation,task,state,result,created FROM service_messages WHERE owner=? AND delivery_key GLOB ? "
                      "ORDER BY seq DESC LIMIT 50", (owner, f"spec-{name}-" + "[0-9a-f]" * 16)).fetchall()
    runs = []
    for row in rows:
        result = json.loads(row["result"]) if row["result"] else {}
        entry = {"message": row["id"], "conversation": row["conversation"], "execution_status": row["state"],
                 "workflow_status": result.get("status"), "created": row["created"]}
        if row["task"]:
            entry |= usage(db, row["task"])
        runs.append(entry)
    measured = [r for r in runs if r.get("usd") is not None and r.get("model_calls")]
    total = sum(r["usd"] for r in measured)
    by_model = {}
    for r in measured:
        entry = by_model.setdefault(r.get("model") or "?", {"runs": 0, "usd": 0.0, "seconds": 0.0})
        entry["runs"] += 1; entry["usd"] += r["usd"]; entry["seconds"] += r["seconds"] or 0
    by_model = {m: {"runs": e["runs"], "usd_mean": round(e["usd"] / e["runs"], 4), "seconds_mean": round(e["seconds"] / e["runs"], 1)}
                for m, e in by_model.items()}
    return {"runs": len(runs), "recent": runs[:5], "by_model": by_model,
            "usd_total": round(total, 4), "usd_mean": round(total / len(measured), 4) if measured else None,
            "seconds_mean": round(sum(r["seconds"] or 0 for r in measured) / len(measured), 1) if measured else None,
            "tokens_mean": round(sum(r["tokens"] for r in measured) / len(measured)) if measured else None,
            "cost_unknown_runs": sum(1 for r in runs if r.get("model_calls") and r.get("usd") is None)}


def message(spec):
    return {"idempotency_key": f"spec-{spec['name']}-{secrets.token_hex(8)}", "request": spec["request"],
            "options": dict(spec.get("options", {}))}


def missing(spec, scope):
    """Readable names of what a spec asks for beyond the principal's ceilings."""
    options, names = spec.get("options", {}), []
    labels = {"allow_write": "Dateien anlegen", "allow_edit": "Dateien ändern", "allow_memory_write": "Gedächtnis schreiben"}
    for flag, label in labels.items():
        if options.get(flag) and not scope.get(flag):
            names.append(label)
    if options.get("allow_search") and not scope.get("search_provider"):
        names.append("Websuche")
    names += [f"Werkzeug {n}" for n in options.get("allow_commands") or [] if n not in scope.get("commands", [])]
    names += [f"Skill {n}" for n in options.get("skill_names") or [] if n not in scope.get("skills", [])]
    return names
