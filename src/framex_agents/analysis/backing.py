"""Backed reports (spec section 6): host measurements for policies/analysis.fx.

A task that selects the command render-report treats every required output ending in .report.md as a
report; other outputs (README.md, analysis_plan.md, ...) are untouched. A report is backed when, in this
order (the first failing condition is the reason):

1. a successful render-report run in this task named it as its output: the latest such run records the
   report's hash and its provenance file's hash (from the run's changed list, where identical bytes written
   again are listed as rewritten; a file the list does not name at all, as in journals from before that kind
   or after a rewrite the runner could not see, takes its hash from the run's pre-run snapshot);
2. the report's current hash equals that recorded hash (a later write, edit, restore or other run that
   changed it makes it unbacked: "the latest effect wins");
3. the provenance file (<report>.provenance.json) equals the hash the same run recorded for it;
4. the provenance's source (*.src.md) has the hash the provenance records;
5. every results file, figure image and figure sidecar the provenance names has its recorded hash, and
   that hash is a created, changed or rewritten, hashed output of a backing run recorded anywhere in this
   state database (any task, any workspace).

Backing runs (controller ruling R11): successful runs of run-analysis or run-notebook, except runs of critic tasks
(tasks whose config has review.of, building block 3): a critic's check scripts and its re-runs of author scripts
never back a report, also when they write results/ or figures/. A successful run
(commands.successful_runs) has exit code 0, no timeout, no cancellation and a recorded ok reply; journal
events written before exit codes were recorded never count. Backing runs are usually tainted (model-written
scripts in a trusted workspace); taint does not matter here. Files the model wrote or edited never back a
report, unless an analysis run produced the same bytes. An output without a recorded hash (above the
runner's hash ceiling) does not back. Runs recorded in other state databases are unknown here.
A run after which a file with identical bytes has another device, inode, mtime or ctime lists it as rewritten,
so it backs it, also over a file the model wrote (ruling R14: backed means produced by executed code). This
includes metadata-only changes (touch, chmod, an extended attribute, a link count changed by another hard link),
also when a background process or another program made them during the run: within the R14 limit, since a
model-written script could write those bytes itself. An in-place rewrite of the same inode that leaves mtime
and ctime unchanged (coarse timestamps, inode reuse) is not seen. A model-written file that a successful
analysis run found but was not seen writing stays unbacked, and the reason says so.
Ruling R15: in such a task every contract must be a files contract naming at least one *.report.md
(contract_refusal); answer and memory contracts are refused.
Data inputs (inputs_sha256 of the results files) are checked by render-report at render time only, not here;
inputs render could not read are listed in the provenance under unchecked_inputs (ruling R21) and do not
change backing.
All hashing happens here; the rules only read reportsBacked and reportReason.
"""
import hashlib
import json
from pathlib import Path

from ..commands import WRITTEN

POLICY = Path(__file__).resolve().parent.parent / "policies" / "analysis.fx"
RENDER = "render-report"
ANALYSIS = ("run-analysis", "run-notebook")
SUFFIX = ".report.md"
PROVENANCE_VERSION = "framex-report-provenance-1"
PROVENANCE_BYTES = 8 << 20
PROMPT = ("A required *.report.md output is complete only when render-report rendered it in this task from the "
          "current *.src.md and from results and figures written by successful run-analysis or run-notebook runs; "
          "never write or edit a report, its provenance file, results/ or figures/ yourself.\n"
          # Task 6: the model cannot read render.py or the helper (they live in the analysis environment), so the
          # reference syntax and the helper's calls are stated here.
          "Analysis scripts record values with the helper: import framex_results as fr (before matplotlib); "
          "fr.inputs(\"data/x.csv\"); fr.record(\"id\", value, unit=\"proportion\"|\"percent\"|\"count\"|\"ratio\"|"
          "\"none\"|short text, ci=[low, high], ci_level=0.95, n=..., p=...); fr.save_figure(fig, \"id\", "
          "\"what the figure shows\"); fr.write() writes results/<script>.json. Ids are lower case "
          "([a-z][a-z0-9_]*). In the *.src.md never type a result number: write {{r:id}}, {{r:id|pct:1}} "
          "(proportion or percent only), {{r:id|num:2}}, {{r:id.ci|num:2}}, {{r:id.n|int}}, {{r:id.p|p}}, "
          "{{fig:id}} for a figure, or {{lit:value|reason}} for a necessary constant. Years, dates, list or heading "
          "numbering and `code` may stay; any other digit fails the render.\n")


def selected(config):
    """True when the task selected render-report (the fragment, prompt sentence and audit check apply)."""
    return RENDER in ((config or {}).get("commands") or {}).get("commands", {})


def gate(policy):
    """For tasks with render-report, granted also requires reportClear (policies/analysis.fx); applied after
    commands.gate and processes.gate, so it extends whichever command-gated granted rule is present."""
    from ..commands import GATED, extend_granted
    return extend_granted(policy, "reportClear", start=GATED[:-2])


def required_reports(contract):
    if not contract or contract.get("mode") != "files":
        return []
    return [path for path in contract.get("paths", []) if isinstance(path, str) and path.endswith(SUFFIX)]


def _canonical(workspace, relative):
    from ..runtime import file_path
    try:
        return str(file_path(workspace, relative))
    except (OSError, ValueError, TypeError):
        return None


def _current(workspace, relative):
    from ..commands import current_hash
    return current_hash(workspace, relative)


def _rendered(db, task, workspace, output_rel):
    """{canonical path: recorded sha256 or None} for the report and its provenance file, from the latest
    successful render-report run of this task that named output_rel as its output; None without such a run."""
    from ..commands import successful_runs
    target = _canonical(workspace, output_rel)
    if target is None:
        return None
    latest = None
    for owner, call, event in successful_runs(db, (RENDER,), task):
        row = db.execute("SELECT request FROM calls WHERE task=? AND name=?", (owner, call)).fetchone()
        try:
            arguments = json.loads(json.loads(row[0])["parameters"]["arguments"])
            named = _canonical(workspace, arguments["output"])
        except (TypeError, ValueError, KeyError):
            continue
        if named == target:
            latest = (call, event)
    if latest is None:
        return None
    call, event = latest
    wanted = {target: None, _canonical(workspace, output_rel + ".provenance.json"): None}
    recorded = set()
    for entry in event.get("changed", []):
        canonical = _canonical(workspace, entry.get("path"))
        if canonical in wanted:
            recorded.add(canonical)
            wanted[canonical] = entry.get("sha256") if entry.get("change") in WRITTEN else None
    missing = [path for path in wanted if path not in recorded]
    if missing:
        # Journals from before the "rewritten" kind omit a file the render rewrote with identical bytes: its
        # content is the one in the pre-run snapshot of the same run.
        stored = db.execute("SELECT snapshot FROM run_snapshots WHERE task=? AND call=?", (task, call)).fetchone()
        before = json.loads(stored[0]) if stored else {}
        for path, state in before.items():
            canonical = _canonical(workspace, path)
            if canonical in missing and isinstance(state, dict):
                wanted[canonical] = state.get("sha256")
    return wanted


def _critic_tasks(db):
    """Ids of critic tasks (config review.of): their runs never back a report."""
    return {row[0] for row in db.execute(
        "SELECT task FROM assistant_tasks WHERE json_extract(config, '$.review.of') IS NOT NULL")}


def _backing_runs(db):
    """successful_runs of the analysis commands, without the runs of critic tasks."""
    from ..commands import successful_runs
    critics = _critic_tasks(db)
    return [run for run in successful_runs(db, ANALYSIS) if run[0] not in critics]


def _analysis_hashes(db):
    return {entry["sha256"] for _, _, event in _backing_runs(db) for entry in event.get("changed", [])
            if entry.get("change") in WRITTEN and isinstance(entry.get("sha256"), str)}


def _model_written(db):
    """SHA-256 hashes the model's confirmed write, edit or restore produced (any task in this state database)."""
    from ..commands import CHANGE_TOOLS
    found = set()
    for request, reply in db.execute("SELECT request, reply FROM calls WHERE reply IS NOT NULL"):
        if json.loads(request).get("tool") not in CHANGE_TOOLS:
            continue
        reply = json.loads(reply)
        output = reply.get("output") if reply.get("ok") else None
        if isinstance(output, dict) and isinstance(output.get("sha256"), str):
            found.add(output["sha256"])
    return found


def _left_unchanged(db, digest):
    """True when a successful backing run found a file with this hash before it ran and did not record it (it did
    not touch the file; in journals from before the "rewritten" kind, it may also have rewritten identical bytes)."""
    for owner, call, event in _backing_runs(db):
        if any(entry.get("sha256") == digest for entry in event.get("changed", [])):
            continue
        stored = db.execute("SELECT snapshot FROM run_snapshots WHERE task=? AND call=?", (owner, call)).fetchone()
        if stored and any(isinstance(state, dict) and state.get("sha256") == digest
                          for state in json.loads(stored[0]).values()):
            return True
    return False


def _read(workspace, relative):
    """The bytes of a regular workspace file (at most PROVENANCE_BYTES), or None."""
    from ..runtime import file_path, read_regular
    try:
        data = read_regular(file_path(workspace, relative), PROVENANCE_BYTES)
    except (OSError, ValueError):
        return None
    return data if len(data) <= PROVENANCE_BYTES else None


def _provenance(data):
    """The parsed provenance ((source path, source sha256), [(path, sha256)] of results and figures), or None."""
    try:
        value = json.loads(data.decode("utf-8"))
        if value.get("version") != PROVENANCE_VERSION:
            return None
        source = (value["source"]["path"], value["source"]["sha256"])
        files = [(item["path"], item["sha256"]) for item in value["results"]]
        for figure in value["figures"]:
            files += [(figure["png"], figure["png_sha256"]), (figure["txt"], figure["txt_sha256"])]
        named = {path for path, _ in files}
        if any(reference.get("file") not in named for reference in value.get("references", [])):
            return None
        if not all(isinstance(text, str) for pair in [source, *files] for text in pair):
            return None
        return source, files
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError):
        return None


def report_status(db, task, workspace, output_rel):
    """{"backed": bool, "reason": str} for one required report; reason names the first failing condition
    (empty when backed)."""
    def refused(reason):
        return {"backed": False, "reason": reason}
    provenance_rel = output_rel + ".provenance.json"
    hashes = _rendered(db, task, workspace, output_rel)
    if hashes is None:
        return refused(f"{output_rel} was not rendered by render-report in this task")
    report, provenance = _canonical(workspace, output_rel), _canonical(workspace, provenance_rel)
    current = _current(workspace, output_rel)
    if current is None or current != hashes[report]:
        return refused(f"{output_rel} was changed after render-report")
    # The provenance is hashed and parsed from the same bytes.
    data = _read(workspace, provenance_rel)
    if data is None or hashlib.sha256(data).hexdigest() != hashes.get(provenance):
        return refused(f"{provenance_rel} was changed after render-report")
    parsed = _provenance(data)
    if parsed is None:
        return refused(f"{provenance_rel} is not a valid render-report provenance file")
    (source, source_hash), files = parsed
    if _current(workspace, source) != source_hash:
        return refused(f"{source} changed since render")
    produced = None
    for path, digest in files:
        if _current(workspace, path) != digest:
            return refused(f"{path} changed since render")
        produced = _analysis_hashes(db) if produced is None else produced
        if digest not in produced:
            if digest in _model_written(db) and _left_unchanged(db, digest):
                # A successful analysis run found the model's file and was not seen writing it.
                return refused(f"{path} was not produced by an analysis run: its content was last written by the "
                               "model (write/edit) and no successful analysis run was seen writing it; let the "
                               "analysis script write the file")
            return refused(f"{path} was not produced by an analysis run")
    return {"backed": True, "reason": ""}


CONTRACT_REASON = ("This task renders a report: declare at least one *.report.md output (other outputs such as "
                   "README.md may be added).")


def contract_refusal(proposal):
    """Ruling R15 (extended): in a task that selects render-report every contract must be a files contract with at
    least one *.report.md output; answer and memory contracts are refused too. The proposal becomes invalid, so the
    native invalid rule rejects it with this feedback and no contract is frozen."""
    if "contractMode" not in proposal:
        return None
    if proposal["contractMode"] == "files":
        try:
            paths = json.loads(proposal.get("contractPaths", "[]"))
        except (TypeError, ValueError):
            paths = []
        if any(isinstance(path, str) and path.endswith(SUFFIX) for path in paths):
            return None
    return {"kind": "invalid", "text": CONTRACT_REASON}


def measurement(db, task, workspace, contract, proposal):
    """Plan-receipt facts at a finish proposal (kind finish, or a grounded answer): reportsBacked, reportReason
    (the first unbacked report's reason) and one row per required report. Other proposals measure nothing."""
    from ..grounding import is_answer
    if proposal.get("kind") != "finish" and not is_answer(proposal):
        return {}
    rows, reason = [], ""
    for path in required_reports(contract):
        status = report_status(db, task, workspace, path)
        rows.append({"reportPath": path, "reportBacked": status["backed"], "reportReason": status["reason"]})
        reason = reason or status["reason"]
    return {"reportsBacked": not reason, "reportReason": reason, "rows": rows}


def audit(db, task, workspace, contract):
    """Completion-audit checks, one per required report (fresh measurement at the audit)."""
    checks = []
    for path in required_reports(contract):
        status = report_status(db, task, workspace, path)
        checks.append({"check": "backed report", "path": path, "verified": status["backed"],
                       "reason": status["reason"] or f"{path} was rendered by render-report from analysis results"})
    return checks
