"""A readable summary of one task's recorded events, for the web view.

Derived only from the recorded events (model proposals, tool requests and replies); it
never adds a claim of its own. The raw record stays available unchanged.
"""
import json
import urllib.parse

from .chatgpt import call_cost

TOOLS = {"_praxis_read": "Datei lesen", "_praxis_write": "Datei schreiben", "_praxis_edit": "Datei ändern",
         "_praxis_verify": "prüfen", "_praxis_list": "Ordner auflisten", "_praxis_search": "Websuche",
         "_praxis_fetch": "Webseite lesen", "_praxis_run": "Werkzeug ausführen", "_praxis_delete": "löschen",
         "_praxis_memory": "Gedächtnis lesen", "_praxis_remember": "merken", "_praxis_delegate": "delegieren",
         "_praxis_mcp": "Anwendung abfragen (MCP)", "_praxis_skill": "Skill nutzen",
         "_praxis_why": "Gedächtnis erklären", "_praxis_forget": "vergessen",
         "_praxis_explain": "Gedächtnis erklären", "_praxis_propose_rule": "Regel vorschlagen",
         "_praxis_remember_step": "Schritt merken", "_praxis_ask_memory": "Gedächtnis fragen"}
KINDS = {"contract": "Ablaufplan", "run": "Werkzeug ausführen", "respond": "antworten", "read": "Datei lesen",
         "write": "Datei schreiben", "write_json": "JSON schreiben", "edit": "Datei ändern", "use_skill": "Skill nutzen",
         "search": "Websuche", "fetch": "Webseite lesen", "remember": "merken", "list": "Ordner auflisten",
         "blocked": "aufgeben (blockiert)", "finish": "abschliessen", "mcp_call": "Anwendung abfragen (MCP)",
         "why": "Gedächtnis erklären", "forget": "vergessen", "propose_rule": "Regel vorschlagen"}
QUIET = {"_praxis_plan", "_praxis_outputs", "_praxis_audit", "_praxis_recall", "_praxis_status", "_praxis_context"}


def summarise(db, task):
    steps, cost, tokens, cost_known, models, egress, open_calls = [], 0.0, 0, True, set(), {}, {}
    if not task:
        return {"steps": [], "model_calls": 0, "tokens": 0, "usd": None, "models": [], "egress": [], "rules": None}
    try:
        rows = db.execute("SELECT kind,payload,created FROM events WHERE task=? ORDER BY seq", (task,)).fetchall()
    except Exception:
        rows = []
    # Rule figures: every intent is a request the native FrameX policy admitted; commands that let
    # application rules decide report their decision in their output. Times are measured spans
    # between recorded events (model: request to reply, tools: intent to reply); the rest of the
    # run is FrameX control and bookkeeping.
    admitted, started, model_s, tool_s, decisions, first, last = 0, {}, 0.0, 0.0, [], None, None
    for kind, payload, created in rows:
        first = created if first is None else first
        last = created
        try:
            p = json.loads(payload)
        except ValueError:
            continue
        call = str(p.get("call", ""))
        if kind == "intent":
            admitted += 1
            started[call] = created
        elif kind == "result" and call in started:
            span = created - started.pop(call)
            if "propose" in call:
                model_s += span
            else:
                tool_s += span
                decisions.extend(rule_decision(p.get("reply") or {}))
        if kind == "intent":
            request = p.get("request") or {}
            tool, params = request.get("tool", ""), request.get("parameters") or {}
            if tool in QUIET or tool.startswith("_praxis_plan") or "propose" in str(p.get("call", "")):
                continue
            if tool == "_praxis_run":
                args = params.get("arguments") or {}
                detail = f"{params.get('command', '?')} " + (" ".join(str(v) for v in args.values()) if isinstance(args, dict) else str(args))
            elif tool == "_praxis_mcp":
                detail = f"{params.get('server', '')} · {params.get('tool', '')}"
            else:
                detail = str(params.get("name") or params.get("skill") or params.get("source") or params.get("path")
                             or params.get("query") or params.get("url") or "")
            if tool == "_praxis_search":
                egress["api.search.brave.com"] = egress.get("api.search.brave.com", 0) + 1
            if detail in (".", "./"):
                detail = "(Arbeitsordner)"
            open_calls[p.get("call")] = len(steps)
            steps.append({"type": "tool", "label": TOOLS.get(tool, tool.replace("_praxis_", "")), "detail": detail[:200]})
        elif kind == "result":
            reply, call = p.get("reply") or {}, str(p.get("call", ""))
            if "propose" in call:
                evidence = reply.get("evidence") or {}
                usage = (evidence.get("response") or {}).get("usage") or {}
                tokens += evidence.get("usage_tokens") or 0
                reported = call_cost(evidence)
                if reported is None:
                    cost_known = False
                else:
                    cost += reported
                provider = evidence.get("provider") or {}
                if provider.get("model"):
                    models.add(provider["model"])
                host = urllib.parse.urlsplit(provider.get("endpoint", "")).hostname
                if host:
                    egress[host] = egress.get(host, 0) + 1
                proposal = evidence.get("proposal") or {}
                what = proposal.get("kind") or "contract"
                where = proposal.get("path") or proposal.get("command") or proposal.get("tool") or proposal.get("name") or ""
                where = "(Arbeitsordner)" if where in (".", "./") else where
                steps.append({"type": "model", "label": "Modell schlägt vor: " + KINDS.get(what, what), "detail": str(where)[:200],
                              "ok": reply.get("ok", True) is not False, "error": None if reply.get("ok", True) else str(reply.get("error"))[:200],
                              "usd": call_cost(evidence), "tokens": evidence.get("usage_tokens")})
            elif call in open_calls:
                step = steps[open_calls.pop(call)]
                output = reply.get("output") if isinstance(reply.get("output"), dict) else {}
                step["ok"] = reply.get("ok") is True and output.get("status") not in ("rejected", "failed")
                note = output.get("decision") or output.get("status") or (None if reply.get("ok") else reply.get("error"))
                if note:
                    step["result"] = str(note)[:200]
                inner = command_model_call(reply)
                if inner:
                    step["inner"] = inner
    return {"steps": steps[-60:], "model_calls": sum(s["type"] == "model" for s in steps), "tokens": tokens,
            "usd": round(cost, 4) if cost_known and tokens else (None if not cost_known else 0.0),
            "models": sorted(models), "egress": [{"host": h, "requests": n} for h, n in sorted(egress.items())],
            "rules": {"admitted": admitted, "decisions": decisions[-8:],
                      "seconds": {"total": round(last - first, 1) if first is not None else None, "model": round(model_s, 1),
                                  "tools": round(tool_s, 1),
                                  "framex": round(max(0.0, (last - first) - model_s - tool_s), 1) if first is not None else None}}}


def command_model_call(reply):
    """A model call a command made itself (FrameX-first pipeline), as the command reports it: model and cost."""
    output = reply.get("output") if isinstance(reply.get("output"), dict) else {}
    try:
        value = json.loads(output.get("stdout") or "")
    except ValueError:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("usd"), (int, float)) or not value.get("model"):
        return None
    return {"label": "im Befehl: Modell schreibt den Text", "detail": f'{str(value["model"])[:60]}'
            + (f' · {value["tokens"]:,} Tokens'.replace(",", "'") if isinstance(value.get("tokens"), int) else ""),
            "usd": value["usd"]}


def rule_decision(reply):
    """The decision a command reports when application rules decided (its JSON output names them)."""
    output = reply.get("output") if isinstance(reply.get("output"), dict) else {}
    try:
        value = json.loads(output.get("stdout") or "")
    except ValueError:
        return []
    if not isinstance(value, dict) or not value.get("decided_by"):
        return []
    if value.get("decision"):
        return [{"by": str(value["decided_by"]).split(";")[0][:80], "decision": str(value["decision"]),
                 "problems": [str(p)[:80] for p in (value.get("problems") or [])][:4], "mode": value.get("mode"),
                 # a FrameX-first command that calls a model itself reports that call's cost
                 "usd": value["usd"] if isinstance(value.get("usd"), (int, float)) else None}]
    if value.get("state"):
        return [{"by": "MCP server rules", "decision": str(value["state"]), "problems": [], "mode": value.get("mode")}]
    return []
