"""V5 wire values and filesystem measurements; decisions stay in native policy."""
import copy
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat

from . import grounding, tool_dialogue

VERSION = "praxis-dialogue-5"
CONTEXT = "praxis-context-12"
ADAPTER = "praxis-ollama-tools-2"
POLICY = Path(__file__).with_name("policies") / "cooperation.fx"
ACTION_PROMPT = tool_dialogue.ACTION_PROMPT + """
For a JSON output use write_json (or edit_json with permission and a read hash).
Pass the JSON document directly as value, not as an escaped text string. Numbers
must be calculated values, never expressions in strings. This serializes data;
it does not evaluate code, compute expressions or verify the answer's meaning.
If you use ordinary write/edit, JSON text must still parse strictly. A rejected
proposal has made no file change. Use its parser location and diagnostic to fix
the document; repeating the identical invalid contents stops the task.
output observations describe metadata at their recorded step. They neither read
input contents nor certify completion. The native policy handles a required
replacement without edit permission as a question. New tasks need fresh grants.
"""


def prompts():
    return {"contract": grounding.CONTRACT_PROMPT, "action": ACTION_PROMPT}


def functions(context, manifest):
    result = tool_dialogue.functions(context, manifest)
    for tool in list(result):
        function = tool["function"]
        if function["name"] not in {"write", "edit"}:
            continue
        structured = copy.deepcopy(tool)
        function = structured["function"]
        function["name"] += "_json"
        function["description"] += " For a .json path, pass the document directly as value; the host serializes it."
        parameters = function["parameters"]
        parameters["properties"].pop("text")
        parameters["properties"]["value"] = {"description": "The JSON document as a value, not encoded text."}
        parameters["required"].remove("text")
        parameters["required"].append("value")
        result.append(structured)
    return result


def normalize(proposal, phase, manifest, context):
    if phase == "action" and isinstance(proposal, dict) and proposal.get("kind") in {"write_json", "edit_json"}:
        kind = proposal["kind"].removesuffix("_json")
        fields = {"kind", "path", "value"} | ({"sha256"} if kind == "edit" else set())
        if set(proposal) != fields or not isinstance(proposal.get("path"), str) or PurePosixPath(proposal["path"]).suffix.lower() != ".json":
            return {"kind": "invalid", "text": "Use a .json path and exactly path, value (plus sha256 for edit_json)."}
        try:
            text = json.dumps(proposal["value"], ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        except (ValueError, TypeError, RecursionError):
            return {"kind": "invalid", "text": "value must be a finite JSON document within the file size bound."}
        proposal = {k: v for k, v in proposal.items() if k != "value"} | {"kind": kind, "text": text}
    result = grounding.normalize(proposal, phase, manifest, context)
    if result.get("contentValid") is False:
        text = result["text"]
        try:
            grounding.strict_json(text)
        except json.JSONDecodeError as exc:
            diagnostic = f"JSON syntax at line {exc.lineno}, column {exc.colno} (offset {exc.pos}): {exc.msg}."
            # Literal backslashes outside JSON strings often arise from encoding
            # file text twice. Diagnose only the parser's actual error location.
            if text[exc.pos:exc.pos + 2] in {"\\n", "\\r", "\\t"}:
                diagnostic += " This is a literal backslash escape outside a JSON string; use actual whitespace."
        except (ValueError, RecursionError) as exc:
            diagnostic = "Invalid strict JSON: " + (str(exc) if isinstance(exc, ValueError) else "nesting exceeds the parser bound") + "."
        result["contentError"] = diagnostic + " No file changed. Use write_json/edit_json with a direct value, or fix text; calculate numbers without expressions."
        result["contentFingerprint"] = hashlib.sha256(text.encode()).hexdigest()
    return result


def observe_outputs(workspace, contract, calls, number, *, edit_granted=False, lock=None, db=None, task=None):
    """Bounded metadata plus confirmed receipt identities, before this intention.

    No next-action choice or content repair occurs here. The caller's edit grant
    only selects truthful wording; native rules still decide whether to ask.
    A confirmed path is historical effect evidence, not a current-content claim.
    lock (locks.Lock or None): a locked output is reported as state "locked" without being inspected.
    """
    from .runtime import file_path
    effects, confirmed, run_confirmed = set(), set(), set()
    for call in calls:
        request = json.loads(call["request"])
        if request == {"tool": "_praxis_outputs", "parameters": {"number": number}}:
            break
        reply = json.loads(call["reply"]) if call["reply"] else {}
        if not reply.get("ok"):
            continue
        output = reply["output"]
        if request["tool"] in {"_praxis_write", "_praxis_edit", "_praxis_restore"}:
            effects.add((output["path"], output["sha256"]))
        if request["tool"] == "_praxis_run":
            # A file that a run ending with exit code 0 and no timeout created or changed is recorded
            # evidence; the audit checks its hash. A failed run's changes remove earlier run evidence.
            succeeded = output.get("exit_code") == 0 and output.get("timed_out") is False
            from . import commands
            for entry in commands.run_changes(db, task, call.get("name"), output):
                try:
                    resolved = file_path(workspace, entry["path"])
                except (OSError, ValueError):
                    continue
                if entry["change"] == "deleted" or not entry.get("sha256") or not succeeded:
                    run_confirmed.discard(resolved)
                else:
                    run_confirmed.add(resolved)
        if request["tool"] == "_praxis_verify" and output.get("verified") is True:
            params = request["parameters"]
            if (params["path"], params["sha256"]) in effects:
                confirmed.add(params["path"])
    # Match aliases using the same containment boundary as effects and audits.
    # This remains historical verification evidence, not a current-content hash.
    resolved_confirmed = set(run_confirmed)
    for name in confirmed:
        try:
            resolved_confirmed.add(file_path(workspace, name))
        except (OSError, ValueError):
            continue
    rows, existing = [], []
    for name in (contract or {}).get("paths", []):
        row = {"path": name, "recorded": name in confirmed}
        if lock is not None:
            from .runtime import Refused
            try:
                lock.check(name)
            except Refused:
                row["state"] = "locked"
                rows.append(row)
                continue
        try:
            path = file_path(workspace, name)
            row["recorded"] = row["recorded"] or path in resolved_confirmed
            info = path.stat()
            row["state"] = "file" if stat.S_ISREG(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else "other"
        except FileNotFoundError:
            row["state"] = "missing"
        except (OSError, ValueError) as exc:
            row.update(state="unknown", diagnostic=type(exc).__name__)
        if row["state"] == "file" and not row["recorded"]:
            existing.append(name)
        rows.append(row)
    names = ", ".join(json.dumps(p, ensure_ascii=False) for p in existing)
    # This output enters the model context, so it must not deny a granted edit.
    message = ({"note": "These required outputs already exist: " + names +
                ". Edit permission is granted: read each file and edit it with that read's SHA-256."}
               if edit_granted else
               {"question": "May I replace these existing required output files: " + names +
                "? They have been preserved. Replacement requires explicit edit permission in a new task."})
    return {"rows": rows, "unrecordedExistingCount": len(existing), **message}, {
            "step": number, "mode": "output metadata and earlier confirmed effect receipts",
            "scope": "At observation time only. Unknown is not missing. No input contents, permission, or semantic verification."}
