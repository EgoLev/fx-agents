"""Local durable execution around the native FrameX agent protocol."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from framex import Client
from framex.tools import model, receipt
from . import catalog

TOOLS = {spec["host_tool"] for spec in catalog.specs(catalog.manifest(with_retrieval=True)).values() if spec["host_tool"] and spec["scope"] == "workspace" and spec["effect"] != "change"} | {
    "_praxis_fixture", "_llm", "_praxis_verify", "_praxis_feedback"}
ASSISTANT_TOOLS = {"_praxis_plan", "_praxis_audit", "_praxis_recall", "_praxis_remember", "_praxis_skill", "_praxis_delegate", "_praxis_edit", "_praxis_restore", "_praxis_fetch", "_praxis_search", "_praxis_cite", "_praxis_outputs", "_praxis_find_conversations", "_praxis_mcp", "_praxis_mcp_prepare", "_praxis_mcp_commit", "_praxis_run", "_praxis_start", "_praxis_poll", "_praxis_stop", "_praxis_verdict", "_praxis_why", "_praxis_forget", "_praxis_explain", "_praxis_propose_rule", "_praxis_remember_step", "_praxis_ask_memory"}
LIMIT = 262144


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def database(path):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (
          id TEXT PRIMARY KEY, goal TEXT NOT NULL, source TEXT NOT NULL,
          source_hash TEXT NOT NULL, engine_hash TEXT NOT NULL,
          workspace TEXT NOT NULL, allowed TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS calls (
          task TEXT NOT NULL, name TEXT NOT NULL, request TEXT NOT NULL,
          reply TEXT, started REAL NOT NULL, PRIMARY KEY(task,name));
        CREATE TABLE IF NOT EXISTS assistant_tasks (task TEXT PRIMARY KEY, config TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (
          seq INTEGER PRIMARY KEY, task TEXT NOT NULL, kind TEXT NOT NULL,
          payload TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS task_controls (
          task TEXT PRIMARY KEY, stop_requested INTEGER NOT NULL, reason TEXT NOT NULL);
    """)
    from .memory import tables
    tables(db)
    from .skills import tables as skill_tables
    skill_tables(db)
    from .commands import tables as command_tables
    command_tables(db)
    from .processes import tables as process_tables
    process_tables(db)
    from .delegation import tables as delegation_tables
    delegation_tables(db)
    from .editing import tables as editing_tables
    editing_tables(db)
    from .research import tables as research_tables
    research_tables(db)
    from .search import tables as search_tables
    search_tables(db)
    from .citations import tables as citation_tables
    citation_tables(db)
    return db


def event(db, task, kind, payload):
    db.execute("INSERT INTO events(task,kind,payload,created) VALUES(?,?,?,?)",
               (task, kind, encode(payload), time.time()))


@contextmanager
def transaction(db):
    """Allow a service to atomically create a task and its queue association."""
    if db.in_transaction:
        yield
    else:
        with db:
            yield


def stopped(db, task):
    row = db.execute("SELECT stop_requested FROM task_controls WHERE task=?", (task,)).fetchone()
    return bool(row and row[0])


def stop_task(db, task, reason):
    db.execute("INSERT INTO task_controls VALUES(?,1,?) ON CONFLICT(task) DO UPDATE SET stop_requested=1,reason=excluded.reason",
               (task, reason))


def supervisor_alive():
    descriptor = os.environ.get("PRAXIS_LIFELINE_FD")
    if descriptor is None:
        return True
    try:
        return bool(os.read(int(descriptor), 1))
    except BlockingIOError:
        return True
    except (OSError, ValueError):
        return False


def task_row(db, task):
    row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
    if row is None:
        raise ValueError("unknown task")
    return row


def create(db, goal, source, binary, workspace, allowed, *, assistant=None, task_id=None):
    """task_id: a pre-generated id (a critic task names its folder review/<id>/ in its pinned configuration)."""
    if not goal.strip() or len(source.encode()) > LIMIT:
        raise ValueError("nonempty goal and source <= 256 KiB required")
    if not set(allowed) <= TOOLS | (ASSISTANT_TOOLS if assistant is not None else set()):
        raise ValueError("unknown tool capability")
    workspace = Path(workspace).resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    with Client(binary) as client:
        client.load(source)  # Syntax/semantic validation without executing tools.
    task = task_id or uuid.uuid4().hex
    with transaction(db):
        db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?)", (
            task, goal, source, digest(source.encode()), digest(Path(binary).read_bytes()),
            str(workspace), encode(sorted(set(allowed))), time.time()))
        from .locks import refuse_inside
        refuse_inside(db, workspace)
        if assistant is not None:
            db.execute("INSERT INTO assistant_tasks VALUES(?,?)", (task, encode(assistant)))
            from .locks import persist
            persist(db, workspace, assistant.get("commands"))
        event(db, task, "created", {"goal": goal})
    return task


def file_path(workspace, relative):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError("relative workspace path required")
    root = Path(workspace).resolve(strict=True)
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root) or candidate == root:
        raise ValueError("path escapes workspace")
    return candidate


def read_regular(path, limit):
    """Read at most limit + 1 bytes of a regular file; never block on a pipe or device."""
    import stat
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("only regular files can be read")
        stream, fd = os.fdopen(fd, "rb"), None
    finally:
        if fd is not None:
            os.close(fd)
    with stream:
        return stream.read(limit + 1)


class Refused(ValueError):
    """A known refusal, safe to deliver as a failed receipt: before execution, or after a call
    whose definite outcome is a refusal (e.g. a provider account error; then `evidence` holds
    its measured provenance and the receipt carries it)."""


# Model file tools whose path parameter a workspace lock (locks.py) checks before they act.
LOCKED_TOOLS = {"_praxis_read", "_praxis_stat", "_praxis_list", "_praxis_write", "_praxis_verify", "_praxis_edit",
                "_praxis_restore", "_praxis_delegate"}


def execute(tool, parameters, workspace, lock=None):
    """lock (locks.Lock or None): refuses locked paths, hides locked list entries and skips them in find_files."""
    if lock is not None and tool in LOCKED_TOOLS and isinstance(parameters, dict):
        lock.check(parameters.get("path"))
    if tool == "_praxis_find_files":
        from .retrieval import search
        try:
            catalog.validate_input(tool, parameters)
            return search(workspace, parameters["query"], skip=lock.match if lock is not None else None)
        except (OSError, ValueError) as exc:
            raise Refused("workspace text search unavailable or invalid") from exc
    if tool == "_praxis_stat":
        try:
            catalog.validate_input(tool, parameters)
            path = file_path(workspace, parameters["path"])
            import stat
            info = path.stat()
            kind = "file" if stat.S_ISREG(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else None
            if kind is None:
                raise ValueError("only regular files and directories can be inspected")
        except (OSError, ValueError) as exc:
            raise Refused("file metadata unavailable or outside workspace") from exc
        return {"path": parameters["path"], "type": kind, "bytes": info.st_size}, {
            "mode": "filesystem metadata; no content read", "scope": "observation at call time, not a content hash"}
    if tool == "_praxis_feedback":
        return {"text": parameters["text"]}, {"mode": "FrameX policy feedback"}
    if tool == "_praxis_list":
        if set(parameters) != {"path"}:
            raise Refused("list requires path")
        relative = parameters["path"]
        try:
            path = Path(workspace).resolve() if relative == "." else file_path(workspace, relative)
            names = []
            with os.scandir(path) as entries:
                for entry in entries:
                    if len(names) >= 256:
                        raise Refused("directory exceeds 256 entries; choose a narrower path")
                    if lock is not None and lock.match(Path(entry.path)):
                        continue
                    names.append({"name": entry.name, "directory": entry.is_dir(follow_symlinks=False),
                                  "symlink": entry.is_symlink()})
        except (OSError, ValueError) as exc:
            raise Refused("directory unavailable or outside workspace") from exc
        return {"entries": json.dumps(sorted(names, key=lambda item: item["name"]))}, {"mode": "local directory"}
    if tool == "_praxis_verify":
        if set(parameters) != {"path", "sha256"}:
            raise Refused("verify requires path and sha256")
        try:
            content = read_regular(file_path(workspace, parameters["path"]), LIMIT)
            valid = len(content) <= LIMIT and digest(content) == parameters["sha256"]
        except (OSError, ValueError):
            valid = False
        return {"verified": valid}, {"mode": "content hash verification", "path": parameters["path"]}

    if tool == "_praxis_fixture":
        if set(parameters) != {"response"}:
            raise ValueError("fixture requires response")
        return json.loads(parameters["response"]), {"mode": "authored fixture"}
    if tool == "_llm":
        return model(parameters)
    if tool == "_praxis_read":
        if set(parameters) != {"path"}:
            raise ValueError("read requires path")
        try:
            content = read_regular(file_path(workspace, parameters["path"]), LIMIT)
        except (OSError, ValueError) as exc:
            raise Refused("file unavailable, not a regular file or outside workspace") from exc
        if len(content) > LIMIT:
            raise Refused("file exceeds 256 KiB")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Refused("file is not UTF-8 text") from exc
        return {"text": text, "sha256": digest(content)}, {
            "path": parameters["path"], "mode": "local file"}
    if tool == "_praxis_write":
        if set(parameters) != {"path", "text"} or not isinstance(parameters["text"], str):
            raise ValueError("write requires path and text")
        content = parameters["text"].encode()
        if len(content) > LIMIT:
            raise ValueError("output exceeds 256 KiB")
        try:
            path = file_path(workspace, parameters["path"])
            stream = path.open("xb")
        except (OSError, ValueError) as exc:
            raise Refused("cannot create file; path exists, is unavailable or outside workspace") from exc
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        return {"path": parameters["path"], "sha256": digest(content)}, {
            "mode": "exclusive local write"}
    raise ValueError("unregistered tool")


# Monotonic time the _host loop received the current request; a run's timeout counts from it.
REQUEST_STARTED = None


def handle(db, task, request):
    """Persist intent before dispatch and response before acknowledging the engine."""
    row = task_row(db, task)
    name, tool, parameters = request["call"], request["tool"], request["parameters"]
    canonical = encode({"tool": tool, "parameters": parameters})
    # Background processes: record those that ended, and stop all once the task is stopped (before any intent).
    from .processes import supervise
    supervise(db, task)
    db.execute("BEGIN IMMEDIATE")
    try:
        old = db.execute("SELECT * FROM calls WHERE task=? AND name=?", (task, name)).fetchone()
        if old:
            if old["request"] != canonical:
                raise ValueError("request identity reused with different parameters")
            if old["reply"] is None:
                raise ValueError("uncertain action; inspect and resolve explicitly")
            reply = json.loads(old["reply"])
            db.commit()
            return dict(reply, id=request["id"])
        # Stop persistence and admission of a new action intent share SQLite's
        # write lock. Already admitted effects may still finish or be uncertain.
        if stopped(db, task) or not supervisor_alive():
            raise ValueError("execution stopped before a new action was admitted")
        if tool not in json.loads(row["allowed"]):
            reply = {"ok": False, "error": "tool capability not granted: " + tool}
            db.execute("INSERT INTO calls VALUES(?,?,?,?,?)",
                       (task, name, canonical, encode(reply), time.time()))
            event(db, task, "denied", {"call": name, "tool": tool})
            db.commit()
            return dict(reply, id=request["id"])
        db.execute("INSERT INTO calls VALUES(?,?,?,?,?)", (task, name, canonical, None, time.time()))
        event(db, task, "intent", {"call": name, "request": json.loads(canonical)})
        db.commit()
    except BaseException:
        db.rollback()
        raise
    # Except for explicit pre-execution refusals, errors leave an uncertain call.
    try:
        assistant = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()
        modern = assistant is not None and "tool_manifest" in json.loads(assistant["config"])
        if modern:
            config = json.loads(assistant["config"])
            catalog.validate_pinned(config["tool_manifest"])
            if config.get("memory"):
                from .memory import check_revision
                try:
                    check_revision(db, task, config["memory"], os.environ["PRAXIS_BINARY"])
                except ValueError as exc:
                    raise Refused(str(exc)) from exc
            try:
                catalog.validate_input(tool, parameters)
            except ValueError as exc:
                raise Refused(str(exc)) from exc
        lock = None
        if tool in LOCKED_TOOLS or tool == "_praxis_find_files":
            from .locks import for_workspace
            lock = for_workspace(db, row["workspace"])
        if tool in ASSISTANT_TOOLS:
            if lock is not None and tool in LOCKED_TOOLS:
                lock.check(parameters.get("path"))
            from .assistant import host
            output, evidence = host(db, task, tool, parameters)
        else:
            output, evidence = execute(tool, parameters, row["workspace"], lock)
        if modern:
            catalog.validate_output(tool, output)
        receipt("check", output)
        reply = {"ok": True, "output": output, "evidence": evidence}
    except Refused as exc:
        reply = {"ok": False, "error": str(exc)}
        if getattr(exc, "evidence", None) is not None:
            # A received refusal with measured provenance (e.g. a provider account error).
            reply["evidence"] = exc.evidence
    serialized = encode(reply)
    if len(serialized.encode()) > LIMIT:
        raise ValueError("tool response exceeds 256 KiB")
    with db:
        changed = db.execute("UPDATE calls SET reply=? WHERE task=? AND name=? AND reply IS NULL",
                             (serialized, task, name)).rowcount
        if changed != 1:
            raise ValueError("action changed during execution")
        event(db, task, "result", {"call": name, "reply": reply})
    return dict(reply, id=request["id"])


# A model call may take its full provider timeout; the host request bound adds this margin for the reply.
MODEL_HOST_MARGIN = 10


def run(db, db_path, task, binary, max_actions=32, timeout=180, *, lifeline_fd=None, lease_fd=None, graceful=False,
        interrupted=None, keep_spools=False, model_overrides=None):
    """Execute the task's native loop. After a stop request, a pending _praxis_run call is always allowed to
    finish (the runner cancels it and writes a receipt with cancelled: true). graceful=True (the CLI) also
    waits for any other pending call, so the engine ends by itself; otherwise the engine is ended at once
    and such a call stays uncertain. Both waits are bounded by the execution timeout. interrupted is an
    optional threading.Event (set by the CLI's SIGINT handler); when set, the task is stopped with the
    reason "Interrupted (Ctrl-C)". Pending start and stop calls of background processes are waited for like a
    run, and so is the host while it still holds running background processes (bounded by STOP_GRACE after the
    stop), so it records them as stopped. Afterwards rows still running are recorded lost and the task's spool
    files are removed (keep_spools: the caller removes them)."""
    row = task_row(db, task)
    from . import processes
    # Background processes of an earlier host that died (crash, kill) are gone with it: record them lost, also
    # when this run is refused (a stopped or uncertain task may never run again).
    processes.mark_lost(db, task)
    if stopped(db, task):
        raise ValueError("task was stopped; start an explicit successor after reconciling uncertain effects")
    if digest(Path(binary).read_bytes()) != row["engine_hash"]:
        raise ValueError("engine fingerprint changed; use the original binary")
    if digest(row["source"].encode()) != row["source_hash"]:
        raise ValueError("source fingerprint mismatch")
    config = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()
    if config:
        config_data = json.loads(config["config"])
        config_hash = digest(encode(config_data).encode())
        if f'assistantConfig[sha256 -> "{config_hash}"].' not in row["source"]:
            raise ValueError("assistant configuration fingerprint mismatch")
        if config_data.get("memory"):
            from .memory import check_revision
            check_revision(db, task, config_data["memory"], binary)
    if db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone():
        raise ValueError("uncertain action; inspect and resolve explicitly")
    provider = None
    if config:
        from .assistant import check_overrides, effective_provider
        if model_overrides:
            check_overrides(config_data, model_overrides, resume=True)
        if config_data.get("fixture") is None and "provider" in config_data:
            provider = effective_provider(db, task, config_data) | (model_overrides or {})
    elif model_overrides:
        raise ValueError("model overrides apply only to natural-language tasks")
    model_timeout = (provider or {}).get("timeout_seconds") or 0
    if model_timeout > 120 and model_timeout + MODEL_HOST_MARGIN > timeout:
        raise ValueError(f"the model timeout of {model_timeout} s needs --timeout of at least "
                         f"{model_timeout + MODEL_HOST_MARGIN} s (--model-timeout plus {MODEL_HOST_MARGIN} s)")
    # The frozen configuration stays as created; a resume's explicit options win from here on. The event is
    # written with run_started, directly before the spawn, so a refused run leaves no override behind.
    journalled = ({key: provider[key] for key in ("timeout_seconds", "max_output_tokens")}
                  if model_overrides else None)
    # The engine splits --host on whitespace. Pass paths using environment variables.
    if any(c.isspace() for c in sys.executable):
        raise ValueError("Python executable path cannot contain whitespace")
    env = dict(os.environ, PRAXIS_DB=str(Path(db_path).resolve()), PRAXIS_TASK=task,
               PRAXIS_BINARY=str(Path(binary).resolve()))
    env.pop("PRAXIS_LIFELINE_FD", None)
    env.pop("PRAXIS_LEASE_FD", None)
    env.pop("PRAXIS_HOST_TIMEOUT", None)
    env.pop("PRAXIS_DEADLINE", None)
    host_timeout = min(timeout, 120)
    if config and config_data.get("commands"):
        # The _praxis_run host request is bounded by its catalog entry (600 s), not the shared 120 s.
        # The host lowers each run's timeout so it and its receipt end within both bounds. The engine
        # has one global host timeout, so model and MCP host calls of this task may wait as long.
        from .commands import RUN_HOST_SECONDS, RUN_MARGIN, SCAN_ALLOWANCE
        longest = max((item["descriptor"]["timeout_seconds"] for item in config_data["commands"]["commands"].values()), default=0)
        host_timeout = min(timeout, max(120, min(longest, RUN_HOST_SECONDS) + RUN_MARGIN + SCAN_ALLOWANCE))
        env["PRAXIS_HOST_TIMEOUT"] = str(host_timeout)
        env["PRAXIS_DEADLINE"] = str(time.time() + timeout)
    if model_timeout > 120:
        # Only an explicitly raised model timeout lifts the host request bound; default runs keep theirs.
        host_timeout = min(timeout, max(host_timeout, model_timeout + MODEL_HOST_MARGIN))
        if "PRAXIS_HOST_TIMEOUT" in env:
            env["PRAXIS_HOST_TIMEOUT"] = str(host_timeout)
    own_lifeline = None
    if lifeline_fd is None:
        # This process is the supervisor: the host and runner see end of file on this pipe once it dies,
        # admit no new action and kill a run in progress, which then stays uncertain.
        own_lifeline = os.pipe()
        os.set_blocking(own_lifeline[0], False)
        lifeline_fd = own_lifeline[0]
    try:
        return _run(db, task, binary, row, config, config_data if config else None, env, max_actions, timeout,
                    host_timeout, lifeline_fd, lease_fd, graceful, interrupted, model_overrides=journalled)
    finally:
        # The engine and its host have ended: a process the host could not record is gone with it. Spools go
        # once nothing reads them; the CLI keeps them until its live view has printed the rest (foreground
        # removes them). Each step is independent, and a failure is journalled, never raised over the result.
        from . import commands
        steps = [("after_host", lambda: processes.after_host(db, task))]
        if not keep_spools:
            steps.append(("remove_spools", lambda: commands.remove_spools(db, task)))
        for name, step in steps:
            try:
                step()
            except Exception as exc:
                try:
                    with transaction(db):
                        event(db, task, "cleanup_failed", {"step": name, "error": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass
        if own_lifeline is not None:
            os.close(own_lifeline[0])
            os.close(own_lifeline[1])


INTERRUPTED = "Interrupted (Ctrl-C)"


# Seconds a stopped execution still waits for the host to record its running background processes.
STOP_GRACE = 30
EFFECT_TOOLS = ("_praxis_run", "_praxis_start", "_praxis_stop")


def _pending_run(db, task):
    """True while a run, start or stop call of the task has an intent and no reply: ending the engine then
    would leave it uncertain, while the call itself ends promptly after a stop (cancelled, started, stopped)."""
    for (request,) in db.execute("SELECT request FROM calls WHERE task=? AND reply IS NULL", (task,)):
        if json.loads(request)["tool"] in EFFECT_TOOLS:
            return True
    return False


def _processes_running(db, task):
    return db.execute("SELECT 1 FROM background_processes WHERE task=? AND state='running'", (task,)).fetchone() is not None


def _run(db, task, binary, row, config, config_data, env, max_actions, timeout, host_timeout, lifeline_fd, lease_fd,
         graceful=False, interrupted=None, *, model_overrides=None):
    if lifeline_fd is not None:
        env["PRAXIS_LIFELINE_FD"] = str(lifeline_fd)
    if lease_fd is not None:
        env["PRAXIS_LEASE_FD"] = str(lease_fd)
    inherited = tuple(fd for fd in (lifeline_fd, lease_fd) if fd is not None)
    with tempfile.TemporaryDirectory(prefix="praxis-") as directory:
        program = Path(directory) / "task.fx"
        program.write_text(row["source"])
        receipt_file = Path(directory) / "receipts.fx"
        with db:
            if model_overrides:
                event(db, task, "model_overrides", model_overrides)
            event(db, task, "run_started", {"max_actions": max_actions})
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            command = [str(binary), "agent", str(program), "--host",
                       sys.executable + " -m framex_agents _host", "--max-actions", str(max_actions),
                       "--host-timeout", str(host_timeout), "--receipts", str(receipt_file)]
            process = subprocess.Popen(command, stdout=stdout, stderr=stderr, env=env,
                                       start_new_session=True, pass_fds=inherited)
            interruption = None
            failure = None
            native_source = None
            try:
                with db:
                    event(db, task, "process_started", {"pid": process.pid})
                deadline = time.monotonic() + timeout
                stop_seen = None
                while process.poll() is None:
                    if interrupted is not None and interrupted.is_set() and not stopped(db, task):
                        with db:
                            stop_task(db, task, INTERRUPTED)
                    if stopped(db, task):
                        interruption = "execution_stopped"
                        stop_seen = stop_seen or time.monotonic()
                        # A cancelled run ends with a receipt; ending the engine now would leave it uncertain.
                        # Running background processes are cancelled by their collectors; the host records them
                        # once the engine's next request is refused (bounded by STOP_GRACE).
                        if not graceful and not _pending_run(db, task) and (
                                not _processes_running(db, task) or time.monotonic() - stop_seen > STOP_GRACE):
                            break
                    if time.monotonic() >= deadline:
                        interruption = interruption or "execution_timeout"
                        break
                    try:
                        process.wait(timeout=min(0.1, max(0.001, deadline - time.monotonic())))
                    except subprocess.TimeoutExpired:
                        pass
            except BaseException as exc:
                failure = exc
            finally:
                import signal
                try:
                    if process.poll() is None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait(timeout=5)
                except BaseException as exc:
                    failure = failure or exc
                stdout.seek(0)
                stderr.seek(0)
                out, err = stdout.read(LIMIT + 1), stderr.read(LIMIT + 1)
                with db:
                    event(db, task, "execution", {"stdout": out[:LIMIT].decode(errors="replace"),
                          "stderr": err[:LIMIT].decode(errors="replace"),
                          "stdout_truncated": len(out) > LIMIT, "stderr_truncated": len(err) > LIMIT,
                          "exit_code": process.returncode, "interruption": interruption,
                          "failure_kind": type(failure).__name__ if failure else None})
                if receipt_file.exists():
                    native_source = receipt_file.read_text()
                    with db:
                        event(db, task, "native_receipts", {"source": native_source})
                try:
                    from .delegation import interrupt
                    from .research import interrupt as interrupt_research
                    from .search import interrupt as interrupt_search
                    from .citations import interrupt as interrupt_citations
                    with db:
                        interrupt(db, task, binary)
                        interrupt_research(db, task, binary)
                        interrupt_search(db, task, binary)
                        interrupt_citations(db, task, binary)
                except BaseException as exc:
                    failure = failure or exc
            if failure:
                raise failure
        result = {"exit_code": process.returncode, "stdout": out[:LIMIT].decode(errors="replace"),
                  "stderr": err[:LIMIT].decode(errors="replace")}
        if db.execute("SELECT 1 FROM assistant_tasks WHERE task=?", (task,)).fetchone():
            status, answer = "execution_failed", ""
            if native_source is not None:
                try:
                    # Consume native structured queries; never parse display stdout.
                    with Client(binary) as client:
                        client.load(row["source"] + "\n" + native_source)
                        from framex.tools import decode
                        states = client.query("workflow[status -> ?Status]").get("bindings", [])
                        if len(states) == 1:
                            status = decode(states[0]["Status"])
                        if status in {"completed", "awaiting_user", "blocked", "awaiting_review"}:
                            answers = client.query("workflow[answer -> ?Answer]").get("bindings", [])
                            if len(answers) == 1:
                                answer = decode(answers[0]["Answer"])
                        proof = client.explain(f'workflow[status -> {literal_status(status)}]') if len(states) == 1 else None
                    with db:
                        event(db, task, "terminal_proof", {"proof": proof})
                        if status == "awaiting_review" and not interruption:
                            # The native outcome waits for a critic: record what the critic must review.
                            from .review import record
                            problem = record(db, task, task_row(db, task)["workspace"])
                            if problem:
                                # The set could not be recorded (a file changed after the finish measurement):
                                # the result says so, as review.status (None) does (M7).
                                status, answer = "blocked", problem
                except Exception as exc:
                    status, answer = "report_failed", "Execution evidence is preserved; native result inspection failed."
                    result["exit_code"] = 1
                    with db:
                        event(db, task, "report_error", {"kind": type(exc).__name__})
            if interruption:
                result["observed_workflow_status"] = status
                status, answer = interruption, "Execution was interrupted; inspect confirmed and uncertain actions."
                result["exit_code"] = 1
            result.update(status=status, answer=answer)
            with db:
                event(db, task, "assistant_result", {"status": status, "answer": answer})
        return result


class LivePrinter:
    """CLI live view: a thread that reads the task's run spools through its own read-only connection and
    prints new output to stderr, each line prefixed with "[command] " (the spool's own "[out] "/"[err] "
    tags stay in the text). stdout keeps its final format: the task line, then status and answer."""

    INTERVAL = 0.25

    def __init__(self, db_path, task, stream=None):
        import threading
        self.db_path, self.task, self.stream = Path(db_path).resolve(), task, stream or sys.stderr
        self.offsets, self.partial, self.names = {}, {}, {}
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="framex-agents-live", daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.thread.join(timeout=10)
        return False

    def _loop(self):
        try:
            reader = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=1)
        except sqlite3.Error:
            return
        try:
            while True:
                final = self.done.wait(self.INTERVAL)
                try:
                    self._drain(reader)
                except (sqlite3.Error, OSError, ValueError):
                    pass  # a live view is best effort; the receipts keep the output tails
                if final:
                    for path, rest in self.partial.items():
                        if rest:
                            self._print(path, rest + "\n")
                    return
        finally:
            reader.close()

    def _drain(self, reader):
        from . import commands
        from .spool import Spool
        reader.row_factory = sqlite3.Row
        for path, name in commands.spool_names(reader, self.task).items():
            self.names[path] = name
        for path in commands.spools(reader, self.task):
            spool = Spool(path)
            try:
                while True:
                    chunk = spool.read(self.offsets.get(path, 0))
                    self.offsets[path] = chunk["offset"]
                    if not chunk["data"]:
                        break
                    text = self.partial.get(path, "") + chunk["data"].decode(errors="replace")
                    lines = text.split("\n")
                    self.partial[path] = lines.pop()
                    for line in lines:
                        self._print(path, line + "\n")
            finally:
                spool.close()

    def _print(self, path, line):
        self.stream.write(f"[{self.names.get(path, 'run')}] {line}")
        self.stream.flush()


def foreground(db, db_path, task, binary, max_actions, timeout, *, lease_fd=None, model_overrides=None):
    """run() for the CLI: live output on stderr and Ctrl-C handling. The first Ctrl-C stops the task (a
    running command is cancelled with a receipt, a pending call completes, no new action is admitted) and
    the CLI waits for the engine to end; a second Ctrl-C exits at once (status 130), which ends the engine
    and may leave the pending call uncertain. The engine runs in its own session, so a terminal Ctrl-C
    reaches only this process."""
    import signal
    import threading
    interrupted = threading.Event()

    def on_interrupt(signum, frame):
        if interrupted.is_set():
            raise SystemExit(130)
        interrupted.set()
        try:  # os.write: a handler must not re-enter a buffered stream the main thread may be writing
            os.write(2, b"Stopping after the current step; press Ctrl-C again to exit at once.\n")
        except OSError:
            pass
    previous = signal.signal(signal.SIGINT, on_interrupt)
    try:
        with LivePrinter(db_path, task):
            return run(db, db_path, task, binary, max_actions, timeout, lease_fd=lease_fd, graceful=True,
                       interrupted=interrupted, keep_spools=True, model_overrides=model_overrides)
    finally:
        signal.signal(signal.SIGINT, previous)
        from .commands import remove_spools
        remove_spools(db, task)


def literal_status(value):
    from framex.tools import literal
    return literal(value)


def main():
    global REQUEST_STARTED
    if sys.argv[1:] == ["_host"]:
        from .assistant import stop_host_proxy
        from .processes import shutdown
        try:
            with database(os.environ["PRAXIS_DB"]) as db:
                try:
                    for line in sys.stdin:
                        REQUEST_STARTED = time.monotonic()
                        try:
                            response = handle(db, os.environ["PRAXIS_TASK"], json.loads(line))
                        except Exception as exc:
                            print("FrameX-Agents host stopped: " + str(exc), file=sys.stderr)
                            raise SystemExit(1) from None
                        print(encode(response), flush=True)
                finally:
                    # Background processes are children of this host: stop and record them before it exits.
                    shutdown(db)
        finally:
            stop_host_proxy()
        return
    parser = argparse.ArgumentParser(description="FrameX-Agents — local durable agent runtime")
    # New state lives in .framex-agents/; existing .praxis/ state is kept where it is.
    parser.add_argument("--db", default=".praxis/state.sqlite" if Path(".praxis/state.sqlite").exists()
                        else ".framex-agents/state.sqlite")
    parser.add_argument("--binary", default=os.environ.get("FRAMEX_BINARY", str(Path(__file__).resolve().parents[2] / ".venv/bin/framex")))
    parser.add_argument("--profile", dest="model_profile", choices=["reference"], help="explicit hosted reference model; reads OPENAI_API_KEY from the environment or ~/.env")
    parser.add_argument("--env-file", help="credential file for the selected profile; never executed as shell")
    parser.add_argument("--model-timeout", metavar="SECONDS", help="model request timeout for this process, 30..600; "
                        "overrides the profile and is recorded with the task (raise --timeout with it)")
    parser.add_argument("--model-output-tokens", metavar="N", help="model output-token cap for this process, "
                        "1024..32768; overrides the profile and is recorded with the task")
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("create")
    new.add_argument("program")
    new.add_argument("--goal", required=True)
    new.add_argument("--workspace", required=True)
    new.add_argument("--allow", action="append", choices=sorted(TOOLS), default=[])
    execute_parser = sub.add_parser("run")
    execute_parser.add_argument("task")
    execute_parser.add_argument("--max-actions", type=int, default=32)
    execute_parser.add_argument("--timeout", type=int, default=180)
    ask = sub.add_parser("ask", help="execute a natural-language request")
    ask.add_argument("request", nargs="?", help="the request (optional with --review, where it adds instructions)")
    ask.add_argument("--workspace", required=True)
    ask.add_argument("--allow-write", action="store_true")
    ask.add_argument("--allow-edit", action="store_true", help="allow version-checked file edits and checkpoint restoration")
    ask.add_argument("--web-source", action="append", default=[], help="select a required source NAME=URL; at most four, no redirects or credentials")
    ask.add_argument("--allow-search", action="store_true", help="allow four web queries through the configured search provider and reads of returned sources")
    ask.add_argument("--allow-retrieval", action="store_true", help="allow bounded lexical discovery in this workspace's UTF-8 text files")
    ask.add_argument("--require-citations", action="store_true", help="require quote-bound citations to selected sources or discovered pages in the answer or required artifacts")
    ask.add_argument("--allow-delegation", action="store_true", help="allow up to two bounded reviews of already read files")
    ask.add_argument("--review-fixture", help="authored JSON review responses; requires --fixture and --allow-delegation")
    ask.add_argument("--memory", help="explicitly select a local memory profile")
    ask.add_argument("--memory-key", action="append", help="restrict memory to selected declared keys")
    ask.add_argument("--allow-memory-write", action="store_true", help="allow quote-supported memory proposals")
    ask.add_argument("--skill", action="append", help="offer an explicitly activated skill; pins its current version")
    ask.add_argument("--allow-command", action="append", help="offer an operator-registered command NAME; pins its current descriptor (repeatable)")
    ask.add_argument("--allow-variant", action="append", metavar="COMMAND:ARGUMENT=VALUE",
                     help="allow only these values of a selected command's variant argument in this task, e.g. "
                          "run-analysis:mode=explore (repeatable; values for one command accumulate); other values are refused")
    ask.add_argument("--review-required", action="store_true",
                     help="end a backed report task as awaiting_review for an independent critic; needs --allow-command render-report")
    ask.add_argument("--review", dest="review_of", metavar="TASK",
                     help="start a critic task for the report of TASK (awaiting_review) on a different model; FrameX fixes "
                          "its grants: read, write and edit only in review/<critic-task>/, run-analysis in mode explore")
    ask.add_argument("--steps", type=int, default=12, help="3..32, or up to 96 when run-analysis or run-notebook is selected")
    ask.add_argument("--token-limit", type=int)
    ask.add_argument("--cost-budget", metavar="AMOUNT",
                     help="stop once the computed model cost reaches AMOUNT (a decimal, e.g. 0.50), checked after each response; needs --prices")
    ask.add_argument("--prices", metavar="FILE", help="operator price table (framex-agents-prices-1); the model's prices are pinned to the task")
    ask.add_argument("--cost-request-bytes", metavar="N", type=int,
                     help="also check the budget before each model call (praxis-cost-2): refuse requests above N bytes "
                          "and admit a call only if spending plus its bound stays within --cost-budget")
    ask.add_argument("--fixture", help="authored JSON action list; no model call")
    ask.add_argument("--continue", "--parent", dest="parent",
                     help="previous assistant task; preserves conversation (with --review-required: a revision that "
                          "receives the latest critic findings)")
    ask.add_argument("--timeout", type=int, default=180)
    sub.add_parser("list")
    sub.add_parser("tools", help="show built-in action contracts; grants no execution rights")
    serve_parser = sub.add_parser("serve", help="start the local conversation service (127.0.0.1, one local user, no sign-in)")
    serve_parser.add_argument("--config", required=True, help="the local user's scope: workspace, permission ceilings, memories, tools")
    serve_parser.add_argument("--port", type=int, default=8795)
    serve_parser.add_argument("--queue-limit", type=int, default=32)
    serve_parser.add_argument("--web-ui", action="store_true", help="enable the local same-origin conversation interface")
    serve_parser.add_argument("--fixture-set", help="operator-authored request-to-proposal map; no model calls")
    serve_parser.add_argument("--review-fixture-set", help="operator-authored request-to-review-response map; requires --fixture-set")
    command_parser = sub.add_parser("command", help="register and inspect operator-defined commands")
    command_commands = command_parser.add_subparsers(dest="command_command", required=True)
    command_commands.add_parser("add").add_argument("path")
    command_commands.add_parser("list")
    trust_parser = sub.add_parser("trust", help="trust a workspace for model-written code run through code commands")
    trust_parser.add_argument("workspace", nargs="?")
    trust_parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    trust_parser.add_argument("--list", action="store_true", help="list trust records")
    untrust_parser = sub.add_parser("untrust", help="withdraw workspace trust")
    untrust_parser.add_argument("workspace")
    skill_parser = sub.add_parser("skill", help="register, activate and inspect local guidance packages")
    skill_commands = skill_parser.add_subparsers(dest="skill_command", required=True)
    skill_add = skill_commands.add_parser("add")
    skill_add.add_argument("directory")
    skill_activate = skill_commands.add_parser("activate")
    skill_activate.add_argument("name")
    skill_activate.add_argument("version")
    skill_commands.add_parser("list")
    skill_show = skill_commands.add_parser("show")
    skill_show.add_argument("name")
    skill_show.add_argument("version")
    skill_propose = skill_commands.add_parser("propose", help="derive inactive guidance from a completed task")
    skill_propose.add_argument("task")
    skill_propose.add_argument("name")
    skill_propose.add_argument("version")
    skill_propose.add_argument("--guide", help="optional reviewed prose revision; never executed")
    skill_trial = skill_commands.add_parser("trial", help="test inactive guidance in a separate workspace")
    skill_trial.add_argument("name")
    skill_trial.add_argument("version")
    skill_trial.add_argument("request")
    skill_trial.add_argument("--workspace", required=True)
    skill_trial.add_argument("--allow-write", action="store_true")
    skill_trial.add_argument("--fixture", help="authored action data, not live-model qualification")
    skill_review = skill_commands.add_parser("review", help="record an operator's variation judgment")
    skill_review.add_argument("name")
    skill_review.add_argument("version")
    skill_review.add_argument("task")
    decision = skill_review.add_mutually_exclusive_group(required=True)
    decision.add_argument("--accept", action="store_true")
    decision.add_argument("--reject", action="store_true")
    skill_review.add_argument("--note", required=True)
    skill_promote = skill_commands.add_parser("promote", help="activate reviewed guidance or select an earlier reviewed version")
    skill_promote.add_argument("name")
    skill_promote.add_argument("version")
    skill_promote.add_argument("--expected-active", required=True, help="current package SHA-256, or none")
    skill_promote.add_argument("--package-sha", required=True)
    memory_parser = sub.add_parser("memory", help="initialize, inspect or withdraw local memory")
    memory_commands = memory_parser.add_subparsers(dest="memory_command", required=True)
    memory_init = memory_commands.add_parser("init")
    memory_init.add_argument("profile")
    memory_init.add_argument("--key", action="append", default=[], help="NAME=single or NAME=many")
    memory_init.add_argument("--profile-json", type=Path,
                             help="dreamrag: the whole profile as JSON (keys, relations, descriptions, derived, sensitive)")
    memory_init.add_argument("--kind", choices=["classic", "dreamrag", "dreamrag-lite"], default="classic",
                             help="dreamrag: memories about named people, with visible reasons and readable files")
    memory_init.add_argument("--person", action="append", help="dreamrag: a person the memory may hold (me is the user)")
    memory_init.add_argument("--rules", type=Path, action="append", default=[],
                             help="dreamrag: a file of extension rules over the view slots (repeatable)")
    memory_init.add_argument("--derived", action="append", default=[],
                             help="dreamrag: NAME=DESCRIPTION, a slot the --rules derive, shown in the view")
    memory_init.add_argument("--describe", action="append", default=[],
                             help="dreamrag: NAME=DESCRIPTION, what a stored slot holds, shown to the model")
    memory_init.add_argument("--sensitive", action="append", default=[],
                             help="dreamrag: a stored slot shown to the model only for people the request names")
    memory_init.add_argument("--open-people", action="store_true",
                             help="dreamrag: hold any person a proposal names instead of a --person list")
    memory_show = memory_commands.add_parser("show")
    memory_show.add_argument("profile")
    memory_show.add_argument("--key", action="append")
    memory_forget = memory_commands.add_parser("forget")
    memory_forget.add_argument("profile")
    memory_forget.add_argument("source", help="uN as an answer cites it (u1), source_<id> or claim_<id>")
    memory_forget.add_argument("--reason", required=True)
    memory_forget.add_argument("--purge", action="store_true",
                               help="also delete the message's text, quotes, values and embedding (not only withdraw it)")
    memory_forget.add_argument("--dry-run", action="store_true", help="only list what the forget would take with it")
    memory_remember = memory_commands.add_parser("remember", help="dreamrag, part 1: a message (date, speaker, text); "
                                                 "an extraction model proposes, the rules decide")
    memory_remember.add_argument("profile")
    memory_remember.add_argument("text")
    memory_remember.add_argument("--speaker", default="me", help="who says it (a person of the memory; default me)")
    memory_remember.add_argument("--date", help="the message's date, such as 2026-09-10 (default: now)")
    memory_remember.add_argument("--model", help="the extraction model (provider configuration from the environment)")
    memory_ask = memory_commands.add_parser("ask", help="dreamrag, part 2: a question through interpretation, router "
                                            "and route; prints the answer and its trace")
    memory_ask.add_argument("profile")
    memory_ask.add_argument("question")
    memory_ask.add_argument("--model", help="the interpretation and answer model (provider configuration from the environment)")
    memory_dream = memory_commands.add_parser("dream", help="dreamrag: archive what the rules mark outdated or rejected; "
                                              "with --model, a model proposes episodes the rules accept or reject")
    memory_dream.add_argument("profile")
    memory_dream.add_argument("--force", action="store_true", help="dream although the rules do not say it is due")
    memory_dream.add_argument("--model", help="the model that proposes episodes (provider configuration from the environment)")
    show = sub.add_parser("show")
    show.add_argument("task")
    resolve = sub.add_parser("resolve")
    resolve.add_argument("task")
    resolve.add_argument("call")
    resolve.add_argument("--reply", required=True, help="JSON file: ok/output/evidence or ok/error")
    resolve.add_argument("--reason", required=True)
    args = parser.parse_args()
    try:
        from .profiles import activate
        activate(args.model_profile, args.env_file)
    except (ValueError, OSError) as exc:
        parser.exit(1, "FrameX-Agents profile: " + str(exc) + "\n")
    try:
        from .profiles import apply_overrides, parse_overrides
        model_overrides = parse_overrides(args.model_timeout, args.model_output_tokens)
        apply_overrides(model_overrides)
    except ValueError as exc:
        parser.exit(1, "FrameX-Agents model option: " + str(exc) + "\n")
    if args.command == "tools":
        print(encode(catalog.manifest()))
        return
    if args.command == "serve":
        if model_overrides:
            parser.exit(1, "FrameX-Agents model option: --model-timeout and --model-output-tokens are not supported "
                           "with serve in this version; use ask/run\n")
        raw_timeout = os.environ.get("PRAXIS_MODEL_TIMEOUT", "")
        if raw_timeout.isascii() and raw_timeout.isdigit() and int(raw_timeout) > 120:
            # Every message with the default 180 s timeout would fail; before 600 s were admitted, all did.
            parser.exit(1, "FrameX-Agents model option: a model timeout above 120 s is not supported with serve "
                           "in this version; use ask/run\n")
        from .service_http import serve
        try:
            if not 0 <= args.port <= 65535:
                raise ValueError("port must be 0..65535")
            config = json.loads(Path(args.config).read_text())
            fixtures = json.loads(Path(args.fixture_set).read_text()) if args.fixture_set else None
            reviews = json.loads(Path(args.review_fixture_set).read_text()) if args.review_fixture_set else None
            serve(args.db, args.binary, config, fixtures=fixtures, review_fixtures=reviews, port=args.port,
                  queue_limit=args.queue_limit, web_ui=args.web_ui)
        except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            parser.exit(1, "FrameX-Agents: " + str(exc) + "\n")
        return
    try:
        database_path = Path(args.db).resolve()
        database_path.parent.mkdir(parents=True, exist_ok=True)
        # Resolve aliases and acquire the lease before any database initialization.
        # The dedicated native host uses SQLite directly under the inherited lease.
        with open(str(database_path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with database(database_path) as db:
                if args.command == "ask":
                    if args.request is None and args.review_of is None:
                        parser.error("ask needs a request (or --review TASK)")
                    if not 1 <= args.timeout <= 3600:
                        raise ValueError("timeout must be 1..3600")
                    from .assistant import create_assistant
                    from .commands import parse_allow_variants
                    fixture = json.loads(Path(args.fixture).read_text()) if args.fixture else None
                    sources = {}
                    for entry in args.web_source:
                        name, separator, url = entry.partition("=")
                        if not separator or name in sources:
                            raise ValueError("select distinct web sources as NAME=URL")
                        sources[name] = url
                    task = create_assistant(db, args.request or "", Path(args.binary).resolve(), args.workspace,
                                            allow_write=args.allow_write, allow_edit=args.allow_edit, web_sources=sources, allow_search=args.allow_search, allow_retrieval=args.allow_retrieval, require_citations=args.require_citations, steps=args.steps, fixture=fixture,
                                            token_limit=args.token_limit, parent=args.parent, memory_profile=args.memory,
                                            memory_keys=args.memory_key, allow_memory_write=args.allow_memory_write,
                                            skill_names=args.skill, allow_delegation=args.allow_delegation,
                                            review_fixture=json.loads(Path(args.review_fixture).read_text()) if args.review_fixture else None,
                                            cost_budget=args.cost_budget,
                                            prices=json.loads(Path(args.prices).read_text()) if args.prices else None,
                                            cost_request_bytes=args.cost_request_bytes, allow_commands=args.allow_command,
                                            allow_variants=parse_allow_variants(args.allow_variant),
                                            model_overrides=model_overrides or None, run_timeout=args.timeout,
                                            review_required=args.review_required, review_of=args.review_of)
                    print("Task: " + task, flush=True)
                    result = foreground(db, args.db, task, Path(args.binary).resolve(), args.steps * 5 + 1, args.timeout,
                                        lease_fd=lock.fileno())
                    print(result["status"])
                    print(result["answer"] or "Inspect the task journal for execution evidence.")
                    if result["status"] == "execution_failed":
                        # Say why (like run): e.g. "provider request failed: HTTP 402 payment_required".
                        print(result["stderr"], end="", file=sys.stderr)
                    raise SystemExit(0 if result["status"] in {"completed", "awaiting_user", "awaiting_review"} else 1)
                elif args.command == "create":
                    print(create(db, args.goal, Path(args.program).read_text(),
                                 Path(args.binary).resolve(), args.workspace, args.allow))
                elif args.command == "run":
                    if not 1 <= args.max_actions <= 256 or not 1 <= args.timeout <= 3600:
                        raise ValueError("actions must be 1..256 and timeout 1..3600")
                    config = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (args.task,)).fetchone()
                    actions = json.loads(config["config"])["steps"] * 5 + 1 if config else args.max_actions
                    result = foreground(db, args.db, args.task, Path(args.binary).resolve(), actions, args.timeout,
                                        lease_fd=lock.fileno(), model_overrides=model_overrides or None)
                    if "status" in result:
                        print(result["status"])
                        print(result["answer"] or "Inspect the task journal for execution evidence.")
                    else:
                        print(result["stdout"], end="")
                    print(result["stderr"], end="", file=sys.stderr)
                    raise SystemExit(0 if result["exit_code"] == 0 else 1)
                elif args.command == "list":
                    print(encode([dict(r) for r in db.execute("SELECT id,goal,created FROM tasks ORDER BY created")]))
                elif args.command == "command":
                    from . import commands
                    print(encode(commands.register(db, args.path) if args.command_command == "add" else commands.inventory(db)))
                elif args.command == "trust":
                    from . import commands
                    if args.list:
                        print(encode(commands.trust_list(db)))
                    elif not args.workspace:
                        parser.error("trust needs WORKSPACE or --list")
                    else:
                        target = Path(args.workspace).resolve()
                        if not target.is_dir():
                            parser.error("workspace must be an existing directory")
                        if commands.state_inside(db, target):
                            parser.error("the agent state database lies inside this workspace, so code run there could "
                                         "alter it; use --db with a path outside the folder")
                        print("Model-written code may then run in this folder through code commands, sandboxed: "
                              f"no network, writes only here. Until: framex-agents untrust {target}")
                        try:
                            answer = "y" if args.yes else input(f"Trust {target}? [y/N] ").strip().lower()
                        except EOFError:
                            answer = "n"
                        if answer not in ("y", "yes"):
                            print(encode({"trusted": False}))
                            return
                        print(encode({"trusted": True, "id": commands.trust(db, target), "workspace": str(target)}))
                elif args.command == "untrust":
                    from . import commands
                    print(encode({"untrusted": commands.untrust(db, Path(args.workspace))}))
                elif args.command == "skill":
                    from . import skills
                    from . import skill_learning
                    if args.skill_command == "add":
                        result = skills.register(db, args.directory)
                    elif args.skill_command == "activate":
                        result = skills.activate(db, args.name, args.version)
                    elif args.skill_command == "list":
                        result = skills.inventory(db)
                    elif args.skill_command == "propose":
                        guide = Path(args.guide).read_text() if args.guide else None
                        result = skill_learning.propose(db, args.binary, args.task, args.name, args.version, guide)
                    elif args.skill_command == "trial":
                        fixture = json.loads(Path(args.fixture).read_text()) if args.fixture else None
                        task = skill_learning.trial(db, args.binary, args.name, args.version, args.request, args.workspace,
                                                    allow_write=args.allow_write, fixture=fixture)
                        result = {"task": task, **run(db, database_path, task, args.binary, max_actions=100, timeout=180, lease_fd=lock.fileno())}
                    elif args.skill_command == "review":
                        result = skill_learning.review(db, args.name, args.version, args.task, args.accept, args.note)
                    elif args.skill_command == "promote":
                        result = skill_learning.promote(db, args.binary, args.name, args.version, args.expected_active, args.package_sha)
                    else:
                        result = skills.get(db, args.name, args.version)
                    print(encode(result))
                elif args.command == "memory":
                    from . import memory
                    binary = Path(args.binary).resolve()
                    if args.memory_command == "init":
                        schema = {}
                        for entry in args.key:
                            key, separator, cardinality = entry.partition("=")
                            if not separator or key in schema:
                                raise ValueError("supply distinct memory keys as NAME=single or NAME=many")
                            schema[key] = cardinality
                        if args.kind in ("dreamrag", "dreamrag-lite"):
                            if args.open_people and args.person:
                                raise ValueError("use either --open-people or --person")
                            people = "open" if args.open_people else args.person or ["me"]
                            def pairs(entries):
                                found = dict(entry.partition("=")[::2] for entry in entries)
                                if len(found) != len(entries) or not all(found.values()):
                                    raise ValueError("supply distinct NAME=DESCRIPTION pairs")
                                return found
                            extra = {"derived": pairs(args.derived), "descriptions": pairs(args.describe),
                                     "sensitive": args.sensitive}
                            rules = "\n".join(path.read_text() for path in args.rules)
                            if args.profile_json:
                                if schema or args.person or args.open_people:
                                    raise ValueError("--profile-json holds the keys and people; do not repeat them")
                                schema = json.loads(args.profile_json.read_text()) | {"kind": "dreamrag", "extension": rules}
                            else:
                                schema = {"kind": "dreamrag", "people": people, "keys": schema,
                                          **{k: v for k, v in extra.items() if v}, "extension": rules}
                        elif args.person or args.rules or args.open_people or args.derived or args.describe or args.sensitive or args.profile_json:
                            raise ValueError("--person, --open-people and --rules need --kind dreamrag")
                        print(encode(memory.initialize(db, args.profile, schema, binary)))
                    elif args.memory_command == "show":
                        binding = memory.bind(db, args.profile, args.key, binary)
                        view, evidence = memory.project(db, binding, binary)
                        from . import dreamrag
                        if dreamrag.is_kind(binding.get("kind")):
                            from .dreamrag import export
                            evidence = {k: v for k, v in evidence.items() if k not in {"program", "files"}}
                            evidence["files"] = str(export(db, args.profile, binary))
                        print(encode({"memory": view, "evidence": evidence}))
                    elif args.memory_command in ("remember", "ask"):
                        from . import dreamrag_pipeline
                        from .service import provider_for
                        if args.memory_command == "remember":
                            print(encode(dreamrag_pipeline.remember_message(db, args.profile, args.text, binary,
                                                                             provider_for(args.model), speaker=args.speaker,
                                                                             said=args.date)))
                        else:
                            print(encode(dreamrag_pipeline.answer(db, args.profile, args.question, binary,
                                                                  provider_for(args.model))))
                    elif args.memory_command == "dream":
                        from . import dreamrag
                        if not dreamrag.is_kind(memory.bind(db, args.profile, None, binary).get("kind")):
                            raise ValueError("only a DreamRAG memory dreams")
                        provider = None
                        if args.model:
                            from .service import provider_for
                            provider = provider_for(args.model)
                        print(encode(dreamrag.dream(db, args.profile, binary, provider=provider, force=args.force)))
                    else:
                        print(encode(memory.forget(db, args.profile, args.source, args.reason, binary,
                                                   purge=args.purge, dry_run=args.dry_run)))
                elif args.command == "show":
                    from .editing import summaries as checkpoints
                    from .research import summaries as captures
                    from .search import summaries as searches
                    from .citations import summaries as citations
                    task_row(db, args.task)
                    shown = {"task": dict(task_row(db, args.task)),
                        "assistant": [dict(r) for r in db.execute("SELECT * FROM assistant_tasks WHERE task=?", (args.task,))],
                        "memory_views": [dict(r) for r in db.execute("SELECT * FROM memory_views WHERE task=? ORDER BY rowid", (args.task,))],
                        "delegations": [dict(r) for r in db.execute("SELECT * FROM delegation_children WHERE task=? ORDER BY rowid", (args.task,))],
                        "delegation_events": [dict(r) for r in db.execute("SELECT e.* FROM delegation_events e JOIN delegation_children c ON c.id=e.child WHERE c.task=? ORDER BY e.seq", (args.task,))],
                        "checkpoints": checkpoints(db, args.task),
                        "web_captures": captures(db, args.task),
                        "web_searches": searches(db, args.task),
                        "citations": citations(db, args.task),
                        "calls": [dict(r) for r in db.execute("SELECT * FROM calls WHERE task=?", (args.task,))],
                        "events": [dict(r) for r in db.execute("SELECT * FROM events WHERE task=? ORDER BY seq", (args.task,))]}
                    from . import review
                    stored = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (args.task,)).fetchone()
                    if stored and review.required(json.loads(stored["config"])):
                        # Only review-required tasks show a review block; the status is computed now.
                        shown["review"] = review.status(db, args.task, task_row(db, args.task)["workspace"])
                    if stored and review.critic(json.loads(stored["config"])):
                        # A critic task shows what it reviews, both models and its verdict (None before one).
                        shown["critic"] = review.critic_block(db, args.task, json.loads(stored["config"]))
                    print(encode(shown))
                elif args.command == "resolve":
                    reply = json.loads(Path(args.reply).read_text())
                    if not isinstance(reply, dict) or type(reply.get("ok")) is not bool or not args.reason.strip():
                        raise ValueError("explicit reply and nonempty reason required")
                    pending = db.execute("SELECT request FROM calls WHERE task=? AND name=? AND reply IS NULL",
                                         (args.task, args.call)).fetchone()
                    tool = json.loads(pending["request"])["tool"] if pending else None
                    if reply["ok"]:
                        if set(reply) - {"ok", "output", "evidence"}:
                            raise ValueError("unexpected reply fields")
                        receipt("check", reply["output"])
                        assistant = db.execute("SELECT config FROM assistant_tasks WHERE task=?", (args.task,)).fetchone()
                        if tool and assistant and "tool_manifest" in json.loads(assistant["config"]):
                            try:
                                catalog.validate_output(tool, reply["output"])
                            except ValueError as exc:
                                raise ValueError(f"the reply output does not match the tool manifest of {tool} ({exc})") from None
                    elif set(reply) != {"ok", "error"} or not isinstance(reply["error"], str):
                        raise ValueError("failed resolution needs an error string")
                    if len(encode(reply).encode()) > LIMIT:
                        raise ValueError("reply exceeds limit")
                    if tool == "_praxis_verdict":
                        # The verdict is journaled before its reply: a resolution must agree with that journal.
                        from .review import resolution_problem
                        problem = resolution_problem(db, args.task, reply)
                        if problem:
                            raise ValueError(problem)
                    evidence = note = None
                    if tool == "_praxis_run":
                        from .commands import changes_since_intention
                        evidence, note = changes_since_intention(db, args.task, args.call)
                    with db:
                        changed = db.execute("UPDATE calls SET reply=? WHERE task=? AND name=? AND reply IS NULL",
                                             (encode(reply), args.task, args.call)).rowcount
                        if changed != 1:
                            raise ValueError("no uncertain action with that identity")
                        # Printed only once the call is known to be still unresolved (inside the resolving transaction).
                        if note is not None:
                            print("Workspace changes since the run intention cannot be shown: " + note)
                        elif evidence is not None:
                            print("Workspace changes since the run intention:" + (" none" if not evidence else ""))
                            for item in evidence:
                                print(item["change"] + " " + item["path"])
                        payload = {"call": args.call, "reason": args.reason, "reply": reply}
                        if evidence is not None:
                            from .commands import _bounded_changed, resolution_effects
                            payload["changes_since_intention"] = _bounded_changed(evidence)
                            payload["changes_since_intention_count"] = len(evidence)
                            # Every created or changed file counts as the output of a tainted run (provenance).
                            payload["tainted_changes"] = resolution_effects(task_row(db, args.task)["workspace"], evidence)
                        event(db, args.task, "operator_resolution", payload)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        parser.exit(1, "FrameX-Agents: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
