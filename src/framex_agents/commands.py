"""Operator-registered commands: pinned descriptors, bounded arguments, argv expansion (no shell)."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from . import egress_rules

VERSION = "framex-agents-command-1"
# Change kinds in a run's changed list that mean the run wrote the file: created, changed, or "rewritten" (identical
# bytes, but the file was replaced or written again; command_runner.difference). Deleted and unverified are not.
WRITTEN = ("created", "changed", "rewritten")
FIELDS = {"version", "name", "description", "program", "argv", "arguments", "runs_workspace_code",
          "timeout_seconds", "output_bytes"}
OPTIONAL = {"extra_read", "path", "background", "max_seconds", "listen_ports", "connect_ports", "allowed_hosts",
            "variants", "ipc_sockets", "key_env"}
# key_env: an operator may pass up to four named credentials from
# the service's environment to one network command (for example a FrameX-first pipeline that calls a
# model itself). Values are never stored, shown or journaled; they are redacted from the output.
KEY_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
KEY_RESERVED = {"PATH", "LANG", "HOME", "TMPDIR", "HOST", "NO_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "PYTHONPATH",
                "PYTHONHOME", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "FRAMEX_KEY_NAMES"}
DENY_READ_PATHS = 16
# A model can write hooks, .git/config or a bare repository (HEAD, config, objects, refs) at the
# workspace root; none of them may make Git run commands inside a "no workspace code" command.
GIT_GUARD = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "safe.bareRepository=explicit"]
PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def program_hash(program):
    return hashlib.sha256(Path(program).read_bytes()).hexdigest()


def text(value, field, bound=1024):
    if not isinstance(value, str) or "\0" in value or len(value.encode()) > bound:
        raise ValueError(f"{field} must be a string of at most {bound} UTF-8 bytes without NUL")
    return value


def integer(value, field, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} must be an integer from {low} to {high}")
    return value


def validate(descriptor):
    if not isinstance(descriptor, dict) or not FIELDS <= set(descriptor) <= FIELDS | OPTIONAL:
        raise ValueError("command descriptor has missing or unsupported fields")
    if descriptor["version"] != VERSION:
        raise ValueError("unsupported command descriptor version")
    if not isinstance(descriptor["name"], str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", descriptor["name"]):
        raise ValueError("name must be a lowercase identifier of at most 48 characters")
    text(descriptor["description"], "description", 512)
    program = text(descriptor["program"], "program", 1024)
    if not program.startswith("/") or "/../" in program or program.endswith("/.."):
        raise ValueError("program must be an absolute path")
    argv = descriptor["argv"]
    if not isinstance(argv, list) or len(argv) > 32:
        raise ValueError("argv must be a list of at most 32 elements")
    for item in argv:
        text(item, "argv element", 1024)
    arguments = descriptor["arguments"]
    if not isinstance(arguments, dict) or len(arguments) > 8:
        raise ValueError("arguments must be an object of at most eight entries")
    used = []
    for item in argv:
        found = PLACEHOLDER.findall(item)
        if found and item != "{" + found[0] + "}":
            raise ValueError("a placeholder must be a whole argv element")
        used += found
    for name in used:
        if name not in arguments:
            raise ValueError(f"argv uses placeholder {{{name}}} that is not in arguments")
    if sorted(used) != sorted(arguments) or len(set(used)) != len(used):
        raise ValueError("each argument must appear exactly once in argv")
    for name, spec in arguments.items():
        if not PLACEHOLDER.fullmatch("{" + name + "}") or not isinstance(spec, dict):
            raise ValueError(f"argument {name} is malformed")
        kind = spec.get("kind")
        if kind == "path":
            if set(spec) - {"kind", "suffix", "exists"}:
                raise ValueError(f"argument {name} has unsupported fields")
            suffix = spec.get("suffix", [])
            if (not isinstance(suffix, list) or len(suffix) > 8 or
                    # A compound suffix such as .src.md has at most two parts.
                    any(not isinstance(s, str) or not re.fullmatch(r"(?:\.[A-Za-z0-9]{1,16}){1,2}", s) for s in suffix)):
                raise ValueError(f"argument {name} suffix must list extensions such as .md")
            if "exists" in spec and type(spec["exists"]) is not bool:
                raise ValueError(f"argument {name} exists must be true or false")
        elif kind == "enum":
            values = spec.get("values")
            if set(spec) != {"kind", "values"} or not isinstance(values, list) or not 1 <= len(values) <= 64:
                raise ValueError(f"argument {name} enum needs one to 64 values")
            for value in values:
                text(value, "enum value")
        elif kind == "pattern":
            pattern = spec.get("pattern")
            if set(spec) != {"kind", "pattern"} or not isinstance(pattern, str) or not pattern or len(pattern) > 200:
                raise ValueError(f"argument {name} pattern must be a regular expression of at most 200 characters")
            try:
                re.compile(pattern)
            except re.error:
                raise ValueError(f"argument {name} pattern is not a valid regular expression") from None
        else:
            raise ValueError(f"argument {name} kind must be path, enum or pattern")
    if type(descriptor["runs_workspace_code"]) is not bool:
        raise ValueError("runs_workspace_code must be true or false")
    integer(descriptor["timeout_seconds"], "timeout_seconds", 1, 600)
    integer(descriptor["output_bytes"], "output_bytes", 1, 65536)
    extra = descriptor.get("extra_read", [])
    if (not isinstance(extra, list) or len(extra) > 16 or
            any(not isinstance(d, str) or not d.startswith("/") or "\0" in d for d in extra)):
        raise ValueError("extra_read must list absolute directories")
    if "path" in descriptor:
        text(descriptor["path"], "path", 1024)
    if "background" in descriptor and type(descriptor["background"]) is not bool:
        raise ValueError("background must be true or false")
    if "ipc_sockets" in descriptor and type(descriptor["ipc_sockets"]) is not bool:
        raise ValueError("ipc_sockets must be true or false")
    if "max_seconds" in descriptor:
        if not descriptor.get("background"):
            raise ValueError("max_seconds needs background true")
        integer(descriptor["max_seconds"], "max_seconds", 1, 3600)
    for field in ("listen_ports", "connect_ports"):
        if field in descriptor:
            ports = descriptor[field]
            if not isinstance(ports, list) or not 1 <= len(ports) <= 8:
                raise ValueError(f"{field} must list one to eight ports")
            for port in ports:
                integer(port, f"{field} entry", 1024, 65535)
            if len(set(ports)) != len(ports):
                raise ValueError(f"{field} must not repeat a port")
    if "allowed_hosts" in descriptor:
        hosts = descriptor["allowed_hosts"]
        if not isinstance(hosts, list) or not 1 <= len(hosts) <= 16:
            raise ValueError("allowed_hosts must list one to 16 entries")
        normal = [egress_rules.canonical_entry(entry) for entry in hosts]
        if len(set(normal)) != len(normal):
            raise ValueError("allowed_hosts must not repeat an entry")
        descriptor = dict(descriptor, allowed_hosts=normal)
    if "key_env" in descriptor:
        names = descriptor["key_env"]
        if (not isinstance(names, list) or not 1 <= len(names) <= 4 or len(set(names)) != len(names)
                or any(not isinstance(n, str) or not KEY_NAME.fullmatch(n) or n in KEY_RESERVED or n.startswith(("PRAXIS_", "FRAMEX_AGENTS_"))
                       for n in names)):
            raise ValueError("key_env must list one to four distinct upper-case variable names (not PATH, proxies or agent variables)")
        if "allowed_hosts" not in descriptor:
            raise ValueError("key_env needs allowed_hosts: a credential is only passed to a command that reaches named hosts")
    if "variants" in descriptor:
        validate_variants(descriptor["variants"], arguments)
    return json.loads(encode(descriptor))


def validate_variants(variants, arguments):
    """variants = {"argument": <enum argument>, "values": {<each enum value>: {"deny_read": [<relative path>]}}}."""
    if not isinstance(variants, dict) or set(variants) != {"argument", "values"}:
        raise ValueError("variants must hold exactly argument and values")
    name = variants["argument"]
    if not isinstance(name, str) or name not in arguments or arguments[name].get("kind") != "enum":
        raise ValueError("variants argument must name an enum argument")
    values = variants["values"]
    if not isinstance(values, dict) or set(values) != set(arguments[name]["values"]):
        raise ValueError(f"variants values must have exactly one entry for each value of {name}")
    for value, entry in values.items():
        if not isinstance(entry, dict) or set(entry) - {"deny_read"}:
            raise ValueError(f"variants entry {value} takes only deny_read")
        paths = entry.get("deny_read", [])
        if not isinstance(paths, list) or len(paths) > DENY_READ_PATHS:
            raise ValueError(f"variants {value} deny_read must list at most {DENY_READ_PATHS} paths")
        for path in paths:
            text(path, f"variants {value} deny_read entry")
            parts = path.split("/")
            if not path or path.startswith("/") or any(part in ("", ".", "..") for part in parts):
                raise ValueError(f"variants {value} deny_read entry {path!r} must be a relative path inside the "
                                 "workspace (no leading /, no empty, . or .. parts)")


def run_denials(binding, command, arguments, locked=None):
    """Paths one run must deny: its selected variant's own list (declared order), then every other locked path
    (sorted) that the lock's allowance does not open for this command and selected value. locked is
    locks.recorded() ({path: {source command: [allowing values]}}); it decides for every path it holds, so a later
    command whose variants list the same path gets no allowance. A path locked only by the current binding (not
    stored yet) takes its allowance from the binding. A command without variants is allowed nothing."""
    from .locks import binding_locks
    descriptor = binding["commands"][command]["descriptor"]
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    variants = descriptor.get("variants")
    value = arguments[variants["argument"]] if variants else None
    locked = dict(locked or {})
    allowances = {**binding_locks(binding), **locked}
    out = list(dict.fromkeys(selected_variant(descriptor, arguments)["deny_read"]))
    for path in sorted(allowances):
        if path not in out and not (value is not None and value in allowances[path].get(command, [])):
            out.append(path)
    return out


def selected_variant(descriptor, arguments):
    """The variant for one call's arguments (a dict, or its JSON text): {"deny_read": [relative paths]};
    no denial for a descriptor without variants."""
    variants = descriptor.get("variants")
    if not variants:
        return {"deny_read": []}
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    entry = variants["values"][arguments[variants["argument"]]]
    return {"deny_read": list(entry.get("deny_read", []))}


def restrict_variants(binding, option):
    """Validate a task's allow_variants option {command: {argument: [values]}} against its bound commands.
    Each command must be selected, have variants keyed by that argument, and each value must be one of the
    argument's enum values; every selected command with variants must be listed (R20). Returns the option with values in enum order (the stored form)."""
    if not isinstance(option, dict) or not option:
        raise ValueError("allow_variants names no command; use {command: {argument: [values]}}")
    selected = (binding or {}).get("commands") or {}
    result = {}
    for command, entry in sorted(option.items()):
        if command not in selected:
            raise ValueError(f"allow_variants: {command} is not selected for this task; select the command first")
        variants = selected[command]["descriptor"].get("variants")
        if not variants:
            raise ValueError(f"allow_variants: {command} has no variants")
        if not isinstance(entry, dict) or len(entry) != 1:
            raise ValueError(f"allow_variants: {command} takes exactly one argument, {variants['argument']}")
        (argument, values), = entry.items()
        if argument != variants["argument"]:
            raise ValueError(f"allow_variants: {command} has variants keyed by {variants['argument']}, not {argument}")
        if not isinstance(values, list):
            raise ValueError(f"allow_variants: {command} {argument} must be a list of values")
        if not values:
            raise ValueError(f"allow_variants: {command} {argument}: allow at least one value")
        if len(set(map(str, values))) != len(values):
            raise ValueError(f"allow_variants: {command} {argument} repeats a value")
        declared = selected[command]["descriptor"]["arguments"][argument]["values"]
        for value in values:
            if value not in declared:
                raise ValueError(f"allow_variants: {command} {argument} has no value {value}; values: {', '.join(declared)}")
        result[command] = {argument: [value for value in declared if value in values]}
    # Ruling R20: an unlisted sibling with variants (run-notebook beside run-analysis) would reach every value.
    missing = sorted(name for name, item in selected.items() if item["descriptor"].get("variants") and name not in result)
    if missing:
        raise ValueError(f"allow_variants must list every selected command with variants; missing: {', '.join(missing)}")
    return result


def parse_allow_variants(entries):
    """CLI --allow-variant COMMAND:ARGUMENT=VALUE (repeatable; values for one command and argument accumulate).
    None for no entries; the result is validated against the task's commands by restrict_variants."""
    result = {}
    for entry in entries or []:
        command, colon, rest = entry.partition(":")
        argument, equals, value = rest.partition("=")
        if not (colon and equals and command and argument and value):
            raise ValueError(f"--allow-variant {entry!r}: use COMMAND:ARGUMENT=VALUE, e.g. run-analysis:mode=explore")
        values = result.setdefault(command, {}).setdefault(argument, [])
        if value not in values:
            values.append(value)
    return result or None


def variant_facts(restriction, binding):
    """Native facts of a task's variant restriction (policies/variants.fx reads them): per restricted command,
    the values it allows and the other enum values, which it refuses."""
    from framex.tools import literal
    lines = []
    for index, (command, entry) in enumerate(sorted(restriction.items()), 1):
        (argument, values), = entry.items()
        declared = binding["commands"][command]["descriptor"]["arguments"][argument]["values"]
        slots = [f"allows -> {literal(value)}" for value in values]
        slots += [f"refuses -> {literal(value)}" for value in declared if value not in values]
        lines.append(f"variantRestriction{index}:VariantRestriction[command -> {literal(command)}; "
                     f"argument -> {literal(argument)}; {'; '.join(slots)}].")
    return "\n".join(lines) + "\n"


def variant_measurement(restriction, measured):
    """Plan-receipt facts for each run or start of a task with allow_variants (measured: the normalized proposal
    with commands.measurement applied): variantApplies (a selected, restricted command with valid arguments) and
    then the command, the restricted argument, its value and the refusal text. The rules in policies/variants.fx
    decide; other proposals measure nothing."""
    if measured.get("kind") not in ("run", "start"):
        return {}
    command = measured.get("command")
    if command not in restriction or not measured.get("commandSelected") or not measured.get("argumentsValid"):
        return {"variantApplies": False}
    (argument, allowed), = restriction[command].items()
    value = json.loads(measured["arguments"])[argument]
    return {"variantApplies": True, "variantCommand": command, "variantArgument": argument, "variantValue": value,
            "variantRefusal": f"{command} {argument}={value} is not allowed in this task; allowed: {', '.join(allowed)}"}


def extend_granted(policy, slot, start=None):
    """Add `slot -> true` to the single granted rule of a composed policy. start is the rule's text up to its
    closing bracket that must occur exactly once (default: the ungated rule, a prefix of every gated form)."""
    start = start or GRANTED[:-2]
    if policy.count(start) != 1:
        raise ValueError(f"assistant policy has no single granted rule to extend with {slot}")
    at = policy.index(start)
    end = policy.index("].", at)
    return policy[:end] + f"; {slot} -> true" + policy[end:]


def tables(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS command_versions (
        name TEXT NOT NULL, version INTEGER NOT NULL, descriptor TEXT NOT NULL,
        sha256 TEXT NOT NULL, program_sha256 TEXT NOT NULL, created REAL NOT NULL,
        PRIMARY KEY(name,version));
      -- Trust rows are never deleted: run receipts reference their id. Revoking sets `revoked`.
      CREATE TABLE IF NOT EXISTS workspace_trust (
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, granted REAL NOT NULL, revoked REAL, os_user TEXT NOT NULL);
      CREATE UNIQUE INDEX IF NOT EXISTS workspace_trust_active ON workspace_trust(workspace) WHERE revoked IS NULL;
      -- Pre-run workspace snapshot of a _praxis_run call, stored after its intent and before the start,
      -- so resolve can show what a run whose host died changed. Rows are retained as evidence and never
      -- deleted, so the table grows by one snapshot per run.
      -- Locked paths (locks.py): an absolute resolved path, the identities of its existing ancestor chain and the
      -- allowance of its source command, written when a task selecting a command with variants is created and
      -- enforced for every later task whose workspace contains the path. Never deleted here.
      CREATE TABLE IF NOT EXISTS path_locks (
        path TEXT NOT NULL, chain TEXT NOT NULL, source_command TEXT NOT NULL, allowed TEXT NOT NULL,
        created REAL NOT NULL, PRIMARY KEY(path, source_command));
      CREATE TABLE IF NOT EXISTS run_snapshots (
        task TEXT NOT NULL, call TEXT NOT NULL, snapshot TEXT NOT NULL, created REAL NOT NULL,
        PRIMARY KEY(task,call));
    """)


def _resolved(workspace):
    return str(Path(workspace).resolve())


def state_dir(db):
    """Directory of the main database file (also holds its -wal, -shm and .lock siblings), or None."""
    for row in db.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2]).resolve().parent
    return None


def state_inside(db, workspace):
    from .command_runner import contains
    directory = state_dir(db)
    return directory is not None and contains(workspace, directory)


def trust(db, workspace):
    """Trust one workspace (resolved path) for model-authored code; idempotent while active."""
    import getpass
    import uuid
    path = _resolved(workspace)
    if not Path(path).is_dir():
        raise ValueError("workspace must be an existing directory")
    if state_inside(db, path):
        raise ValueError("the agent state database lies inside this workspace, so code run there could alter it; "
                         "use --db with a path outside the folder")
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    began = not db.in_transaction
    if began:
        db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT id FROM workspace_trust WHERE workspace=? AND revoked IS NULL", (path,)).fetchone()
        if row:
            identifier = row[0]
        else:
            identifier = "trust-" + uuid.uuid4().hex[:16]
            db.execute("INSERT INTO workspace_trust VALUES(?,?,?,NULL,?)", (identifier, path, time.time(), user))
        if began:
            db.commit()
    except BaseException:
        if began:
            db.rollback()
        raise
    return identifier


def untrust(db, workspace):
    with db:
        return db.execute("UPDATE workspace_trust SET revoked=? WHERE workspace=? AND revoked IS NULL",
                          (time.time(), _resolved(workspace))).rowcount > 0


def trusted(db, workspace):
    row = db.execute("SELECT id FROM workspace_trust WHERE workspace=? AND revoked IS NULL",
                     (_resolved(workspace),)).fetchone()
    return row[0] if row else None


def trust_list(db):
    return [dict(r) for r in db.execute(
        "SELECT id,workspace,granted,revoked,os_user FROM workspace_trust ORDER BY granted,id")]


def register(db, path):
    descriptor = validate(json.loads(Path(path).read_text()))
    program = Path(descriptor["program"])
    if not program.is_file():
        raise ValueError("program must be an existing regular file")
    digest = program_hash(program)
    with db:
        last = db.execute("SELECT MAX(version) FROM command_versions WHERE name=?", (descriptor["name"],)).fetchone()[0] or 0
        sha = fingerprint(descriptor)
        db.execute("INSERT INTO command_versions VALUES(?,?,?,?,?,?)", (
            descriptor["name"], last + 1, encode(descriptor), sha, digest, time.time()))
    return {"name": descriptor["name"], "version": last + 1, "sha256": sha, "program_sha256": digest}


def latest(db, name):
    row = db.execute("SELECT * FROM command_versions WHERE name=? ORDER BY version DESC LIMIT 1", (name,)).fetchone()
    if row is None:
        raise ValueError("unknown command: " + str(name))
    descriptor = json.loads(row["descriptor"])
    if validate(descriptor) != descriptor or fingerprint(descriptor) != row["sha256"]:
        raise ValueError("command descriptor fingerprint mismatch")
    return row, descriptor


def inventory(db):
    names = [r[0] for r in db.execute("SELECT DISTINCT name FROM command_versions ORDER BY name")]
    result = []
    for name in names:
        row, descriptor = latest(db, name)
        result.append({"name": name, "version": row["version"], "sha256": row["sha256"],
                       "program_sha256": row["program_sha256"], "description": descriptor["description"],
                       "runs_workspace_code": descriptor["runs_workspace_code"]})
    return result


def bind(db, names):
    names = [] if names is None else names
    if not isinstance(names, list) or len(names) > 16 or len(set(map(str, names))) != len(names):
        raise ValueError("select at most sixteen distinct commands")
    commands = {}
    for name in sorted(names):
        row, descriptor = latest(db, name)
        commands[name] = {"descriptor": descriptor, "sha256": row["sha256"], "program_sha256": row["program_sha256"]}
    return {"version": VERSION, "commands": commands}


def lock_guard(db, workspace, binding, command):
    """For expand: a check(resolved path, argument values) that names the lock covering a path argument this run
    would deny (Lock.reason), or None without locks. Final review finding 4: the lock is checked before the
    argument's existence, so a must-exist argument gives no existence oracle on a locked path."""
    from .locks import for_workspace, recorded
    lock = for_workspace(db, workspace)
    if lock is None:
        return None

    def check(path, values):
        hit = lock.match(path)
        if not hit:
            return None
        try:
            denied = run_denials(binding, command, values, recorded(db, workspace))
        except (KeyError, TypeError, ValueError, OSError):
            denied = [hit]  # arguments not yet valid: fail closed
        return lock.reason(hit) if hit in denied else None
    return check


def expand(spec, workspace, arguments_json, guard=None):
    from .runtime import file_path
    try:
        values = json.loads(arguments_json)
    except (TypeError, ValueError):
        raise ValueError("arguments must be a JSON object") from None
    declared = spec["arguments"]
    if not isinstance(values, dict):
        raise ValueError("arguments must be a JSON object")
    if set(values) != set(declared):
        raise ValueError("arguments must be exactly: " + ", ".join(sorted(declared)) +
                         (f"; unexpected: {', '.join(sorted(set(values) - set(declared)))}" if set(values) - set(declared) else "") +
                         (f"; missing: {', '.join(sorted(set(declared) - set(values)))}" if set(declared) - set(values) else ""))
    out = {}
    for name, rule in declared.items():
        value = values[name]
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        if "\0" in value or len(value.encode()) > 1024:
            raise ValueError(f"{name} must be at most 1024 UTF-8 bytes without NUL")
        if value.startswith("-"):
            raise ValueError(f"{name} must not start with '-'")
        if rule["kind"] == "path":
            suffix = rule.get("suffix", [])
            if suffix and not any(value.endswith(s) for s in suffix):
                raise ValueError(f"{name} must end with " + " or ".join(suffix))
            # Exactly "." names the workspace root (a test folder, for example); every other value
            # passes the file containment check, which refuses the root itself.
            resolved = Path(workspace).resolve(strict=True) if value == "." else file_path(workspace, value)
            reason = guard(resolved, values) if guard and "exists" in rule and value != "." else None
            if reason:
                raise ValueError(reason)
            if "exists" in rule and resolved.exists() != rule["exists"]:
                raise ValueError(f"{name} must {'exist' if rule['exists'] else 'not exist yet'}: {value}")
            out[name] = "." if value == "." else "./" + value
        elif rule["kind"] == "enum":
            if value not in rule["values"]:
                raise ValueError(f"{name} must be one of: " + ", ".join(rule["values"]))
            out[name] = value
        else:
            if not re.fullmatch(rule["pattern"], value):
                raise ValueError(f"{name} must fully match the pattern {rule['pattern']}")
            out[name] = value
    argv = [out[PLACEHOLDER.fullmatch(item).group(1)] if PLACEHOLDER.fullmatch(item) else item for item in spec["argv"]]
    guard = GIT_GUARD if Path(spec["program"]).name == "git" else []
    return [spec["program"], *guard, *argv]


# The composed assistant policy of a task with commands requires commandClear
# for granted (policies/commands.fx). Tasks without commands keep the original text.
GRANTED = "?S[granted -> true] <- ?S[capabilityGranted -> true; inputGateClear -> true; contentClear -> true]."
GATED = "?S[granted -> true] <- ?S[capabilityGranted -> true; inputGateClear -> true; contentClear -> true; commandClear -> true]."
CHANGE_TOOLS = ("_praxis_write", "_praxis_edit", "_praxis_restore")
CHANGED_ENTRIES = 64
CHANGED_BYTES = 16384
ROW_BYTES = 16384
REPLY_BYTES = 196608
# Post-run work after a deadline kill: kill grace, two drains, up to two containment searches of
# three bounded lsof/ps calls each, plus reply slack. The two post-run workspace scans are added
# per run from the measured duration of the pre-run snapshot.
RUN_MARGIN = 30
# Host bound allowance for a typical workspace (each scan under one second): the two post-run scans
# counted as 2 * ceil(scan) = 2 s, the pre-run scan with the provenance check about 1 s, 1 s lost to
# rounding down the remaining time, and 1 s slack. With it a command gets its full descriptor
# timeout unless the task's --timeout is lower (runtime.run).
SCAN_ALLOWANCE = 5
RUN_HOST_SECONDS = 600  # catalog bound of the _praxis_run host request
CONNECTIONS_SHOWN = 64  # proxy log entries in a run receipt; the full log is in the journal event command_run


def gate(policy):
    if policy.count(GRANTED) != 1:
        raise ValueError("assistant policy has no single granted rule to gate for commands")
    return policy.replace(GRANTED, GATED)


def snapshot_fingerprint(files):
    """Content identity of a workspace snapshot; unhashed files by size, mtime and inode."""
    return fingerprint({path: [item.get("sha256"), item.get("size")] if item.get("sha256") else
                        [None, item.get("size"), item.get("mtime_ns"), item.get("ino")]
                        for path, item in files.items()})


def current_hash(root, relative):
    """SHA-256 of a regular file below root, without following a final symlink; None otherwise."""
    import os
    import stat
    from .runtime import file_path
    try:
        target = file_path(root, relative)
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except (OSError, ValueError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        digest = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


def successful_runs(db, names, task=None):
    """(task, call, event payload) of the runs of the named commands that succeeded, in journal order: the event
    command_run records exit code 0, no timeout and no cancellation, and the call's reply is recorded and ok with
    exit code 0 (an uncertain call, journalled before its reply, does not count). Background processes never
    count, nor do events journalled before exit_code was recorded. task limits the result to one task."""
    # One query: each event with its call's reply (NULL while the call is uncertain).
    query = ("SELECT e.task, e.payload, c.reply FROM events e LEFT JOIN calls c "
             "ON c.task=e.task AND c.name=json_extract(e.payload, '$.call') WHERE e.kind='command_run'"
             + (" AND e.task=?" if task else "") + " ORDER BY e.seq")
    found = []
    for owner, payload, reply in db.execute(query, (task,) if task else ()):
        value = json.loads(payload)
        if (value.get("command") not in names or value.get("process") or value.get("lifetime")
                or value.get("exit_code") != 0 or value.get("timed_out") is not False
                or value.get("cancelled") is not False):
            continue
        if reply is None:
            continue
        reply = json.loads(reply)
        if not reply.get("ok") or reply.get("output", {}).get("exit_code") != 0:
            continue
        found.append((owner, value["call"], value))
    return found


def _run_effects(db):
    """Full changed lists of run receipts, keyed by (task, call); journalled by the host before the reply."""
    effects = {}
    for task, payload in db.execute("SELECT task, payload FROM events WHERE kind='command_run' ORDER BY seq"):
        value = json.loads(payload)
        effects[(task, value["call"])] = value
    return effects


# Provenance (spec section 3, controller rulings 10, 12, 16 and 17).
# Content-addressed: a non-empty regular workspace file is model-authored when its current SHA-256
# equals the after-hash of any model effect recorded anywhere in this state database (any task, any
# workspace): a confirmed write, edit or restore, a file a tainted run created or changed, or a
# difference that resolve journalled for an uncertain run. Paths, folder spellings, nesting, moves and
# copies do not matter; identical content in another workspace counts too (fails closed). Empty files
# are exempt. A change by the user clears a file (its hash differs).
# A tainted output that was not hashed (byte ceiling) keeps an identity marker (size, mtime, inode),
# or counts while it exists when even that is unknown; it is located by file identity (device, inode
# of the workspace folder), so a parent, nested or case-variant workspace sees it too.
# A run is tainted when any model-authored file exists in its workspace at run time. Only an untainted
# run (no model-authored file at all) clears what it creates or changes: that file, while it keeps its
# identity and content, no longer counts, unless the model produces the same content again later.
# Limit: effects recorded in other state databases are unknown to this measure.
# Host bound: tasks with commands raise the engine's one global host request timeout to
# min(timeout, max(120, longest command timeout + RUN_MARGIN + SCAN_ALLOWANCE)) (runtime.run), so
# model and MCP host calls of such tasks may also wait that long.


def _location(workspace, relative):
    return os.path.normpath(os.path.join(_resolved(workspace), relative))


def model_effects(db):
    """(hashes, markers, clearances) from every task in this state database.
    hashes: after-hash -> time of its latest model effect; markers: absolute location -> marker of a
    hashless tainted output (None once a later effect replaced it); clearances: (device, inode, sha256,
    time) of untainted run outputs."""
    timeline = []
    for row in db.execute("SELECT c.request, c.reply, c.started, t.workspace FROM calls c JOIN tasks t ON t.id=c.task "
                          "WHERE c.reply IS NOT NULL"):
        request = json.loads(row["request"])
        if request["tool"] not in CHANGE_TOOLS:
            continue
        reply = json.loads(row["reply"])
        output = reply.get("output") if reply.get("ok") else None
        if isinstance(output, dict) and isinstance(output.get("sha256"), str) and isinstance(output.get("path"), str):
            timeline.append((row["started"], 0, row["workspace"], True,
                             [{"path": output["path"], "sha256": output["sha256"], "change": "changed"}]))
    # A run event exists once the run ended, whether or not its reply was journalled afterwards.
    for row in db.execute("SELECT e.kind, e.payload, e.created, e.seq, t.workspace FROM events e JOIN tasks t ON t.id=e.task "
                          "WHERE e.kind IN ('command_run','operator_resolution') ORDER BY e.seq"):
        value = json.loads(row["payload"])
        if row["kind"] == "command_run":
            # A run that used the network (network_used) is tainted like one that ran with model-authored files.
            tainted = value.get("tainted", True) or value.get("network_used", False)
            # A background process's changed list spans its lifetime (lifetime: true), so it may contain changes
            # made meanwhile by others: an untainted one neither clears markers nor issues clearances.
            if value.get("lifetime") and not tainted:
                continue
            timeline.append((row["created"], row["seq"], row["workspace"], tainted, value.get("changed", [])))
        elif value.get("tainted_changes"):
            timeline.append((row["created"], row["seq"], row["workspace"], True, value["tainted_changes"]))
    hashes, markers, clearances = {}, {}, []
    for moment, _, workspace, tainted, changed in sorted(timeline, key=lambda item: item[:2]):
        for item in changed:
            try:
                location = _location(workspace, item["path"])
            except (KeyError, TypeError, OSError):
                continue
            if item.get("change") == "deleted":
                markers[location] = None
            if item.get("change") not in WRITTEN:
                continue
            markers[location] = None
            if not tainted:
                if item.get("sha256") and item.get("file_id"):
                    clearances.append((*item["file_id"], item["sha256"], moment))
            elif item.get("sha256"):
                hashes[item["sha256"]] = max(hashes.get(item["sha256"], moment), moment)
            elif item.get("identity"):
                markers[location] = ("identity", item["identity"])
            else:
                markers[location] = ("exists",)
    return hashes, markers, clearances


def _relative(root_state, location):
    """location relative to the folder whose identity is root_state, found by file identity; or None."""
    try:
        current, parts = Path(os.path.dirname(location)).resolve(), [os.path.basename(location)]
        while True:
            state = os.stat(current)
            if (state.st_dev, state.st_ino) == (root_state.st_dev, root_state.st_ino):
                return Path(*reversed(parts)).as_posix()
            if current.parent == current:
                return None
            parts.append(current.name)
            current = current.parent
    except OSError:
        return None


def model_authored(db, workspace, files=None):
    """Workspace-relative paths of model-authored files (see the provenance note above). files is a
    snapshot of the workspace (command_runner.snapshot); without it the workspace is scanned here.
    Raises Refused when the workspace cannot be read completely."""
    from .command_runner import SNAPSHOT_LIMIT, snapshot
    root = Path(workspace).resolve()
    hashes, markers, clearances = model_effects(db)
    if not hashes and not any(markers.values()):
        return []
    files = snapshot(root, SNAPSHOT_LIMIT) if files is None else files
    root_state = os.stat(root)
    found, seen = set(), set()
    for path, item in files.items():
        if path.endswith("/") or not item.get("size"):
            continue
        digest = item.get("sha256") or current_hash(root, path)
        if digest not in hashes:
            continue
        try:
            info = os.lstat(root / path)
        except OSError:
            continue
        identity = (info.st_dev, info.st_ino)
        if any((device, inode, sha) == (*identity, digest) and moment > hashes[digest]
               for device, inode, sha, moment in clearances):
            continue
        found.add(path)
        seen.add(identity)
    for location, marker in markers.items():
        if marker is None:
            continue
        relative = _relative(root_state, location)
        if relative is None:
            continue
        try:
            info = os.lstat(location)
        except OSError:
            continue
        if (not stat.S_ISREG(info.st_mode) or not info.st_size or (info.st_dev, info.st_ino) in seen or
                (marker[0] == "identity" and [info.st_size, info.st_mtime_ns, info.st_ino] != marker[1])):
            continue
        found.add(relative)
        seen.add((info.st_dev, info.st_ino))
    return sorted(found)


def git_dir_paths(paths):
    return [path for path in paths if ".git" in (part.casefold() for part in Path(path).parts)]


def exposure(descriptor, workspace, db, files=None):
    """(runs as code, model-authored paths that make it a code run, tainted) for one valid run.
    A Git command is a code run when a model-authored path lies below .git: Git executes
    configuration and hooks. A run is tainted when any model-authored file exists (ruling 17)."""
    authored = model_authored(db, workspace, files)
    relevant = authored if descriptor["runs_workspace_code"] else (
        git_dir_paths(authored) if Path(descriptor["program"]).name == "git" else [])
    return descriptor["runs_workspace_code"] or bool(relevant), relevant, bool(authored)


def _inside(workspace, path):
    """contains() for a path that may not exist yet: its deepest existing ancestor decides."""
    from .command_runner import contains
    current = Path(os.path.abspath(path))
    while not os.path.lexists(current) and current.parent != current:
        current = current.parent
    return contains(workspace, current)


def toolchain_inside(descriptor, workspace):
    """The refusal reason when anything a run executes or reads as code, or the agent itself, lies
    inside the workspace (a run, or the model, could change it); None otherwise."""
    import sys
    import framex
    from .command_runner import DEFAULT_PATH
    program = Path(descriptor["program"])
    candidates = [("the program", program), ("the program's folder", program.parent)]
    try:
        candidates.append(("the program's folder", program.resolve().parent))
    except OSError:
        pass
    candidates += [("an extra_read folder", Path(d)) for d in descriptor.get("extra_read", [])]
    for entry in descriptor.get("path", DEFAULT_PATH).split(":"):
        if not entry.startswith("/"):
            return ("this command cannot run here: its PATH has an empty or relative entry, which names the "
                    "workspace; the run was not started")
        candidates.append(("a PATH folder", Path(entry)))
    candidates += [("the FrameX-Agents code", Path(__file__).resolve().parent),
                   ("the FrameX code", Path(framex.__file__).resolve().parent),
                   ("the Python interpreter", Path(sys.executable)),
                   ("the Python interpreter", Path(sys.executable).resolve())]
    if os.environ.get("PRAXIS_BINARY"):
        candidates.append(("the FrameX binary", Path(os.environ["PRAXIS_BINARY"])))
    for label, path in candidates:
        if _inside(workspace, path):
            return (f"this command cannot run here: {label} ({path}) lies inside the workspace, so a run or the model "
                    "could change it; use a workspace that does not contain it. The run was not started")
    return None


def touches_git_dir(binding, proposal, workspace):
    """A file change below a .git component while a Git command is selected for this task."""
    if proposal.get("kind") not in ("write", "edit", "restore") or not any(
            Path(item["descriptor"]["program"]).name == "git" for item in binding["commands"].values()):
        return False
    path = proposal.get("path")
    if not isinstance(path, str):
        return False
    parts = [part.casefold() for part in Path(path).parts]
    try:
        from .runtime import file_path
        root = Path(workspace).resolve()
        parts += [part.casefold() for part in file_path(root, path).relative_to(root).parts]
    except (OSError, ValueError):
        pass
    return ".git" in parts


def trust_question(paths, workspace):
    import shlex
    shown = ", ".join(paths[:20]) + (f" and {len(paths) - 20} more" if len(paths) > 20 else "")
    return ("This command runs workspace code that the model wrote or changed, and this workspace is not trusted. "
            f"Files whose current content comes from the model's work (its writes, edits and restores, or outputs of "
            f"runs made while such files existed): {shown}. If you trust this workspace, run "
            f"framex-agents trust {shlex.quote(str(Path(workspace).resolve()))} and ask again; "
            "otherwise review or remove these files first.")


def measurement(binding, proposal, workspace, db, calls=()):
    """Host observations for one proposal; the rules in policies/commands.fx decide."""
    result = {"commandSelected": False, "argumentsValid": False, "argumentsError": "", "runsWorkspaceCode": False,
              "modelAuthoredCount": 0, "workspaceTrusted": False, "trustId": "", "repeatsUnchanged": False,
              "touchesGitDir": touches_git_dir(binding, proposal, workspace)}
    # A background start passes the same gates as a run (policies/processes.fx mirrors them for "start").
    if proposal.get("kind") not in ("run", "start"):
        return result
    item = binding["commands"].get(proposal.get("command"))
    if item is None:
        return result
    result["commandSelected"] = True
    try:
        argv = expand(item["descriptor"], workspace, proposal.get("arguments"),
                      lock_guard(db, workspace, binding, proposal.get("command")))
    except ValueError as exc:
        result["argumentsError"] = str(exc) or "arguments are invalid"
        return result
    from .runtime import Refused
    reason = toolchain_inside(item["descriptor"], workspace)
    if reason:
        result["argumentsError"] = reason
        return result
    try:
        code, relevant, _ = exposure(item["descriptor"], workspace, db)
    except Refused as exc:
        result["argumentsError"] = str(exc)
        return result
    result["argumentsValid"] = True
    result["runsWorkspaceCode"] = code
    result["modelAuthoredCount"] = len(relevant)
    if relevant:
        result["trustQuestion"] = trust_question(relevant, workspace)
        identifier = trusted(db, workspace)
        result["workspaceTrusted"] = identifier is not None
        result["trustId"] = identifier or ""
    if proposal["kind"] == "run":
        result["repeatsUnchanged"] = repeats_unchanged(db, proposal["command"], argv, workspace, calls)
    return result


def repeats_unchanged(db, command, argv, workspace, calls):
    """The most recent earlier confirmed run in this task with the same command and argv has an
    after-snapshot equal to the current workspace snapshot."""
    from .command_runner import snapshot
    from .runtime import Refused
    earlier = []
    for call in calls:
        request = json.loads(call["request"])
        if request["tool"] != "_praxis_run" or not call["reply"] or not json.loads(call["reply"]).get("ok"):
            continue
        if request["parameters"].get("command") == command:
            earlier.append((call["task"], call["name"]))
    if not earlier:
        return False
    effects = _run_effects(db)
    same = [effects[key] for key in earlier if effects.get(key, {}).get("argv") == argv]
    if not same or not same[-1].get("after"):
        return False
    try:
        current = snapshot_fingerprint(snapshot(workspace))
    except Refused:
        return False
    return current == same[-1]["after"]


def _bounded_changed(changed):
    shown, size = [], 2
    for item in changed[:CHANGED_ENTRIES]:
        size += len(encode(item).encode()) + 2
        if size > CHANGED_BYTES:
            break
        shown.append(item)
    return shown


def run_changes(db, task, call, output):
    """The changed files of a run reply: the shown list, or, when the reply was truncated, the full list of
    that call's command_run journal event (a missing event, as in old journals, keeps the shown list)."""
    shown = json.loads(output["changed"])
    if db is None or output.get("changed_count", len(shown)) <= len(shown):
        return shown
    for (payload,) in db.execute("SELECT payload FROM events WHERE task=? AND kind='command_run' ORDER BY seq", (task,)):
        value = json.loads(payload)
        if value.get("call") == call and not value.get("process") and isinstance(value.get("changed"), list):
            return value["changed"]
    return shown


def _bounded_rows(rows):
    shown, size = [], 0
    for row in rows[:64]:
        size += len(row["changedPath"].encode())
        if size > ROW_BYTES:
            break
        shown.append(row)
    return shown


def exit_code(result):
    """The catalog exit code of a runner result: 128 plus the signal number when it ended by a signal."""
    import signal as signals
    name = result.get("signal")
    if name is not None:
        try:
            return 128 + signals.Signals[name].value
        except KeyError:
            return 128 + signals.SIGKILL.value
    return result["exit_code"] if type(result.get("exit_code")) is int and result["exit_code"] >= 0 else 128


def shape(result, evidence, descriptor):
    """The catalog output of _praxis_run from the runner's result; the rest stays in the evidence."""
    name = result.get("signal")
    exit_code_value = exit_code(result)
    changed = result["changed"]
    shown = _bounded_changed(changed)
    rows = _bounded_rows(result["rows"])
    output = {"exit_code": exit_code_value, "timed_out": bool(result.get("timed_out")),
              "seconds": f"{float(result['seconds']):.3f}", "stdout": result["stdout"], "stderr": result["stderr"],
              "changed": encode(shown), "changed_count": len(changed), "rows": rows}
    evidence = dict(evidence, exit_status=result.get("exit_code"), signal=name,
                    stdout_bytes=result["stdout_bytes"], stderr_bytes=result["stderr_bytes"],
                    escaped_processes=result.get("escaped_processes"),
                    snapshot_note=result.get("snapshot_note"), timeout_seconds=descriptor["timeout_seconds"],
                    exit_code_rule="128 plus the signal number when the run ended by a signal",
                    changed_shown=len(shown), rows_shown=len(rows),
                    changed_scope="output.changed lists at most the first entries; the full list is in the "
                                  "journal event command_run",
                    provenance_scope="A non-empty file is model-authored when its current SHA-256 equals the after-hash "
                                     "of a model effect recorded in this state database for any workspace, or when it is an "
                                     "unhashed model output found by file identity; effects recorded in other state databases "
                                     "are unknown to this measure.")
    # The reply must fit the 256 KiB receipt bound; keep the tails' ends.
    while len(encode({"output": output, "evidence": evidence}).encode()) > REPLY_BYTES and (output["stdout"] or output["stderr"]):
        for key in ("stdout", "stderr"):
            value = output[key]
            output[key] = value[len(value) // 2:] if len(value) > 64 else ""
        evidence["output_shortened"] = "stdout and stderr tails shortened to fit the receipt bound"
    return output, evidence


def changes_since_intention(db, task, call):
    """For an uncertain _praxis_run call: (changes, note) between the stored pre-run snapshot and the
    current workspace; changes is None when no difference can be given, and note says why."""
    from .command_runner import difference, snapshot
    from .runtime import Refused
    stored = db.execute("SELECT snapshot FROM run_snapshots WHERE task=? AND call=?", (task, call)).fetchone()
    if stored is None:
        return None, ("no pre-run snapshot was stored (the host died before the run started, "
                      "or the call predates snapshot recording)")
    workspace = db.execute("SELECT workspace FROM tasks WHERE id=?", (task,)).fetchone()[0]
    try:
        current = snapshot(workspace)
    except Refused as exc:
        reason = str(exc).removesuffix("; the run was not started")
        if reason.startswith("workspace has more than"):
            return None, f"the {reason}, so a comparison is impossible"
        return None, f"the current workspace cannot be compared: {reason}"
    return difference(json.loads(stored[0]), current), None


def resolution_effects(workspace, changes):
    """The created and changed files of a resolved run's difference, as tainted run effects for
    provenance (conservative: the difference may include changes made by others after the crash).
    Unhashed files keep their identity (size, mtime, inode)."""
    effects = []
    root = Path(workspace).resolve()
    for item in changes:
        if item.get("change") not in WRITTEN:
            continue
        entry = {"path": item["path"], "sha256": item.get("sha256"), "change": item["change"]}
        if not entry["sha256"]:
            try:
                info = os.lstat(root / item["path"])
                entry["identity"] = [info.st_size, info.st_mtime_ns, info.st_ino]
            except OSError:
                pass
        effects.append(entry)
    return effects


def effective_timeout(descriptor_seconds, started, scan_seconds):
    """The run must end, and its receipt be written, within the host request and the episode.
    started is the monotonic time the host received the request; scan_seconds the measured pre-run
    snapshot, counted twice for the post-run scans. runtime.run passes both bounds for tasks with
    commands; without them the descriptor applies."""
    import math
    import os
    import time
    margin = RUN_MARGIN + 2 * math.ceil(scan_seconds)
    bounds = [descriptor_seconds]
    if os.environ.get("PRAXIS_HOST_TIMEOUT"):
        bounds.append(math.floor(int(os.environ["PRAXIS_HOST_TIMEOUT"]) - (time.monotonic() - started)) - margin)
    if os.environ.get("PRAXIS_DEADLINE"):
        bounds.append(math.floor(float(os.environ["PRAXIS_DEADLINE"]) - time.time()) - margin)
    return min(bounds)


def remaining_seconds():
    """Seconds left before the host request bound (PRAXIS_HOST_TIMEOUT from the request's start) or the
    execution deadline (PRAXIS_DEADLINE), whichever comes first; None when neither bound is set. The engine
    group, and with it the host, is killed at the deadline, so an action must reply before then."""
    import os
    import time
    from . import runtime
    bounds = []
    if os.environ.get("PRAXIS_HOST_TIMEOUT"):
        started = runtime.REQUEST_STARTED or time.monotonic()
        bounds.append(int(os.environ["PRAXIS_HOST_TIMEOUT"]) - (time.monotonic() - started))
    if os.environ.get("PRAXIS_DEADLINE"):
        bounds.append(float(os.environ["PRAXIS_DEADLINE"]) - time.time())
    return min(bounds) if bounds else None


def spool_path(db, task, call):
    """<state dir>/spool/<task>/<sha256(call)[:16]>.spool: live output of one run, outside every workspace."""
    directory = state_dir(db)
    if directory is None:
        return None
    return directory / "spool" / task / (hashlib.sha256(call.encode()).hexdigest()[:16] + ".spool")


SPOOL_TOOLS = ("_praxis_run", "_praxis_start")


def spools(db, task):
    """Existing spool files of this task's runs and background processes, in call order."""
    found = []
    for (name, request) in db.execute("SELECT name, request FROM calls WHERE task=? ORDER BY started, rowid", (task,)):
        if json.loads(request)["tool"] not in SPOOL_TOOLS:
            continue
        path = spool_path(db, task, name)
        if path is not None and path.exists():
            found.append(path)
    return found


def live_sources(db, task):
    """(label, spool path) of this task's runs ("run:<call>") and background processes ("process:<id>"), in
    call order, for the Workspace live view. A start appears once its process row is recorded, so its label
    never changes; the paths stay on the host."""
    found = []
    for (name, request) in db.execute("SELECT name, request FROM calls WHERE task=? ORDER BY started, rowid", (task,)):
        tool = json.loads(request)["tool"]
        path = spool_path(db, task, name) if tool in SPOOL_TOOLS else None
        if path is None:
            continue
        if tool == "_praxis_run":
            found.append(("run:" + name, path))
            continue
        try:
            row = db.execute("SELECT id FROM background_processes WHERE task=? AND call=?", (task, name)).fetchone()
        except Exception:
            row = None
        if row is not None:
            found.append(("process:" + row[0], path))
    return found


def spool_names(db, task):
    """Spool path -> command name for this task's runs, process ID for its background processes (for live views)."""
    names = {}
    for (name, request) in db.execute("SELECT name, request FROM calls WHERE task=?", (task,)):
        value = json.loads(request)
        if value["tool"] in SPOOL_TOOLS:
            path = spool_path(db, task, name)
            if path is not None:
                names[path] = str(value["parameters"].get("command"))
                if value["tool"] == "_praxis_start":
                    try:
                        row = db.execute("SELECT id FROM background_processes WHERE task=? AND call=?", (task, name)).fetchone()
                    except Exception:
                        row = None
                    if row is not None:
                        names[path] = row[0]
    return names


def remove_spools(db, task):
    """Remove the task's spool directory once nothing writes to or reads from it any more."""
    import shutil
    directory = state_dir(db)
    if directory is not None:
        shutil.rmtree(directory / "spool" / task, ignore_errors=True)


def network_request(binding, descriptor):
    """(allowed host entries, listen ports, connect ports) of one run: it listens on its own listen_ports and
    may connect only to ports its own descriptor declares (listen_ports or connect_ports). A command without
    network fields reaches no local port, whatever else the task selected."""
    connect = sorted(set(descriptor.get("listen_ports", [])) | set(descriptor.get("connect_ports", [])))
    return descriptor.get("allowed_hosts", []), list(descriptor.get("listen_ports", [])), connect


def network_used(log):
    """True when any connection was admitted. Fails closed: only a refusal does not count; a failed or
    unlogged (log truncated) connection counts as used."""
    return any(entry.get("outcome") != "refused" for entry in log)


def _stop_reader(db, task):
    """(should_stop, close): a separate read-only connection polls the task's stop control, so the run
    loop never holds a write lock. A failed read counts as not stopped for that poll only."""
    import sqlite3
    from .runtime import stopped
    directory = state_dir(db)
    path = next((row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main" and row[2]), None)
    if directory is None or not path:
        return (lambda: False), (lambda: None)
    reader = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1, check_same_thread=False)

    def should_stop():
        try:
            return stopped(reader, task)
        except sqlite3.Error:
            return False
    return should_stop, reader.close


def prelaunch(db, row, config, parameters):
    """The checks every start of a command repeats at effect time (a run or a background process): selection
    and grant, arguments, state database and toolchain outside the workspace, the pre-run snapshot and its
    exposure. Returns (item, argv, before, scan_seconds, tainted, relevant model-authored paths); the caller
    rechecks trust (recheck_trust) right before the start. Trust and provenance were decided natively on the
    plan receipt."""
    import time
    from .command_runner import snapshot
    from .runtime import Refused
    binding = config.get("commands")
    item = (binding or {}).get("commands", {}).get(parameters.get("command"))
    if item is None or "workspace.run" not in config["capability_grants"]:
        raise Refused("command is not selected for this task")
    try:
        argv = expand(item["descriptor"], row["workspace"], parameters.get("arguments"),
                      lock_guard(db, row["workspace"], binding, parameters.get("command")))
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if state_inside(db, row["workspace"]):
        raise Refused("the agent state database lies inside this workspace, so a run could alter the journal; "
                      "start the agent with --db outside the folder. The run was not started")
    reason = toolchain_inside(item["descriptor"], row["workspace"])
    if reason:
        raise Refused(reason)
    from .locks import for_workspace
    lock = for_workspace(db, row["workspace"])
    if lock is not None:
        linked = lock.linked()
        if linked:
            raise Refused(f"{linked[0]} lies under a locked path and has another hard link, through which a run could "
                          "read it; remove the extra hard link first. The run was not started")
    scan_started = time.monotonic()
    before = snapshot(row["workspace"])
    scan_seconds = time.monotonic() - scan_started
    code, relevant, tainted = exposure(item["descriptor"], row["workspace"], db, before)
    from .processes import network_running
    downloading = network_running(row)
    if downloading:
        # Ruling 11: a running network process's downloads count as model-authored files: the run is tainted,
        # and a code run needs trust (recheck_trust refuses it otherwise).
        tainted = True
        if code:
            relevant = list(relevant) + [f"(files of running network process {process})" for process in downloading]
    return item, argv, before, scan_seconds, tainted, relevant


def denials(db, row, binding, parameters):
    """The paths a run or background process of this call denies (run_denials over the workspace locks)."""
    from .locks import recorded
    return run_denials(binding, parameters["command"], parameters.get("arguments"), recorded(db, row["workspace"]))


def recheck_trust(db, workspace, relevant):
    """Trust is re-read at the moment of execution: an untrust after the measurement still stops the run."""
    from .runtime import Refused
    trust_id = trusted(db, workspace) if relevant else None
    if relevant and trust_id is None:
        raise Refused("this workspace is no longer trusted for model-written code; the run was not started")
    return trust_id


def open_io(db, row, call, binding, descriptor):
    """(spool, proxy, token, network) for one start: the call's output spool, a proxy token when the command
    declares allowed_hosts, and the launch network fields (None without network fields). A failure is a
    refusal before anything started."""
    from .runtime import Refused
    from .spool import Spool
    hosts, listen, connect = network_request(binding, descriptor)
    proxy = token = None
    path = spool_path(db, row["id"], call)
    spool = None
    try:
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            spool = Spool(path)
        if hosts:
            from .assistant import host_proxy
            proxy = host_proxy()
            token = proxy.register(hosts)
    except (OSError, ValueError) as exc:
        if spool is not None:
            spool.close()
        raise Refused(f"the run's output spool or egress proxy could not be prepared ({type(exc).__name__}: {exc}); "
                      "the run was not started") from exc
    network = None
    if hosts or listen or connect:
        network = {"proxy_url": proxy.url(token) if token else None, "listen": listen, "connect": connect}
    return spool, proxy, token, network


def record_end(db, row, call, command, argv, before, result, tainted, log, then=None, clear=True, **extra):
    """Journal the end of a run or background process (event command_run, read by model_effects); then(db)
    runs in the same transaction. clear=False never clears an output (no file_id): a background process's
    changed list spans its whole lifetime, so it can include the model's own writes made meanwhile.
    Returns (tainted, network used)."""
    from .command_runner import snapshot
    from .runtime import Refused, event
    used = network_used(log)
    # Files a network run produced count as model-authored (spec section 9), so they are not cleared below.
    tainted = tainted or used
    try:
        files = snapshot(row["workspace"])
        after = snapshot_fingerprint(files)
    except Refused:
        files, after = {}, None
    # Unhashed outputs keep an identity, so a tainted one stays model-authored while unchanged; an
    # untainted run's hashed outputs keep their file identity, which clears them (provenance note).
    changed = []
    for entry in result["changed"]:
        state = files.get(entry["path"], {})
        if entry.get("change") in WRITTEN and not entry.get("sha256") and state:
            entry = dict(entry, identity=[state.get("size"), state.get("mtime_ns"), state.get("ino")])
        elif entry.get("change") in WRITTEN and entry.get("sha256") and not tainted and clear:
            try:
                info = os.lstat(Path(row["workspace"]).resolve() / entry["path"])
                entry = dict(entry, file_id=[info.st_dev, info.st_ino])
            except OSError:
                pass
        changed.append(entry)
    with db:
        event(db, row["id"], "command_run", {"call": call, "command": command, "argv": argv,
                                             "changed": changed, "before": snapshot_fingerprint(before),
                                             "after": after, "tainted": tainted, "network_used": used,
                                             **({"connections": log} if log else {}), **extra})
        if then is not None:
            then(db)
    return tainted, used


def perform(db, row, config, call, parameters):
    """Execute one admitted run: recheck selection and arguments (the runner rechecks the program
    hash), bound the timeout by the host request, record taint and the snapshots, then run.
    Trust and provenance were decided natively on the plan receipt."""
    import os
    import time
    from . import runtime
    from . import command_runner
    from .runtime import Refused
    started = runtime.REQUEST_STARTED or time.monotonic()
    binding = config.get("commands")
    item, argv, before, scan_seconds, tainted, relevant = prelaunch(db, row, config, parameters)
    descriptor = item["descriptor"]
    seconds = effective_timeout(descriptor["timeout_seconds"], started, scan_seconds)
    if seconds < 1:
        raise Refused("not enough time is left in this execution for the run; the run was not started")
    lowered = None
    if seconds < descriptor["timeout_seconds"]:
        descriptor = dict(descriptor, timeout_seconds=seconds)
        lowered = {"descriptor_seconds": item["descriptor"]["timeout_seconds"], "effective_seconds": seconds,
                   "reason": "lowered so the run and its receipt finish within the host request and execution bounds"}
    trust_id = recheck_trust(db, row["workspace"], relevant)
    with db:
        db.execute("INSERT OR REPLACE INTO run_snapshots VALUES(?,?,?,?)", (row["id"], call, encode(before), time.time()))
    lifeline = os.environ.get("PRAXIS_LIFELINE_FD")
    # The stop control is opened first: if it fails, nothing (spool, proxy token) is open yet, and the
    # refusal is a failed receipt, never an uncertain call.
    import sqlite3
    try:
        should_stop, close_reader = _stop_reader(db, row["id"])
    except (sqlite3.Error, OSError) as exc:
        raise Refused(f"the run's stop control could not be opened ({type(exc).__name__}: {exc}); "
                      "the run was not started") from exc
    try:
        spool, proxy, token, network = open_io(db, row, call, binding, descriptor)
    except BaseException:
        close_reader()
        raise
    log = []
    try:
        result, evidence = command_runner.execute_run(
            dict(item, descriptor=descriptor), argv, row["workspace"], before=before,
            protected=[state_dir(db)] if state_dir(db) else [],
            deny_read=denials(db, row, binding, parameters),
            lifeline_fd=int(lifeline) if lifeline is not None else None,
            network=network, spool=spool, should_stop=should_stop)
    finally:
        close_reader()
        if spool is not None:
            spool.close()
        if token is not None:
            log = proxy.release(token)
    # exit_code, timed_out and cancelled let backing decide from the journal alone which runs succeeded
    # (analysis/backing.py); events written before these fields existed never count as successful.
    tainted, used = record_end(db, row, call, parameters["command"], argv, before, result, tainted, log,
                               exit_code=exit_code(result), timed_out=bool(result.get("timed_out")),
                               cancelled=bool(result.get("cancelled")))
    evidence = dict(evidence, command=parameters["command"], descriptor_sha256=item["sha256"], tainted=tainted, trustId=trust_id,
                    cancelled=bool(result.get("cancelled")),
                    network=dict(evidence.get("network", {}), used=used, connections=log[:CONNECTIONS_SHOWN],
                                 connections_total=len(log)))
    if lowered:
        evidence["timeout_lowered"] = lowered
    return shape(result, evidence, descriptor)
