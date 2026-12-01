"""Sandboxed execution of one bound command: refusals before start, bounded run, workspace difference."""
import ctypes
import base64
import hashlib
import os
import select
from pathlib import Path
import resource
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit

from .commands import WRITTEN
from .runtime import Refused

DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
FSIZE_BYTES = 50 * 1024 * 1024
ADDRESS_SPACE_BYTES = 4 * 1024 * 1024 * 1024
NEW_PROCESSES = 256
KILL_GRACE = 2.0
DRAIN_SECONDS = 1.0
SNAPSHOT_LIMIT = 10000
AFTER_FACTOR = 10
HASH_BYTES = 512 * 1024 * 1024
LSOF_SECONDS = 3
STOP_POLL = 0.5
NO_PROXY = "127.0.0.1,localhost"
PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
TOKEN_MARK = b"[proxy token]"
# A held partial token at least this long is masked when its stream ends; shorter ones are too ambiguous.
HELD_MASK = 8
LSOF = "/usr/sbin/lsof"
LISTEN_CHECK = 0.5
LISTEN_EARLY = (2.0, 0.1)  # during the first 2 s of a run the declared ports are checked every 0.1 s
LISTEN_LSOF_SECONDS = 1
LOOPBACK = {"127.0.0.1", "[::1]"}
LISTEN_WINDOW = ("the declared listen ports are checked system-wide with lsof every 0.1 s for the first 2 s, then every "
                 "0.5 s (at most 1 s per check), and once more after the run: a listener on them bound to an address "
                 "other than 127.0.0.1 or ::1 is found within that interval plus the lsof time and stops the run; the "
                 "sandbox lets the run listen only on declared ports, so a process that left the group is found too")
NOT_LOOPBACK = "listener_not_loopback"
CHECK_FAILED = "listener_check_failed"
BWRAP_NETWORK = "network fields are not supported with bwrap in this version"
BWRAP_IPC = ("ipc_sockets is not supported with bwrap in this version (not verified on Linux); the run was not "
             "started")
# sockaddr_un.sun_path holds 104 bytes on macOS (103 characters plus NUL). A notebook kernel binds
# <run temp dir>/k-<port>, so the temp dir must leave room for that suffix.
IPC_PATH_MAX = 103
IPC_SUFFIX = "/k-65535"
IPC_CONTAINMENT = ("ipc_sockets: unix sockets only below the run temp dir (bind and connect); TCP, UDP and every "
                   "other unix socket stay denied")
# Exit code of the trampoline when its go pipe ends without the go byte: the runner died before the
# watchdog was armed, so the command never runs.
GO_EXIT = 121
TRAMPOLINE = ("import os,resource,sys\na=sys.argv[1:];g=int(a.pop(0));i=a.index('--')\n"
              "for k,v in zip(a[:i:2],a[1:i:2]):resource.setrlimit(getattr(resource,k),(int(v),int(v)))\n"
              f"if not os.read(g,1):sys.exit({GO_EXIT})\n"
              "os.close(g)\n"
              "os.execve(a[i+1],a[i+1:],{k:os.environ[k] for k in ('PATH','LANG','HOME','TMPDIR','HTTP_PROXY',"
              "'HTTPS_PROXY','http_proxy','https_proxy','NO_PROXY','no_proxy','HOST',"
              "*os.environ.get('FRAMEX_KEY_NAMES','').split(',')) if k in os.environ})")
SYSTEM_READ = ["/usr", "/bin", "/sbin", "/System", "/Library", "/opt/homebrew", "/private/etc", "/private/var/select"]
DEVICES = ["/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"]
ROOT_LINKS = ["/", "/var", "/etc", "/tmp"]
LINUX_READ = ["/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/etc"]
# Watchdog outside the sandbox, in its own session: it blocks on the runner's pipe and the supervisor
# lifeline. A "d" from the runner means the run ended normally; end of file on either pipe means the
# runner or the supervisor died, and the run's process group is killed, then the provable survivors.
WATCHDOG = ("import os,select,signal,sys\n"
            "pgid,fds=int(sys.argv[1]),[int(f) for f in sys.argv[2].split(',')]\n"
            "while True:\n"
            " ready=select.select(fds,[],[])[0]\n"
            " got=[]\n"
            " for fd in ready:\n"
            "  try:got.append(os.read(fd,1))\n"
            "  except BlockingIOError:pass\n"
            "  except OSError:got.append(b'')\n"
            " if b'd' in got:sys.exit(0)\n"
            " if b'' in got:break\n"
            "try:os.killpg(pgid,signal.SIGKILL)\n"
            "except OSError:pass\n"
            "sys.path[:0]=sys.argv[6:]\n"
            "from framex_agents.command_runner import reap\n"
            "reap(pgid,sys.argv[3],sys.argv[4],float(sys.argv[5]))")


class SupervisorLost(RuntimeError):
    """The supervising agent process died during a run: the run was killed and its call stays uncertain."""


def sandbox_kind():
    if sys.platform == "darwin" and os.path.exists("/usr/bin/sandbox-exec"):
        return "sandbox-exec"
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        return "bwrap"
    return None


def scan(workspace, limit, hash_bytes=None):
    """Regular files below workspace (no symlink following); unreadable entries are recorded, not raised.
    Returns (files, complete, hashed_all): at most limit files; a file that would push the hashed total past
    hash_bytes is skipped (size, mtime and inode only) and hashing continues with later files that fit."""
    root, files, pending, complete = Path(workspace).resolve(), {}, [Path(workspace).resolve()], True
    hashed, hashed_all = 0, True
    while pending and complete:
        directory = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            if directory == root:
                raise
            files[directory.relative_to(root).as_posix() + "/"] = {"size": None, "sha256": None, "error": "unreadable directory"}
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if len(files) >= limit:
                complete = False
                break
            key, size = Path(entry.path).relative_to(root).as_posix(), info.st_size
            meta = {"size": size, "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns, "ino": info.st_ino,
                    "dev": info.st_dev}
            if hash_bytes is not None and hashed + size > hash_bytes:
                files[key], hashed_all = {**meta, "sha256": None, "error": "not hashed (byte ceiling)"}, False
                continue
            hashed += size
            try:
                digest = hashlib.sha256()
                with open(entry.path, "rb") as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b""):
                        digest.update(chunk)
                files[key] = {**meta, "sha256": digest.hexdigest()}
            except FileNotFoundError:
                continue
            except OSError:
                files[key] = {**meta, "sha256": None, "error": "unreadable"}
    return files, complete, hashed_all


def snapshot(workspace, limit=None):
    limit = SNAPSHOT_LIMIT if limit is None else limit
    try:
        files, complete, _ = scan(workspace, limit, HASH_BYTES)
    except OSError as error:
        raise Refused(f"workspace cannot be read ({error.strerror}); the run was not started") from None
    if not complete:
        raise Refused(f"workspace has more than {limit} files; the run was not started")
    return files


def entry(path, state, change, reason=None):
    item = {"path": path, "sha256": state.get("sha256"), "change": change}
    if state.get("error"):
        item.update(size=state.get("size"), error=state["error"])
    if change == "unverified":
        item.update(size=state.get("size"), error=f"content not compared ({reason or 'no hash'})")
    return item


# A file whose content is unchanged but which was replaced (another device or inode) or written again (another
# mtime or ctime) is listed as "rewritten" (commands.WRITTEN), so a run that wrote identical bytes names it.
IDENTITY = ("dev", "ino", "mtime_ns", "ctime_ns")


def rewritten(before, after):
    """True when equal content was replaced or written again: a stat field both snapshots record differs (a
    snapshot stored before a field was recorded compares only the others)."""
    return any(before.get(k) is not None and after.get(k) is not None and before[k] != after[k] for k in IDENTITY)


def difference(before, after, deletions=True):
    changed = []
    for path in sorted(set(before) | set(after)):
        if path not in before:
            changed.append(entry(path, after[path], "created"))
        elif path not in after:
            if not deletions:
                continue
            changed.append(entry(path, before[path], "deleted"))
        elif before[path].get("sha256") is None or after[path].get("sha256") is None:
            same = all(before[path].get(k) == after[path].get(k) for k in ("size", "mtime_ns", "ino"))
            reason = after[path].get("error") or before[path].get("error")
            changed.append(entry(path, after[path], "unverified" if same else "changed", reason))
        elif (before[path]["sha256"], before[path].get("size")) != (after[path]["sha256"], after[path].get("size")):
            changed.append(entry(path, after[path], "changed"))
        elif rewritten(before[path], after[path]):
            changed.append(entry(path, after[path], "rewritten"))
    return changed


def quoted(path):
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def ancestors(paths):
    found = set()
    for path in paths:
        found.update(str(p) for p in Path(path).parents if str(p) != "/")
    return sorted(found)


def contains(workspace, path):
    """True when path is the workspace or lies below it, compared by file identity (device, inode),
    so a case-variant or aliased spelling on a case-insensitive file system still matches."""
    try:
        target = os.stat(workspace)
        current = Path(path).resolve()
        while True:
            state = os.stat(current)
            if (state.st_dev, state.st_ino) == (target.st_dev, target.st_ino):
                return True
            if current.parent == current:
                return False
            current = current.parent
    except OSError:
        return False


def spellings(path):
    """The given path and the spelling the file system reports for it (F_GETPATH on macOS)."""
    found = [str(path)]
    try:
        import fcntl
        fd = os.open(path, os.O_RDONLY)
        try:
            real = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024).split(b"\0", 1)[0].decode()
        finally:
            os.close(fd)
        if real and real not in found:
            found.append(real)
    except (OSError, ValueError, UnicodeDecodeError, AttributeError):
        pass
    real = os.path.realpath(path)
    if real not in found:
        found.append(real)
    return found


def deny_targets(workspace, deny_read):
    """Validated read denials for one run: (relative names, spellings to deny, ancestors to keep in place, bwrap
    masks as (path, is_dir) for existing paths, relative names that do not exist yet). Each item is relative to the
    resolved workspace (or absolute inside it); a path may not exist yet. A path whose resolution leaves the
    workspace or is the workspace itself is refused, because denying it would deny the workspace or an outside
    location instead of the named one."""
    names, denied, kept, masks, missing = [], [], [], [], []
    for item in deny_read:
        relative = Path(item)
        if relative.is_absolute():
            try:
                relative = relative.relative_to(workspace)
            except ValueError:
                raise Refused(f"deny_read path {item} is not inside the workspace; the run was not started") from None
        if not relative.parts or any(part in (".", "..") for part in relative.parts):
            raise Refused(f"deny_read path {item!r} must name a path below the workspace; the run was not started")
        literal = workspace / relative
        resolved = literal.resolve()
        existing = resolved
        while not os.path.lexists(existing):
            existing = existing.parent
        same = os.path.exists(resolved) and os.path.samefile(resolved, workspace)
        if same or not contains(workspace, existing):
            raise Refused(f"deny_read path {relative.as_posix()} resolves to the workspace itself or outside it; "
                          "the run was not started")
        names.append(relative.as_posix())
        for path in (literal, resolved):
            denied += [name for name in spellings(path) if name not in denied]
            # Renaming an ancestor would move the denied path to a name the profile does not deny.
            parent = path.parent
            while parent != workspace and parent != parent.parent and str(parent).startswith(str(workspace) + "/"):
                kept += [name for name in spellings(parent) if name not in kept]
                parent = parent.parent
        if os.path.exists(resolved):
            masks.append((str(resolved), os.path.isdir(resolved)))
        else:
            missing.append(relative.as_posix())
    return sorted(set(names)), denied, kept, masks, sorted(set(missing))


def profile(readable, writable, protected=(), outbound=(), listen=(), denied=(), kept=(), ipc=None):
    """SBPL: deny by default; reads of system locations, writes only below workspace and run temp dir.
    Network stays denied except declared TCP ports on this machine, allowed after the general deny (the last
    matching rule wins): outbound connects to the outbound ports (the proxy port, connect ports), bind and
    inbound on the listen ports. SBPL accepts only "localhost" or "*" as host and its "localhost" means any
    address of this machine, and network-inbound is checked only at listen(), never per accepted connection, so
    the profile cannot confine a listener to loopback. The runner does that instead (exposed_listeners every
    LISTEN_CHECK seconds while the run lives): a listener on any other address stops the run. tcp (not ip)
    keeps UDP denied, so no DNS query leaves
    the sandbox; the system resolver's socket stays denied too, so only the proxy resolves names. ipc (the run
    temp dir, resolved) allows unix-domain sockets below that folder only: bind there and connect there, for a
    notebook kernel's IPC transport; no other unix socket and no TCP port follows from it."""
    read = [f"(literal {quoted(p)})" for p in ROOT_LINKS + DEVICES] + [f"(subpath {quoted(p)})" for p in readable]
    return "\n".join([
        "(version 1)", "(deny default)",
        "(allow process-exec process-fork sysctl-read)", "(allow signal (target same-sandbox))",
        "(allow file-read* " + " ".join(read) + ")",
        "(allow file-read-metadata " + " ".join(f"(literal {quoted(p)})" for p in ancestors(readable)) + ")",
        "(allow file-write* (literal \"/dev/null\") " + " ".join(f"(subpath {quoted(p)})" for p in writable) + ")",
        *[f"(deny file-write* (subpath {quoted(p)}))" for p in protected],
        *[f"(deny file-read* file-write* (subpath {quoted(p)}))" for p in denied],
        *[f"(deny file-write-unlink (literal {quoted(p)}))" for p in kept],
        # A symlink created at a (still missing) ancestor would send the denied path elsewhere.
        *[f"(deny file-write-create (require-all (literal {quoted(p)}) (vnode-type SYMLINK)))" for p in kept],
        "(deny network*)",
        *[f"(allow network-outbound (remote tcp \"localhost:{int(p)}\"))" for p in sorted(set(outbound))],
        *[f"(allow network-bind network-inbound (local tcp \"localhost:{int(p)}\"))" for p in sorted(set(listen))],
        *([f"(allow network-bind (local unix-socket (subpath {quoted(ipc)})))",
           f"(allow network-outbound (remote unix-socket (subpath {quoted(ipc)})))"] if ipc else [])])


def ports(value, name):
    if not isinstance(value, (list, tuple)) or len(value) > 64:
        raise Refused(f"network {name} must be a list of at most 64 ports")
    for port in value:
        if type(port) is not int or not 1 <= port <= 65535:
            raise Refused(f"network {name} holds an invalid port {port!r}")
    return sorted(set(value))


def network_fields(network):
    """Validated network request: (proxy_url or None, proxy port or None, token or None, listen, connect)."""
    if network is None:
        return None, None, None, [], []
    if not isinstance(network, dict) or set(network) - {"proxy_url", "listen", "connect"}:
        raise Refused("network takes only proxy_url, listen and connect")
    url = network.get("proxy_url")
    port = token = None
    if url is not None:
        try:
            parts = urlsplit(url) if isinstance(url, str) else None
            port = parts.port if parts else None
        except ValueError:
            parts = None
        if not parts or parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost") or not port \
                or not parts.username or parts.path not in ("", "/") or parts.query or parts.fragment:
            raise Refused("network proxy_url must be http://<token>:x@127.0.0.1:<port>")
        token = parts.username
    return url, port, token, ports(network.get("listen", []), "listen"), ports(network.get("connect", []), "connect")


def bwrap(readable, workspace, temp, argv, protected=(), masks=()):
    """masks: (path, is_dir) of existing denied paths, hidden behind a read-only empty tmpfs or /dev/null. A
    denied path that does not exist yet is not masked: bwrap would create its mount point in the workspace."""
    command = [shutil.which("bwrap"), "--tmpfs", "/tmp"]
    for path in readable:
        if os.path.exists(path):
            command += ["--ro-bind", path, path]
    command += ["--dev", "/dev", "--proc", "/proc", "--bind", str(workspace), str(workspace),
                "--bind", str(temp), str(temp),
                *[a for p in protected if os.path.exists(p) for a in ("--ro-bind", str(p), str(p))],
                *[a for p, is_dir in masks for a in (("--tmpfs", p, "--remount-ro", p) if is_dir else ("--ro-bind", "/dev/null", p))],
                "--chdir", str(workspace),
                "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session", "--"]
    return command + argv


def capped(kind, value):
    hard = resource.getrlimit(kind)[1]
    return value if hard == resource.RLIM_INFINITY else min(value, hard)


def process_bound():
    """RLIMIT_NPROC counts all processes of the user, so the bound is the current count plus NEW_PROCESSES."""
    try:
        listed = subprocess.run(["/bin/ps", "-U", str(os.getuid()), "-o", "pid="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise Refused(f"cannot count processes to bound the run ({error}); the run was not started") from None
    return capped(resource.RLIMIT_NPROC, len(listed.stdout.split()) + NEW_PROCESSES)


def trampoline(limits, command, go):
    """Apply rlimits in a fresh interpreter, wait for the go byte on descriptor go, then exec: no Python code
    runs between fork and exec in the host. End of file on go (the runner died before arming its watchdog)
    exits with GO_EXIT before the command starts."""
    pairs = [str(item) for name, value in limits.items() for item in (name, value)]
    return [sys.executable, "-I", "-S", "-c", TRAMPOLINE, str(go), *pairs, "--", *command]


def run_quietly(command):
    return subprocess.run(command, capture_output=True, text=True, timeout=LSOF_SECONDS).stdout


def started_at(pid):
    """Process start time (wall clock, microseconds) from sysctl KERN_PROC_PID; None when unknown (macOS only)."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        mib, buf, size = (ctypes.c_int * 4)(1, 14, 1, pid), ctypes.create_string_buffer(1024), ctypes.c_size_t(1024)
        if libc.sysctl(mib, 4, buf, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0 or size.value < 16:
            return None
    except (OSError, AttributeError):
        return None
    seconds, micros = struct.unpack_from("qi", buf, 0)
    return seconds + micros / 1e6


def search(command):
    """One bounded lsof call: (pids, problem) with problem None, "timed out" or "failed"."""
    try:
        found = run_quietly(command)
    except subprocess.TimeoutExpired:
        return [], "timed out"
    except (OSError, subprocess.SubprocessError):
        return [], "failed"
    return [int(p) for p in found.split() if p.isdigit()], None


def survivors(workspace, temp, since):
    """macOS only: processes provably of this run that left its process group. Candidates come from two
    separate bounded searches: open files or cwd below the run temp dir (where the inherited marker descriptor
    lies), and cwd below the workspace (open workspace files alone are not used: indexers and editors hold
    them). A candidate counts only if it started after the run began and its parent chain reaches launchd
    (pid 1) through processes that also started after the run began; the host, its descendants and anything
    missing from the process table are never ours and are never killed. A detached child with its cwd
    elsewhere and no file open below the run temp dir remains undetectable on macOS, so a negative result
    never proves containment. A PID can exit and be reused between this search and the kill. On Linux the
    search is not used (lsof may live in /usr/bin there): bwrap's pid namespace with --die-with-parent ends
    every process of the run. Returns (pids, problems)."""
    marked, marked_problem = search(["/usr/sbin/lsof", "-t", "+D", str(temp)])
    housed, housed_problem = search(["/usr/sbin/lsof", "-t", "-a", "-d", "cwd", "+D", str(workspace)])
    problems = [f"the run temp dir search {marked_problem}"] * bool(marked_problem)
    problems += [f"the workspace search {housed_problem}"] * bool(housed_problem)
    parents, problem = process_table()
    if parents is None:
        return [], problems + [f"the process table read {problem}"]
    return sorted({pid for pid in marked + housed if ours(pid, parents, since)}), problems


def process_table():
    """({pid: ppid} of this user's processes, None) or (None, "timed out" / "failed")."""
    try:
        table = run_quietly(["/bin/ps", "-U", str(os.getuid()), "-o", "pid=,ppid="])
    except subprocess.TimeoutExpired:
        return None, "timed out"
    except (OSError, subprocess.SubprocessError):
        return None, "failed"
    return dict(tuple(map(int, line.split())) for line in table.splitlines() if len(line.split()) == 2), None


def ours(pid, parents, since, leader=None):
    """True when pid provably belongs to the run: it and every process up its parent chain started after the
    run began, and the chain reaches launchd (pid 1) or the run's leader. The host, its descendants other
    than the run, and anything missing from the process table are never ours."""
    for _ in range(64):
        if pid == os.getpid() or pid not in parents:
            return False
        begun = started_at(pid)
        if begun is None or begun < since:
            return False
        if pid == leader or parents[pid] == 1:
            return True
        pid = parents[pid]
    return False


def text(raw, bound):
    value = raw.decode(errors="replace")
    encoded = value.encode()
    return value if len(encoded) <= bound else encoded[-bound:].decode(errors="ignore")


def kill_pid(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def lifeline_open(fd):
    """False once the supervisor's write end is closed (end of file on the non-blocking read end)."""
    try:
        return bool(os.read(fd, 1))
    except BlockingIOError:
        return True
    except OSError:
        return False


def reap(pgid, workspace, temp, since):
    """Watchdog cleanup after the runner or supervisor died: kill the group again, then the provable
    survivors (macOS search, see survivors), then remove the run temp dir."""
    settle = time.monotonic() + DRAIN_SECONDS
    while group_alive(pgid) and time.monotonic() < settle:
        kill_group(pgid, signal.SIGKILL)
        time.sleep(0.02)
    if sys.platform == "darwin":
        for _ in range(2):
            found, _ = survivors(workspace, temp, since)
            for pid in found:
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            if not found:
                break
    shutil.rmtree(temp, ignore_errors=True)


def watchdog(pgid, workspace, temp, since, lifeline_fd):
    """Start the watchdog for one run; returns (process, write end). The write end is held only by the runner
    (os.pipe descriptors are not inherited), so end of file means the runner died."""
    read_end, write_end = os.pipe()
    fds = [read_end] + ([lifeline_fd] if lifeline_fd is not None else [])
    paths = sorted({str(Path(__file__).resolve().parents[1]), str(Path(sys.modules["framex"].__file__).resolve().parents[1])})
    try:
        process = subprocess.Popen([sys.executable, "-I", "-S", "-c", WATCHDOG, str(pgid), ",".join(map(str, fds)),
                                    str(workspace), str(temp), repr(since), *paths],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   cwd="/", env={"PATH": DEFAULT_PATH}, start_new_session=True, close_fds=True,
                                   pass_fds=fds)
    except BaseException:
        os.close(write_end)
        raise
    finally:
        os.close(read_end)
    return process, write_end


def disarm(guard):
    """Normal end of the runner: the watchdog must never fire on a process group id that may be reused."""
    process, write_end = guard
    try:
        os.write(write_end, b"d")
    except OSError:
        pass
    process.kill()
    process.wait()
    os.close(write_end)


def token_forms(token):
    """Byte forms of a proxy token that are redacted: the token, the Basic credential of token:x, the
    percent-encoded token (lower- and upper-case hex) and URL-quoted token:x."""
    raw = token.encode()
    forms = {raw, base64.b64encode(raw + b":x"), quote(token, safe="").encode(), quote(token + ":x", safe="").encode(),
             "".join(f"%{b:02x}" for b in raw).encode(), "".join(f"%{b:02X}" for b in raw).encode()}
    return sorted(forms, key=len, reverse=True)


class Redactor:
    """Streaming redaction of fixed byte forms. feed() returns what can be shown now: every complete form is
    replaced by mark, and only the longest suffix that could still grow into a form is held back, so ordinary
    output passes at once. end() flushes the held bytes, masking them when they are long enough to be a
    token fragment."""

    def __init__(self, forms, mark=TOKEN_MARK):
        self.forms, self.mark, self.carry = list(forms), mark, b""

    def feed(self, chunk):
        if not self.forms:
            return bytes(chunk)
        buf, out, at = self.carry + bytes(chunk), [], 0
        while True:
            hits = [(buf.find(form, at), -len(form), form) for form in self.forms]
            hits = [hit for hit in hits if hit[0] >= 0]
            if not hits:
                break
            pos, _, form = min(hits)
            out += [buf[at:pos], self.mark]
            at = pos + len(form)
        rest, held = buf[at:], 0
        for size in range(min(len(rest), max(map(len, self.forms)) - 1), 0, -1):
            if any(form.startswith(rest[-size:]) for form in self.forms):
                held = size
                break
        out.append(rest[:len(rest) - held])
        self.carry = rest[len(rest) - held:]
        return b"".join(out)

    def end(self):
        held, self.carry = self.carry, b""
        return self.mark if len(held) >= HELD_MASK else held


def listeners(ports):
    """Listening TCP sockets on the given ports, system-wide (this user's processes): ([(pid, address, port)],
    status) with status "ok", "timeout" or "error". lsof exits 1 with nothing on stderr when nothing listens."""
    try:
        done = subprocess.run([LSOF, "-nP", "-iTCP:" + ",".join(map(str, ports)), "-sTCP:LISTEN", "-Fpn"],
                              capture_output=True, text=True, timeout=LISTEN_LSOF_SECONDS)
    except subprocess.TimeoutExpired:
        return [], "timeout"
    except (OSError, subprocess.SubprocessError):
        return [], "error"
    noise = [line for line in done.stderr.splitlines() if line.strip() and not line.startswith("lsof: WARNING")]
    if done.returncode not in (0, 1) or noise or (done.returncode == 1 and done.stdout.strip()):
        return [], "error"
    found, pid = [], None
    for line in done.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and ":" in line and pid is not None:
            address, _, port = line[1:].rpartition(":")
            if port.isdigit() and (pid, address, int(port)) not in found:
                found.append((pid, address, int(port)))
    return found, "ok"


def attribute(found, since, leader):
    """[{address, port, pid, attributed}] for listeners; attributed only when the pid is provably the run's."""
    parents, _ = process_table()
    return [{"address": address, "port": port, "pid": pid,
             "attributed": parents is not None and ours(pid, parents, since, leader)} for pid, address, port in found]


class ListenerWatch:
    """Checks the declared listen ports on its own thread from the start of the run, whether or not anyone is
    waiting yet, so the collector keeps draining output. It ends with a verdict ({reason, exposed}) on the
    first listener off loopback, on an lsof error, or on a second consecutive lsof timeout (fail closed), and
    then kills the run's group and every listener that is provably the run's at once; halt() ends it
    without one."""

    def __init__(self, ports, since, leader):
        self.ports, self.since, self.leader = ports, since, leader
        self.verdict = None
        self._halt = threading.Event()
        self._thread = threading.Thread(target=self._run, name="framex-listener-watch", daemon=True)
        self._thread.start()

    def _run(self):
        begin, timeouts = time.monotonic(), 0
        while not self._halt.is_set():
            found, status = listeners(self.ports)
            timeouts = timeouts + 1 if status == "timeout" else 0
            verdict = None
            if status == "error" or timeouts >= 2:
                verdict = {"reason": CHECK_FAILED, "exposed": []}
            elif any(item[1] not in LOOPBACK for item in found):
                exposed = [item for item in found if item[1] not in LOOPBACK]
                verdict = {"reason": NOT_LOOPBACK, "exposed": attribute(exposed, self.since, self.leader)}
            if verdict is not None:
                if not self._halt.is_set():  # once halted, the collector has reaped the leader: no group kill
                    kill_group(self.leader, signal.SIGKILL)
                    for item in verdict["exposed"]:
                        if item["attributed"]:
                            kill_pid(item["pid"])
                    self.verdict = verdict
                return
            early = time.monotonic() - begin < LISTEN_EARLY[0]
            self._halt.wait(LISTEN_EARLY[1] if early else LISTEN_CHECK)

    def halt(self):
        self._halt.set()

    def join(self):
        self._halt.set()
        self._thread.join(LISTEN_LSOF_SECONDS * 2 + 1)


def launch(spec, argv, workspace, *, before=None, protected=(), lifeline_fd=None, network=None, spool=None,
           deadline_seconds=None, deny_read=()):
    """Start one bound command in the sandbox and return its Handle once the watchdog is armed and the go
    byte is sent. Refusals happen here, before anything starts. network = {"proxy_url", "listen", "connect"}
    opens only the declared local TCP ports (macOS; refused with bwrap); spool receives every output chunk
    (tags "out"/"err") while the command runs, redacted like the receipt tails; deadline_seconds replaces the
    descriptor's timeout. deny_read lists workspace-relative paths (files or folders, existing or not) the run
    can neither read nor write (macOS: every spelling, and their ancestors cannot be renamed away; bwrap: existing
    paths only, see bwrap). Side effect on macOS: while a path is denied, the run can neither rename nor delete
    any folder between the workspace and that path (for data/holdout: data), and cannot create a symlink there."""
    descriptor, kind = spec["descriptor"], sandbox_kind()
    if kind is None:
        raise Refused("no sandbox tool (sandbox-exec or bwrap) is available; the run was not started")
    if not argv or argv[0] != descriptor["program"]:
        raise Refused("argv does not start with the registered program")
    proxy_url, proxy_port, token, listen, connect = network_fields(network)
    if kind == "bwrap" and (proxy_url or listen or connect):
        raise Refused(BWRAP_NETWORK)
    ipc = descriptor.get("ipc_sockets") is True
    if kind == "bwrap" and ipc:
        raise Refused(BWRAP_IPC)
    if listen and kind == "sandbox-exec":
        if not os.access(LSOF, os.X_OK):
            raise Refused(f"listen ports need {LSOF} to check their listeners; the run was not started")
        found, status = listeners(listen)
        if status != "ok":
            raise Refused("the listeners on the declared listen ports could not be checked; the run was not started")
        for port in sorted({port for _, _, port in found}):
            raise Refused(f"listen port {port} already has a listener; the run was not started")
    if deadline_seconds is not None and (type(deadline_seconds) not in (int, float) or not deadline_seconds > 0):
        raise Refused("deadline_seconds must be a positive number")
    workspace = Path(workspace).resolve()
    # Only a protected directory that lies under the writable workspace needs the extra denial; an
    # ancestor of the workspace is already unwritable and denying it would deny the workspace too.
    protected = [name for p in protected if contains(workspace, p) for name in spellings(Path(p).resolve())]
    denied_names, denied, kept, masks, missing = deny_targets(workspace, deny_read)
    before = snapshot(workspace) if before is None else before
    timeout = descriptor["timeout_seconds"] if deadline_seconds is None else deadline_seconds
    bound = descriptor["output_bytes"]
    program = Path(descriptor["program"])
    temp = Path(tempfile.mkdtemp(prefix="framex-run-")).resolve()
    try:
        if ipc and len(str(temp) + IPC_SUFFIX) > IPC_PATH_MAX:
            raise Refused(f"ipc_sockets needs a run temp dir short enough for unix socket paths ({len(str(temp))} "
                          f"characters; at most {IPC_PATH_MAX - len(IPC_SUFFIX)}); set a shorter TMPDIR for the agent. "
                          "The run was not started")
        extra = [str(Path(p).resolve()) for p in descriptor.get("extra_read", [])]
        program_dirs = sorted({str(program.parent), str(program.resolve().parent)})
        nproc = process_bound()
        rlimits = {"RLIMIT_FSIZE": capped(resource.RLIMIT_FSIZE, FSIZE_BYTES),
                   "RLIMIT_CPU": capped(resource.RLIMIT_CPU, int(-(-timeout // 1))), "RLIMIT_CORE": 0,
                   "RLIMIT_NPROC": nproc}
        limits = {"timeout_seconds": timeout, "output_bytes": bound, "fsize_bytes": rlimits["RLIMIT_FSIZE"],
                  "cpu_seconds": rlimits["RLIMIT_CPU"], "new_processes": NEW_PROCESSES, "nproc": nproc}
        if kind == "sandbox-exec":
            readable = SYSTEM_READ + program_dirs + extra + [str(workspace), str(temp)]
            outbound = connect + ([proxy_port] if proxy_url else [])
            rules = profile(readable, [workspace, temp], protected, outbound, listen, denied, kept, str(temp) if ipc else None)
            command = ["/usr/bin/sandbox-exec", "-p", rules, *argv]
        else:
            rlimits["RLIMIT_AS"] = limits["address_space_bytes"] = capped(resource.RLIMIT_AS, ADDRESS_SPACE_BYTES)
            command = bwrap(LINUX_READ + program_dirs + extra, workspace, temp, argv, protected, masks)
        env = {"PATH": descriptor.get("path", DEFAULT_PATH), "LANG": "C.UTF-8", "HOME": str(temp), "TMPDIR": str(temp)}
        if proxy_url:
            env.update({name: proxy_url for name in PROXY_NAMES}, NO_PROXY=NO_PROXY, no_proxy=NO_PROXY)
        if listen:
            env["HOST"] = "127.0.0.1"  # a hint only; the listener check below enforces loopback
        secrets = []
        for name in descriptor.get("key_env", []):  # operator-named credentials; never stored or shown
            value = os.environ.get(name)
            if not value:
                raise Refused(f"this command needs {name} in the agent's environment; it is not set. The run was not started")
            env[name] = value
            secrets.append(value)
        if secrets:
            env["FRAMEX_KEY_NAMES"] = ",".join(descriptor["key_env"])
        marker_path = temp / ".framex-run"
        marker = os.open(marker_path, os.O_RDONLY | os.O_CREAT, 0o400)
        try:
            try:
                current = hashlib.sha256(program.read_bytes()).hexdigest()
            except OSError:
                current = None
            if current != spec["program_sha256"]:
                raise Refused(f"{program} changed since it was registered; re-register the command")
            start, since = time.monotonic(), time.time()
            # The go pipe holds the command until the watchdog is armed; only this runner holds its write end.
            go_read, go_write = os.pipe()
            try:
                process = subprocess.Popen(trampoline(rlimits, command, go_read), cwd=workspace, env=env,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           start_new_session=True, close_fds=True, pass_fds=(marker, go_read))
            except BaseException:
                os.close(go_write)
                raise
            finally:
                os.close(go_read)
        finally:
            os.close(marker)
        guard = None
        try:
            guard = watchdog(process.pid, workspace, temp, since, lifeline_fd)
            try:
                os.write(go_write, b"g")
            except OSError:
                pass  # the trampoline already ended; the run is observed like any other ended run
            os.close(go_write)
            go_write = None
            for stream in (process.stdout, process.stderr):
                os.set_blocking(stream.fileno(), False)
        except BaseException:
            # A failure after the start ends the run here, before the watchdog is disarmed, so no armed
            # watchdog outlives this call and later kills a group id that may belong to someone else.
            kill_group(process.pid, signal.SIGKILL)
            process.stdout.close()
            process.stderr.close()
            if go_write is not None:
                os.close(go_write)
            if guard is not None:
                disarm(guard)
            raise
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    return Handle(kind=kind, process=process, guard=guard, workspace=workspace, temp=temp, before=before,
                  since=since, start=start, timeout=timeout, bound=bound, lifeline_fd=lifeline_fd, spool=spool,
                  token=token, secrets=secrets, argv=list(argv), limits=limits,
                  network={"proxy": bool(proxy_url), "listen": listen, "connect": connect},
                  denied_paths=denied_names, denied_unmasked=missing if kind == "bwrap" else [], ipc_sockets=ipc)


class Handle:
    """One started run. wait() or stop() is mandatory: until one of them collects the run, its watchdog stays
    armed and its temp dir stays; `with launch(...) as handle:` stops a still running handle on exit.
    wait() collects the run (once); stop() cancels it from any thread and returns the same receipt; alive()
    never blocks. One thread collects; the others wait for its receipt or its exception. stop() called on the
    collecting thread (from should_stop) only requests the stop and returns None; that wait() returns it."""

    def __init__(self, **state):
        self.__dict__.update(state)
        self.pid = self.process.pid
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._done = threading.Event()
        self._collecting = False
        self._collector = None
        self.exposed, self.listen_reason, self.outlived = [], None, False
        self.watch = ListenerWatch(self.network["listen"], self.since, self.pid) if self.network["listen"] else None
        self._receipt = self._error = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if not self._done.is_set():
            self.stop()
        return False

    def alive(self):
        return self.process.poll() is None

    def stop(self):
        self._stop.set()
        if self._collector == threading.get_ident():
            return None
        return self.wait()

    def wait(self, should_stop=lambda: False):
        with self._lock:
            first, self._collecting = not self._collecting, True
            if first:
                self._collector = threading.get_ident()
        if not first:
            self._done.wait()
            if self._error is not None:
                raise self._error
            return self._receipt
        try:
            self._receipt = self._collect(should_stop)
            return self._receipt
        except BaseException as error:
            self._error = error
            raise
        finally:
            self._collector = None
            self._done.set()

    def take_verdict(self):
        """Adopt the listener watch's verdict once. Exposure or a failed check is not waited out: the group is
        killed at once, without the SIGTERM grace, and so is each listener that is provably the run's."""
        verdict = self.watch.verdict if self.watch is not None else None
        if verdict is None or self.listen_reason is not None:
            return False
        self.listen_reason = verdict["reason"]
        self.exposed += verdict["exposed"]
        kill_group(self.pid, signal.SIGKILL)
        for item in verdict["exposed"]:
            if item["attributed"]:
                kill_pid(item["pid"])
        return True

    def after_run_listeners(self, since, leader):
        """One port check after the run: a listener that outlived it (a daemon that left the group and the
        survivor search) is killed when it is provably the run's; one off loopback is reported either way.
        Returns containment problems."""
        found, status = listeners(self.network["listen"])
        if status == "timeout":  # one timeout is tolerated, as during the run
            found, status = listeners(self.network["listen"])
        if status != "ok":
            self.listen_reason = self.listen_reason or CHECK_FAILED
            return [f"the listener check after the run could not run ({status})"]
        for item in attribute(found, since, leader):
            if item["attributed"]:
                kill_pid(item["pid"])
                self.outlived = True
            if item["address"] not in LOOPBACK and item not in self.exposed:
                self.exposed.append(item)
                self.listen_reason = self.listen_reason or NOT_LOOPBACK
        return []

    def _collect(self, should_stop):
        kind, process, workspace, temp, since, bound = self.kind, self.process, self.workspace, self.temp, self.since, self.bound
        lifeline_fd, spool, before = self.lifeline_fd, self.spool, self.before
        # Redaction runs on the stream before the tail is cut and before the spool sees it, so neither ever
        # holds a complete token form, and a cut tail cannot start with a fragment of one.
        forms = sorted(set((token_forms(self.token) if self.token else [])
                           + [f for secret in getattr(self, "secrets", []) for f in token_forms(secret)]), key=len, reverse=True)
        failed, watch = True, self.watch
        try:
            streams = {process.stdout.fileno(): {"bytes": 0, "tail": bytearray(), "tag": "out", "redact": Redactor(forms)},
                       process.stderr.fileno(): {"bytes": 0, "tail": bytearray(), "tag": "err", "redact": Redactor(forms)}}
            stdout_fd, stderr_fd = process.stdout.fileno(), process.stderr.fileno()
            open_fds = set(streams)

            def emit(state, shown):
                if not shown:
                    return
                state["tail"] += shown
                del state["tail"][:-bound]
                if spool is not None:
                    spool.write(state["tag"], shown)

            def flush():
                for state in streams.values():
                    emit(state, state["redact"].end())

            def pump(until):
                while open_fds and time.monotonic() < until:
                    ready, _, _ = select.select(list(open_fds), [], [], max(0.0, min(0.05, until - time.monotonic())))
                    for fd in ready:
                        try:
                            chunk = os.read(fd, 65536)
                        except BlockingIOError:
                            continue
                        state = streams[fd]
                        if not chunk:
                            open_fds.discard(fd)
                            emit(state, state["redact"].end())
                            continue
                        state["bytes"] += len(chunk)
                        emit(state, state["redact"].feed(chunk))

            sent, deadline, lost, cancelled, kill_at = None, self.start + self.timeout, False, False, None
            next_check = time.monotonic()
            watch = self.watch
            while process.poll() is None:
                now = time.monotonic()
                if lifeline_fd is not None and not lifeline_open(lifeline_fd):
                    lost = True
                    kill_group(process.pid, signal.SIGKILL)
                    break
                if self.take_verdict():
                    cancelled, sent = True, "SIGKILL"
                if sent is None and not cancelled and (self._stop.is_set() or now >= next_check and should_stop()):
                    cancelled = True
                if sent is None and (cancelled or now >= deadline):
                    sent, kill_at = "SIGTERM", now + getattr(self, "kill_grace", KILL_GRACE)
                    kill_group(process.pid, signal.SIGTERM)
                elif sent == "SIGTERM" and now >= kill_at:
                    sent = "SIGKILL"
                    kill_group(process.pid, signal.SIGKILL)
                if watch is not None and sent is not None:
                    watch.halt()  # after a kill the check after the run takes over
                if now >= next_check:
                    next_check = now + STOP_POLL
                if open_fds:
                    pump(now + 0.05)
                else:
                    try:
                        process.wait(timeout=0.05)
                    except subprocess.TimeoutExpired:
                        pass
            seconds = time.monotonic() - self.start
            if watch is not None:
                watch.join()
                if self.take_verdict():  # the watch killed the run before the loop above saw its verdict
                    cancelled, sent = True, "SIGKILL"
            # These kills by group id run after the leader may have ended: the group id stays reserved while
            # any member lives, but once all are gone it can be reused by an unrelated new group in the short
            # window until the settle loop below ends. The same holds for the watchdog until disarm().
            kill_group(process.pid, signal.SIGKILL)
            pump(time.monotonic() + DRAIN_SECONDS)
            found, problems = survivors(workspace, temp, since) if kind == "sandbox-exec" else ([], [])
            for pid in found:
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            settle = time.monotonic() + DRAIN_SECONDS
            while group_alive(process.pid) and time.monotonic() < settle:
                kill_group(process.pid, signal.SIGKILL)
                time.sleep(0.02)
            pump(settle)
            remaining, recheck = survivors(workspace, temp, since) if found else ([], [])
            problems += [f"re-check: {problem}" for problem in recheck]
            if self.network["listen"]:
                problems += self.after_run_listeners(since, process.pid)
            flush()
            # End of file on the lifeline is permanent: a watchdog that killed the run first still counts as lost.
            lost = lost or (lifeline_fd is not None and not lifeline_open(lifeline_fd))
            failed = False
        except BaseException:
            # Any failure after the start ends the run here, before the watchdog is disarmed, so no armed
            # watchdog outlives this call and later kills a group id that may belong to someone else.
            kill_group(process.pid, signal.SIGKILL)
            if watch is not None:
                watch.join()
            process.stdout.close()
            process.stderr.close()
            raise
        finally:
            disarm(self.guard)
            if failed:
                shutil.rmtree(temp, ignore_errors=True)
        try:
            if lost:
                process.stdout.close()
                process.stderr.close()
                raise SupervisorLost("the supervising agent process died during the run; the run was killed and its "
                                     "call stays uncertain")
            if bool(open_fds) or group_alive(process.pid) or bool(found) or bool(remaining) or self.outlived:
                escaped = True
            else:
                escaped = False if kind == "bwrap" else None
            process.stdout.close()
            process.stderr.close()
            code = process.returncode
            timed_out = sent is not None and not cancelled  # only the deadline or a stop sends a signal before this
            if sent is None and code < 0:
                sent = signal.Signals(-code).name
            note = None
            try:
                after, complete, hashed_all = scan(workspace, SNAPSHOT_LIMIT * AFTER_FACTOR, HASH_BYTES)
            except OSError as error:
                after, complete, hashed_all = {}, False, True
                note = f"the workspace could not be read after the run ({error.strerror})"
            notes = [note] if note else []
            if not complete and note is None:
                notes.append(f"the run left more than {SNAPSHOT_LIMIT * AFTER_FACTOR} files; only that many were "
                             "hashed and deletions are not reported")
            if not hashed_all or any(v.get("error") == "not hashed (byte ceiling)" for v in before.values()):
                notes.append(f"files that would exceed the hashing budget of {HASH_BYTES} bytes were not hashed "
                             "(hashing continued with later files that fit); such files are compared by size, mtime "
                             "and inode only, and are listed as unverified when those are unchanged")
            note = "; ".join(notes) or None
            changed = difference(before, after, deletions=complete)
        finally:
            shutil.rmtree(temp, ignore_errors=True)

        def tail(fd):
            return text(bytes(streams[fd]["tail"]), bound)
        output = {"exit_code": None if sent else code, "signal": sent, "timed_out": timed_out, "cancelled": cancelled,
                  "stdout": tail(stdout_fd), "stderr": tail(stderr_fd),
                  "stdout_bytes": streams[stdout_fd]["bytes"], "stderr_bytes": streams[stderr_fd]["bytes"],
                  "seconds": round(seconds, 3), "changed": changed,
                  "rows": [{"changedPath": c["path"]} for c in changed if c["change"] in WRITTEN and c.get("sha256")],
                  "escaped_processes": escaped}
        if note:
            output["snapshot_note"] = note
        containment = ("pid namespace with --die-with-parent: every process of the run ends with it" if kind == "bwrap" else
                       "process group kill plus a search for processes that started after the run, descend from launchd "
                       "through such processes, and hold a file below the run temp dir or have their working directory "
                       "below the workspace; a detached child with its working directory elsewhere and no such open file "
                       "cannot be found, so escaped_processes is null (unknown) when none was found")
        if kind == "sandbox-exec" and problems:
            containment += "; " + ", ".join(problems)
        if self.network["listen"]:
            containment += "; " + LISTEN_WINDOW
        if self.ipc_sockets:
            containment += "; " + IPC_CONTAINMENT
        for item in self.exposed:
            if item["address"] not in LOOPBACK:
                containment += f"; listener bound to {item['address']}:{item['port']}, not loopback; run stopped"
                owner = "the run's, killed" if item["attributed"] else "unattributed"
                containment += f" (pid {item['pid']}, {owner})"
        if self.listen_reason == CHECK_FAILED:
            containment += "; listener check could not run; run stopped"
        evidence = {"sandbox": kind, "limits": self.limits, "memory_bounded": kind == "bwrap", "argv": self.argv,
                    **({"denied_paths": list(self.denied_paths)} if self.denied_paths else {}),
                    **({"ipc_sockets": True} if self.ipc_sockets else {}),
                    "containment": containment,
                    "network": {**self.network, "exposed": [dict(item) for item in self.exposed], "reason": self.listen_reason}}
        if self.denied_unmasked:
            evidence["denied_paths_unmasked"] = list(self.denied_unmasked)
            evidence["denied_paths_note"] = ("bwrap masks only denied paths that exist at the start; these did not, "
                                             "so this run could create, write and read them")
        return output, evidence


def execute_run(spec, argv, workspace, *, before=None, protected=(), lifeline_fd=None, network=None, spool=None,
                should_stop=None, deny_read=()):
    """launch(...).wait(should_stop): one foreground run. The optional keywords pass through to launch and
    wait; without them the run behaves as before."""
    handle = launch(spec, argv, workspace, before=before, protected=protected, lifeline_fd=lifeline_fd,
                    network=network, spool=spool, deny_read=deny_read)
    return handle.wait(should_stop) if should_stop is not None else handle.wait()
