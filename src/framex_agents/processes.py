"""Background processes: operator-registered commands the model starts, polls and stops (spec sections 2 and 4).

A background process is a child of the task's host process (the `_host` subprocess of the engine). Its Handle
lives in an in-memory registry keyed by (task, process ID) and is mirrored by the journal table
`background_processes`. One daemon collector thread per process drains its output into the spool (Handle.wait);
everything that touches the database runs on the host's main thread (refresh, poll, stop, shutdown).

`start` passes the same gates as `run` (commands.prelaunch at effect time; native rules in
policies/processes.fx on the plan receipt) plus `background: true` and at most three running processes.
The `start` reply is written once the process passed the go-gate (launch returned). Process IDs are p1, p2, ...
per task and never reused. A process is tainted like a run (model-authored files at start time, or network
used); its changed files are journalled when it ends (event command_run with its `process` ID), so
model_effects sees them. That list spans the process's lifetime (concurrent changes by runs, the model or the
user are attributed to it), so a process end never clears a file (record_end clear=False).

Supervision (Task 7): each collector polls the task's stop control (should_stop through its own read-only
connection) and cancels its process; the handle's deadline enforces max_seconds (SIGTERM, SIGKILL after 2 s).
supervise() records ended processes on each host request. At the end of the host (normal end, stop, failure)
end_task stops every process of the task that still runs and records it (reason "task ended"). Every process
end is journalled with a reason: "stop" (the model), "stop control" (the user's stop), "max_seconds" or
"task ended". A row still running without a live entry in this process belongs to a host that died before
it recorded the end: mark_lost marks it lost and journals the snapshot difference since its start as tainted
changes (like resolve does for an uncertain run). The finish gate and the progress guard for empty polls are
native (policies/processes.fx).
"""
import json
import os
from pathlib import Path
import threading
import time

POLL_BYTES = 65536
MAX_RUNNING = 3
DEFAULT_MAX_SECONDS = 600
ID_LIMIT = 16
STOP_WAIT = 60  # seconds stop waits for the collector; a slower stop leaves the process counted as running
# The engine kills its group (and this host) at the execution deadline. A start needs this much time left
# (pre-flight, go-gate, reply); a stop waits at most until this margin before the deadline.
START_MARGIN = 15
STOP_MARGIN = 5

# (task, process ID) -> Entry; one host process serves one task, so this holds that task's processes.
_REGISTRY = {}


def tables(db):
    db.executescript("""
      -- One row per started background process. read_offset is the absolute spool offset up to which the
      -- model has polled its output; rows are kept as evidence.
      CREATE TABLE IF NOT EXISTS background_processes (
        task TEXT NOT NULL, id TEXT NOT NULL, call TEXT NOT NULL, command TEXT NOT NULL, started REAL NOT NULL,
        state TEXT NOT NULL, exit_code INTEGER, ended REAL, spool TEXT, read_offset INTEGER NOT NULL DEFAULT 0,
        tainted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(task,id), UNIQUE(task,call));
    """)


def gate(policy):
    """For tasks with background processes, granted also requires fileProcessClear (policies/processes.fx):
    file changes wait while a workspace-code process runs in an untrusted workspace."""
    from .commands import GATED
    if policy.count(GATED) != 1:
        raise ValueError("assistant policy has no single command-gated granted rule to gate for processes")
    return policy.replace(GATED, GATED[:-2] + "; fileProcessClear -> true].")


def offered(binding):
    """True when a selected command may run in the background (the task then gets start, poll and stop)."""
    return any(item["descriptor"].get("background") for item in (binding or {}).get("commands", {}).values())


def enabled(config):
    manifest = config.get("tool_manifest") or {}
    return str(manifest.get("version", "")).endswith("+processes-1")


class Entry:
    def __init__(self, **state):
        self.__dict__.update(state)
        self.receipt = self.error = None
        self.log = []
        self.recorded = False
        self.stop_requested = False
        self.reason = None  # set by whoever asked the process to end: "stop" or "task ended"
        self.done = threading.Event()
        # The stop control (runtime.stopped); start() replaces it with a read-only reader of the task's control.
        self.should_stop = lambda: False
        self.close_reader = lambda: None


def _collect(entry):
    try:
        entry.receipt = entry.handle.wait(entry.should_stop)
    except BaseException as exc:  # SupervisorLost or a runner failure: the row becomes lost
        entry.error = exc
    finally:
        try:
            if entry.token is not None:
                entry.log = entry.proxy.release(entry.token)
        finally:
            try:
                entry.close_reader()
            except Exception:
                pass
            if entry.spool is not None:
                entry.spool.close()
            entry.done.set()


def _row(db, task, process):
    if not isinstance(process, str) or len(process) > ID_LIMIT:
        return None
    return db.execute("SELECT * FROM background_processes WHERE task=? AND id=?", (task, process)).fetchone()


def _settle(db, row, entry):
    """Journal the end of a collected process (main thread): state, exit code, reason and its changed files."""
    from . import commands
    if entry.recorded:
        return
    if entry.error is not None or entry.receipt is None:
        record = _row(db, row["id"], entry.id)
        if record is not None:
            _journal_lost(db, row, record, entry.reason or "the collector failed: " + type(entry.error).__name__)
        entry.recorded = True
        return
    result, _ = entry.receipt
    state = "stopped" if result.get("cancelled") or result.get("timed_out") else "exited"
    code = commands.exit_code(result)
    if result.get("timed_out"):
        reason = "max_seconds"
    elif result.get("cancelled"):
        # A cancel nobody in this host requested came from the collector's should_stop: the stop control.
        reason = entry.reason or "stop control"
    else:
        reason = "exited"
    # Taint was measured at the start; a model change during the lifetime (a confirmed write, edit or restore,
    # or a tainted run) may have been read or executed by the process since, so it taints the process too.
    entry.tainted = entry.tainted or _model_change_since(db, entry.started)

    def update(db):
        # Only a running row ends here; one already recorded (lost by a supervisor) keeps its end and no second
        # end event is journalled (raising rolls the event back).
        if db.execute("UPDATE background_processes SET state=?, exit_code=?, ended=? WHERE task=? AND id=? AND state='running'",
                      (state, code, time.time(), row["id"], entry.id)).rowcount != 1:
            raise _AlreadyRecorded()
    try:
        entry.tainted, entry.used = commands.record_end(db, row, entry.call, entry.command, entry.argv, entry.before, result,
                                                        entry.tainted, entry.log, then=update, clear=False, process=entry.id,
                                                        lifetime=True, reason=reason, state=state,
                                                        seconds=round(float(result.get("seconds", 0)), 3))
    except _AlreadyRecorded:
        pass
    entry.recorded = True


class _AlreadyRecorded(Exception):
    """The row's end was recorded elsewhere first."""


def _journal_lost(db, row, record, reason):
    """Mark a running row lost and journal, in the same transaction, the workspace difference since its start
    as tainted changes (its end was not observed, so everything that changed meanwhile counts as its output,
    as resolve does for an uncertain run)."""
    from . import commands
    from .runtime import event, transaction
    changes, note = commands.changes_since_intention(db, row["id"], record["call"])
    effects = commands.resolution_effects(row["workspace"], changes) if changes is not None else []
    with transaction(db):  # joins a caller's transaction (service recovery and stop)
        if db.execute("UPDATE background_processes SET state='lost', ended=? WHERE task=? AND id=? AND state='running'",
                      (time.time(), row["id"], record["id"])).rowcount != 1:
            return False
        event(db, row["id"], "command_run", {
            "call": record["call"], "command": record["command"], "process": record["id"], "lost": True,
            "lifetime": True, "tainted": True, "network_used": False, "reason": reason, "state": "lost",
            "changed": effects, "changed_count": len(effects), "note": note,
            "scope": "the host ended before it recorded this process's end; the difference between the snapshot at "
                     "its start and the workspace now is journalled as its tainted output (it may include changes by "
                     "others)"})
    return True


def _model_change_since(db, moment):
    """A model effect recorded at or after moment, in any task of this state database (fails closed like
    commands.model_effects): a confirmed file change, or a tainted or network-using run or process end."""
    from .commands import CHANGE_TOOLS
    for request, reply in db.execute("SELECT request, reply FROM calls WHERE reply IS NOT NULL AND started >= ?", (moment,)):
        if json.loads(request)["tool"] in CHANGE_TOOLS and json.loads(reply).get("ok"):
            return True
    for (payload,) in db.execute("SELECT payload FROM events WHERE kind='command_run' AND created >= ?", (moment,)):
        value = json.loads(payload)
        if value.get("tainted", True) or value.get("network_used", False):
            return True
    return False


def code_running(row):
    """True while a process of this task that runs workspace code is still running in this host."""
    return any(task == row["id"] and not entry.recorded and entry.descriptor.get("runs_workspace_code")
               for (task, _), entry in _REGISTRY.items())


def network_running(row):
    """IDs of this task's processes that run in this host and whose command has allowed_hosts (Ruling 11): what
    they download is model-authored, so while they run a code run or start needs trust like model-authored files."""
    return sorted(entry.id for (task, _), entry in _REGISTRY.items()
                  if task == row["id"] and not entry.recorded and entry.descriptor.get("allowed_hosts"))


def download_question(ids, workspace):
    import shlex
    return ("This command runs workspace code while a background process that uses the network is running "
            f"({', '.join(ids)}); the files it downloads are model-authored, and this workspace is not trusted. If you "
            f"trust this workspace, run framex-agents trust {shlex.quote(str(Path(workspace).resolve()))} and ask again; "
            "otherwise stop the process and review or remove its files first.")


def refresh(db, row):
    """Record every process of the task whose collector has finished (it exited, timed out or was stopped)."""
    for (task, _), entry in list(_REGISTRY.items()):
        if task == row["id"] and entry.done.is_set() and not entry.recorded:
            _settle(db, row, entry)


def _state(db, row, record):
    """The row's state; a running row without a live entry in this host belongs to an earlier host: lost."""
    if record["state"] == "running" and (row["id"], record["id"]) not in _REGISTRY:
        _journal_lost(db, row, record, "the host that started it ended before recording its end")
        return "lost"
    return record["state"]


def _reason(db, task, process):
    """The reason journalled with the process's end, or None while it runs."""
    for (payload,) in db.execute("SELECT payload FROM events WHERE task=? AND kind='command_run' ORDER BY seq DESC", (task,)):
        value = json.loads(payload)
        if value.get("process") == process:
            return value.get("reason")
    return None


def supervise(db, task):
    """On each host request: record ended processes (exited, max_seconds, or cancelled by the stop control,
    which each collector polls itself) and, once the task is stopped, request the stop of every process."""
    from .runtime import stopped, task_row
    if not any(key[0] == task for key in _REGISTRY):
        return
    if stopped(db, task):
        _request_all(task, None)
    refresh(db, task_row(db, task))


def _request_all(task, reason, grace=None):
    """Request the stop of every running process of the task at once (each stop waits in its own thread).
    grace shortens the SIGTERM-to-SIGKILL wait of these handles (task end must finish before the engine ends
    the host, 2 s after its last request)."""
    for (owner, _), entry in list(_REGISTRY.items()):
        if owner != task or entry.done.is_set() or entry.stop_requested:
            continue
        if grace is not None:
            entry.handle.kill_grace = grace
        entry.stop_requested = True
        if entry.reason is None:
            entry.reason = reason

        def request(entry=entry):
            try:
                entry.handle.stop()
            except BaseException:
                pass  # the collector holds the error; _settle records the process as lost
        threading.Thread(target=request, name="stop-" + str(entry.id), daemon=True).start()


# SIGTERM-to-SIGKILL grace at task end: the engine ends its host 2 s after the last request, so the host must
# kill, drain and record within that window.
END_GRACE = 0.8
CRASHED = "the host ended before recording its end (crash or kill)"


def mark_lost(db, task, reason=CRASHED):
    """Rows of the task still running without a live entry in this process: their host died (crash, kill, or
    the engine ended it before it could record the end) and its watchdogs ended the processes. Marks them lost
    and journals what changed since each start. Returns the count."""
    return len(_mark_lost(db, task, reason))


def _mark_lost(db, task, reason):
    from .runtime import task_row
    row = task_row(db, task)
    marked = []
    for record in db.execute("SELECT * FROM background_processes WHERE task=? AND state='running'", (task,)).fetchall():
        if (task, record["id"]) not in _REGISTRY and _journal_lost(db, row, record, reason):
            marked.append(record["id"])
    return marked


def after_host(db, task):
    """After the task's engine and host ended (runtime.run): rows still running were not recorded by the host
    (the engine ends it 2 s after the last request); they are gone with it. Marks them lost (reason "task
    ended"), journals a processes_ended summary for them and returns their count."""
    from .runtime import event, transaction
    marked = _mark_lost(db, task, "task ended")
    if marked:
        with transaction(db):
            event(db, task, "processes_ended", {"processes": [
                {"process": process, "state": "lost", "reason": "task ended"} for process in marked]})
    return len(marked)


def end_task(db, task):
    """Task end (host exit on every path): stop every process of the task this host still runs, record each
    (reason "task ended" unless an earlier stop gave one), mark rows no live entry holds as lost, and journal
    the processes that ended with the task (event processes_ended). Proxy tokens are released by the
    collectors. Returns [{process, state, reason}]."""
    from .runtime import event, task_row
    try:
        row = task_row(db, task)
    except ValueError:
        return []
    from .runtime import stopped
    running_before = {r["id"] for r in db.execute("SELECT id FROM background_processes WHERE task=? AND state='running'", (task,))}
    _request_all(task, "stop control" if stopped(db, task) else "task ended", grace=END_GRACE)
    for (owner, _), entry in list(_REGISTRY.items()):
        if owner != task:
            continue
        if entry.done.wait(STOP_WAIT) and not entry.recorded:
            try:
                _settle(db, row, entry)
            except Exception:
                pass  # mark_lost below or a later run records it
    for key in [key for key in _REGISTRY if key[0] == task]:
        if _REGISTRY[key].recorded:
            del _REGISTRY[key]
    mark_lost(db, task, "task ended")
    ended = []
    for record in db.execute("SELECT id, state FROM background_processes WHERE task=? ORDER BY started", (task,)).fetchall():
        if record["id"] in running_before:
            # A process whose end could not be awaited (STOP_WAIT) is pending: a later run records it lost.
            state = "pending" if record["state"] == "running" else record["state"]
            ended.append({"process": record["id"], "state": state, "reason": _reason(db, task, record["id"])})
    if ended:
        with db:
            event(db, task, "processes_ended", {"processes": ended})
    return ended


def running(db, row):
    refresh(db, row)
    return sum(1 for (task, _), entry in _REGISTRY.items() if task == row["id"] and not entry.recorded)


def measurement(db, row, config, proposal):
    """Host observations for start, poll and stop; policies/processes.fx decides."""
    result = {}
    kind = proposal.get("kind")
    if kind in ("run", "start"):
        from .commands import trusted
        item = config["commands"]["commands"].get(proposal.get("command"))
        if kind == "start":
            result["commandBackground"] = bool(item and item["descriptor"].get("background"))
            result["runningProcesses"] = running(db, row)
        # A network command's outputs are model-authored (spec section 9); a running workspace-code process could
        # execute them at once, so such a run or start waits like a file change (policies/processes.fx).
        result["networkCommand"] = bool(item and item["descriptor"].get("allowed_hosts"))
        refresh(db, row)
        result["codeProcessRunning"] = code_running(row)
        result["processWorkspaceTrusted"] = trusted(db, row["workspace"]) is not None
        downloading = network_running(row)
        result["networkProcessRunning"] = bool(downloading)
        if downloading:
            result["downloadTrustQuestion"] = download_question(downloading, row["workspace"])
    elif kind in ("poll", "stop"):
        result["processKnown"] = _row(db, row["id"], proposal.get("process")) is not None
    elif kind in ("finish", "response"):
        # The finish gate (a grounded "answer" response becomes a finish natively).
        result["runningProcesses"] = running(db, row)
    elif kind in ("write", "edit", "restore"):
        from .commands import trusted
        refresh(db, row)
        result["codeProcessRunning"] = code_running(row)
        result["workspaceTrusted"] = trusted(db, row["workspace"]) is not None
    return result


def start(db, row, config, call, parameters):
    from . import command_runner, commands
    from .runtime import Refused
    item, argv, before, _, tainted, relevant = commands.prelaunch(db, row, config, parameters)
    descriptor = item["descriptor"]
    if not descriptor.get("background"):
        raise Refused("this command cannot run in the background; the process was not started")
    if running(db, row) >= MAX_RUNNING:
        raise Refused(f"at most {MAX_RUNNING} background processes run at a time; the process was not started")
    left = commands.remaining_seconds()
    if left is not None and left < START_MARGIN:
        raise Refused(f"not enough time is left in this execution to start a background process ({max(0, int(left))} s "
                      f"left, {START_MARGIN} s needed); the process was not started")
    trust_id = commands.recheck_trust(db, row["workspace"], relevant)
    with db:
        db.execute("INSERT OR REPLACE INTO run_snapshots VALUES(?,?,?,?)", (row["id"], call, commands.encode(before), time.time()))
    spool, proxy, token, network = commands.open_io(db, row, call, config["commands"], descriptor)
    started = time.time()  # changes from now on may reach the process: _settle checks them
    seconds = descriptor.get("max_seconds", DEFAULT_MAX_SECONDS)
    lifeline = os.environ.get("PRAXIS_LIFELINE_FD")
    state_dir = commands.state_dir(db)
    try:
        handle = command_runner.launch(item, argv, row["workspace"], before=before,
                                       protected=[state_dir] if state_dir else [],
                                       deny_read=commands.denials(db, row, config["commands"], parameters),
                                       lifeline_fd=int(lifeline) if lifeline is not None else None,
                                       network=network, spool=spool, deadline_seconds=seconds)
    except BaseException:
        if spool is not None:
            spool.close()
        if token is not None:
            proxy.release(token)
        raise
    entry = Entry(handle=handle, call=call, descriptor=dict(descriptor, timeout_seconds=seconds), started=started, command=parameters["command"], argv=argv, before=before, tainted=tainted,
                  used=False, proxy=proxy, token=token, spool=spool, id=None)
    try:
        entry.should_stop, entry.close_reader = commands._stop_reader(db, row["id"])
    except Exception:
        pass  # without a reader, supervise() and end_task still stop it on the next host request or at the end
    # The collector drains the pipes from now on, so a chatty process never blocks on a full pipe.
    entry.thread = threading.Thread(target=_collect, args=(entry,), name="process-" + call, daemon=True)
    entry.thread.start()
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            count = db.execute("SELECT COUNT(*) FROM background_processes WHERE task=?", (row["id"],)).fetchone()[0]
            entry.id = f"p{count + 1}"
            db.execute("INSERT INTO background_processes VALUES(?,?,?,?,?,?,NULL,NULL,?,0,?)",
                       (row["id"], entry.id, call, entry.command, started, "running",
                        str(spool.path) if spool is not None else None, int(tainted)))
            db.commit()
        except BaseException:
            db.rollback()
            raise
    except BaseException:
        handle.stop()  # never leave an unrecorded process running
        entry.done.wait(30)
        raise
    _REGISTRY[(row["id"], entry.id)] = entry
    evidence = {"command": entry.command, "descriptor_sha256": item["sha256"], "argv": argv, "tainted": tainted,
                "trustId": trust_id, "max_seconds": seconds, "sandbox": handle.kind, "limits": handle.limits,
                "network": dict(handle.network),
                **({"denied_paths": list(handle.denied_paths)} if handle.denied_paths else {}),
                **({"ipc_sockets": True} if handle.ipc_sockets else {}),
                "scope": "started past the go-gate; poll reads its output, stop ends it; its changed files are "
                         "recorded when it ends (journal event command_run with this process ID). That list spans the "
                         "process's lifetime, so changes made meanwhile by runs, the model or the user are attributed "
                         "to it; a process end never clears a file's model-authored status"}
    return {"process": entry.id, "state": "running"}, evidence


def _read(path, offset):
    """(text, next offset, total, truncated): at most POLL_BYTES UTF-8 bytes of new output, decoded with
    replacement. A separate Spool instance has its own lock description, so it excludes the collector's writes."""
    from .spool import Spool
    if not path or not Path(path).exists():
        return "", offset, offset, False
    spool = Spool(path)
    try:
        limit = POLL_BYTES
        while True:
            value = spool.read(offset, limit)
            text = value["data"].decode("utf-8", "replace")
            excess = len(text.encode()) - POLL_BYTES
            if excess <= 0 or limit <= 1:
                return text, value["offset"], value["total"], value["truncated"]
            limit = max(1, limit - excess)  # tag prefixes and replacement characters took the room
    finally:
        spool.close()


def poll(db, row, config, call, parameters):
    from .runtime import Refused
    refresh(db, row)
    record = _row(db, row["id"], parameters.get("process"))
    if record is None:
        raise Refused("Choose a process started in this task.")
    state = _state(db, row, record)
    text, offset, total, truncated = _read(record["spool"], record["read_offset"])
    with db:
        db.execute("UPDATE background_processes SET read_offset=? WHERE task=? AND id=?", (offset, row["id"], record["id"]))
    code = record["exit_code"] if state == "exited" and record["exit_code"] is not None else 0
    return ({"state": state, "exit_code": code, "output": text, "offset": offset, "total_bytes": total,
             "truncated": bool(truncated)},
            {"process": record["id"], "command": record["command"], "from_offset": record["read_offset"],
             "reason": _reason(db, row["id"], record["id"]) if state != "running" else None,
             "scope": "new output since the previous poll of this process, at most 64 KiB, tagged [out]/[err]; "
                      "truncated means older output had already left the 1 MiB spool"})


def stop(db, row, config, call, parameters):
    from . import commands
    from .runtime import Refused
    refresh(db, row)
    record = _row(db, row["id"], parameters.get("process"))
    if record is None:
        raise Refused("Choose a process started in this task.")
    entry = _REGISTRY.get((row["id"], record["id"]))
    evidence = {"process": record["id"], "command": record["command"]}
    if entry is not None and not entry.recorded:
        def request():
            try:
                entry.handle.stop()
            except BaseException:
                pass  # the collector holds the error; _settle records the process as lost
        if not entry.stop_requested:  # one stop request per process; a repeated stop only waits again
            entry.stop_requested = True
            if entry.reason is None:
                entry.reason = "stop"
            threading.Thread(target=request, name="stop-" + record["id"], daemon=True).start()
        # The wait ends STOP_MARGIN before the execution deadline, so this reply is written before the engine
        # ends the host; a stop that cannot finish in time reports running instead of becoming uncertain.
        left = commands.remaining_seconds()
        wait = STOP_WAIT if left is None else max(0.0, min(STOP_WAIT, left - STOP_MARGIN))
        if not entry.done.wait(wait):
            # Not collected in time: it stays counted and journalled as running; a later stop or the host exit
            # records its end, its proxy token and its changed files.
            note = (f"the stop was requested but the process had not ended after {STOP_WAIT} s; it still counts as running"
                    if wait == STOP_WAIT else
                    f"the stop was requested but the process had not ended after {wait:.1f} s, the time left before the "
                    "execution deadline; it still counts as running and the task end records it")
            return {"process": record["id"], "state": "running", "exit_code": 0}, dict(
                evidence, stopped_now=False, note=note)
        _settle(db, row, entry)
        evidence["stopped_now"] = True
    else:
        evidence["stopped_now"] = False
    record = _row(db, row["id"], record["id"])
    state = _state(db, row, record)
    evidence["reason"] = _reason(db, row["id"], record["id"]) if state != "running" else None
    if entry is not None and entry.receipt is not None:
        result, receipt_evidence = entry.receipt
        shaped, receipt_evidence = commands.shape(result, receipt_evidence, entry.descriptor)
        evidence.update(receipt_evidence, receipt=shaped, cancelled=bool(result.get("cancelled")), tainted=entry.tainted,
                        network=dict(receipt_evidence.get("network", {}), used=entry.used,
                                     connections=entry.log[:commands.CONNECTIONS_SHOWN], connections_total=len(entry.log)))
    elif entry is not None and entry.error is not None:
        evidence["error"] = f"{type(entry.error).__name__}: {entry.error}"
    code = record["exit_code"] if state == "exited" and record["exit_code"] is not None else 0
    return {"process": record["id"], "state": state, "exit_code": code}, evidence


def shutdown(db):
    """Host exit: end_task for every task this host still holds processes for (normally only PRAXIS_TASK)."""
    for task in sorted({key[0] for key in _REGISTRY}):
        try:
            end_task(db, task)
        except Exception:
            pass  # a later run marks a still running row lost
    _REGISTRY.clear()
