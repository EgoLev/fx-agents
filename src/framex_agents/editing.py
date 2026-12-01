"""Scoped file replacement with durable preimages and native admission proofs.

This is optimistic conflict detection for a cooperative workspace, not a
filesystem compare-and-swap against hostile concurrent writers or a Git undo.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import time

from framex import Client
from framex.tools import decode, literal
from .runtime import LIMIT, Refused, digest, encode, event, stopped, supervisor_alive

POLICY = Path(__file__).parent / "policies/editing.fx"
TOOLS = {"_praxis_edit", "_praxis_restore"}
REFERENCE_FIELDS = ("id", "task", "call", "path", "before_sha256", "after_sha256", "mode")


def tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS file_checkpoints (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, call TEXT NOT NULL, path TEXT NOT NULL,
        before_sha256 TEXT NOT NULL, after_sha256 TEXT NOT NULL, content BLOB NOT NULL,
        mode INTEGER NOT NULL, state TEXT NOT NULL, staging TEXT NOT NULL, evidence TEXT NOT NULL,
        created REAL NOT NULL, UNIQUE(task,call))""")


def confirmed(db, item):
    call = db.execute("SELECT reply FROM calls WHERE task=? AND name=?", (item["task"], item["call"])).fetchone()
    reply = json.loads(call[0]) if call and call[0] else {}
    out = reply.get("output", {})
    return (item["state"] == "applied" and reply.get("ok") is True
            and out.get("checkpoint") == item["id"] and out.get("path") == item["path"]
            and out.get("sha256") == item["after_sha256"] and out.get("before_sha256") == item["before_sha256"])


def summaries(db, task):
    return [{**{key: row[key] for key in REFERENCE_FIELDS}, "state": row["state"],
             "confirmed": confirmed(db, row), "staging": row["staging"]}
            for row in db.execute("SELECT * FROM file_checkpoints WHERE task=? ORDER BY rowid", (task,))]


def bind(db, enabled, parent, workspace):
    if type(enabled) is not bool:
        raise ValueError("allow_edit must be an explicit boolean")
    selected = []
    if enabled and parent:
        row = db.execute("SELECT workspace FROM tasks WHERE id=?", (parent,)).fetchone()
        if row and Path(row[0]).resolve() == Path(workspace).resolve():
            selected = [{key: item[key] for key in REFERENCE_FIELDS}
                        for item in summaries(db, parent) if item["confirmed"]]
    if len(selected) > 32:
        raise ValueError("parent exceeds the 32-checkpoint selection bound")
    return {"enabled": enabled, "policy": POLICY.read_text(), "checkpoints": selected}


def read_known(calls, parameters):
    # The last successful read of this exact spelling must match. A later edit
    # receipt is not silently promoted to a fresh read of the filesystem.
    from .delegation import observed_source
    source = observed_source(calls, parameters.get("path"))
    return source is not None and source["sha256"] == parameters.get("sha256")


def checkpoint(db, task, binding, parameters):
    item = db.execute("SELECT * FROM file_checkpoints WHERE id=?", (parameters.get("checkpoint"),)).fetchone()
    if item is None or not confirmed(db, item):
        return None
    reference = {key: item[key] for key in REFERENCE_FIELDS}
    selected = item["task"] == task or reference in binding["checkpoints"]
    if (not selected or item["path"] != parameters.get("path") or item["after_sha256"] != parameters.get("sha256")
            or len(item["content"]) > LIMIT or digest(item["content"]) != item["before_sha256"]):
        return None
    return item


# macOS (15 and later) attaches com.apple.provenance to every file a process creates. The system
# maintains it and sets it again on the replacement file, so it is not user metadata that an atomic
# replacement could lose. Every other extended attribute still refuses the change.
SYSTEM_ATTRIBUTES = frozenset({"com.apple.provenance"})


def attribute_names(fd):
    """The extended attribute names of an open file. Python offers os.listxattr only on Linux; on
    macOS the same question goes to flistxattr."""
    if hasattr(os, "listxattr"):
        return list(os.listxattr(fd))
    import ctypes
    import ctypes.util
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    libc.flistxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
    size = libc.flistxattr(fd, None, 0, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), "extended attributes unavailable")
    if size == 0:
        return []
    buffer = ctypes.create_string_buffer(size)
    size = libc.flistxattr(fd, buffer, size, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), "extended attributes unavailable")
    return [name.decode("utf-8", "replace") for name in buffer.raw[:size].split(b"\0") if name]


def has_attributes(fd):
    """Whether an open file carries extended attributes that an atomic replacement would drop."""
    return any(name not in SYSTEM_ATTRIBUTES for name in attribute_names(fd))


def snapshot(workspace, relative):
    path = Path(relative)
    if not relative or path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("relative file path required")
    target = Path(workspace).resolve(strict=True)
    for part in path.parts:
        target /= part
        if target.is_symlink():
            raise ValueError("linked paths cannot be changed")
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(target, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_size > LIMIT or stat.S_IMODE(info.st_mode) & 0o7000 or has_attributes(stream.fileno())):
            raise ValueError("unsupported file or metadata")
        content = stream.read(LIMIT + 1)
        if len(content) > LIMIT:
            raise ValueError("file exceeds 256 KiB")
        content.decode("utf-8")
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode, info.st_gid)
    return target, content, identity


def project(binary, policy, **observations):
    source = policy + "\nchange[" + "; ".join(f"edit#{key} -> {literal(value)}" for key, value in observations.items()) + "].\n"
    with Client(binary, request_timeout=5) as client:
        client.load(source)
        allowed = client.query("change[edit#permitted -> true]")["status"] == "true"
        reasons = sorted(decode(r["Reason"]) for r in client.query("change[edit#reason -> ?Reason]").get("bindings", []))
        proof = client.explain("change[edit#permitted -> true]") if allowed else None
    return allowed, reasons, {"program": source, "program_sha256": digest(source.encode()), "proof": proof}


def perform(db, row, config, call, tool, parameters, binary):
    binding = config.get("editing")
    if binding is None:
        raise Refused("task has no pinned editing contract")
    calls = [dict(r) for r in db.execute("SELECT * FROM calls WHERE task=? ORDER BY rowid", (row["id"],))]
    if db.execute("SELECT 1 FROM file_checkpoints WHERE task=? AND call=?", (row["id"], call)).fetchone():
        raise ValueError("checkpoint already exists; uncertain changes cannot be retried")
    restored = checkpoint(db, row["id"], binding, parameters) if tool == "_praxis_restore" else None
    replacement = restored["content"] if restored else parameters.get("text", "").encode()
    try:
        target, before, identity = snapshot(row["workspace"], parameters["path"])
        eligible = True
    except (OSError, ValueError):
        target, before, identity, eligible = None, b"", None, False
    allowed, reasons, evidence = project(binary, binding["policy"],
        granted=binding["enabled"] and "workspace.edit" in config["capability_grants"],
        active=not stopped(db, row["id"]) and supervisor_alive(), sourceKnown=read_known(calls, parameters),
        fileEligible=eligible, expectedMatches=eligible and digest(before) == parameters["sha256"],
        replacementFits=len(replacement) <= (LIMIT if tool == "_praxis_restore" else 65536),
        different=before != replacement, checkpointKnown=tool == "_praxis_edit" or restored is not None)
    with db:
        event(db, row["id"], "file_change_admission", {"call": call, "allowed": allowed, "reasons": reasons, "native": evidence})
    if not allowed:
        raise Refused(" ".join(reasons) or "native file change admission is unknown")
    identifier = hashlib.sha256(encode([row["id"], call]).encode()).hexdigest()
    staging = target.with_name(".praxis-" + identifier + ".tmp")
    mode = stat.S_IMODE(identity[5])
    with db:
        if stopped(db, row["id"]) or not supervisor_alive():
            raise Refused("execution stopped before checkpoint preparation")
        db.execute("INSERT INTO file_checkpoints VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (identifier, row["id"], call, parameters["path"], digest(before), digest(replacement),
                    before, mode, "prepared", str(staging), encode(evidence), time.time()))
        event(db, row["id"], "file_checkpoint", {"id": identifier, "call": call, "state": "prepared"})
    staged = False
    try:
        try:
            with staging.open("xb") as stream:
                staged = True
                os.fchown(stream.fileno(), -1, identity[6])
                os.fchmod(stream.fileno(), mode)
                stream.write(replacement)
                stream.flush()
                os.fsync(stream.fileno())
            _, current, observed = snapshot(row["workspace"], parameters["path"])
            if current != before or observed != identity:
                raise ValueError("file changed during preparation")
        except (OSError, ValueError) as exc:
            with db:
                db.execute("UPDATE file_checkpoints SET state='refused' WHERE id=?", (identifier,))
                event(db, row["id"], "file_change_refused", {"id": identifier, "reason": str(exc)})
            raise Refused("file change preparation failed; target was not replaced") from exc
        # From the replace attempt onward, failures are uncertain. Do not turn
        # them into retryable refusals or remove the durable preimage.
        os.replace(staging, target)
        descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        with db:
            db.execute("UPDATE file_checkpoints SET state='applied' WHERE id=?", (identifier,))
            event(db, row["id"], "file_change_applied", {"id": identifier, "call": call})
        return {"path": parameters["path"], "sha256": digest(replacement), "before_sha256": digest(before),
                "checkpoint": identifier}, {"mode": "checkpoint then atomic file replacement",
                "restored_checkpoint": restored["id"] if restored else None, "native": evidence}
    finally:
        if staged:
            try:
                staging.unlink(missing_ok=True)
            except OSError as exc:
                # Cleanup must not hide the effect or its preimage.
                with db:
                    event(db, row["id"], "file_staging_cleanup_failed", {"checkpoint": identifier, "error": str(exc)})
