"""Lock on paths that command variants deny (for example holdout data), shared by every task that can reach them.

A lock is created the first time a task selects a command with variants: every deny_read path of every variant is
stored in path_locks as an absolute resolved path, with the identities (device, inode) of its existing ancestor
chain and the allowance of its source command (the variant values that do not list it). For any later task, the
effective locks are all stored locks that lie inside its workspace, found by the identity of the workspace in a
lock's chain (so aliases, case variants, a parent folder and a subfolder all match) or by resolved path; a task
whose workspace lies inside a locked path is refused at creation. The locks are enforced whatever commands the
task selects:
- the model's own file tools (read, list, stat, find_files, write, edit, restore, delegate, verify) and the
  output observation refuse a locked path, anything below it, every spelling (case-folded, symlinks resolved) and
  a hard link to a locked file; a listing and find_files leave locked entries out;
- every run denies each locked path unless the stored allowance names its command and selected variant value
  (commands.run_denials); a later command whose variants list the same path gets no allowance; a run is refused
  while a file under a locked path has another hard link.
There is no unlock in this version; phases (exploration closed after the first confirm run) are managed by a later
building block. A confirm run that copies locked content into an unlocked file, or renames a locked folder, is out
of scope here: the copy or the renamed folder is ordinary; that later building block closes exploration after the
first confirm run.
"""
import json
import os
from pathlib import Path
import stat
import time

from .runtime import Refused

WALK_LIMIT = 10000
INSIDE = "this folder is inside a locked holdout path"


def _key(parts):
    return tuple(part.casefold() for part in parts)


def _identity(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino


def _chain(path):
    """[[dev, ino, suffix]] for each existing folder from path up to /, suffix = path relative to it ("." itself)."""
    found, current = [], path
    while True:
        try:
            dev, ino = _identity(current)
            found.append([dev, ino, path.relative_to(current).as_posix()])
        except OSError:
            pass
        if current.parent == current:
            return found
        current = current.parent


def binding_locks(binding):
    """{path: {command: [values that allow it]}} for the variant-bearing commands of one binding."""
    found = {}
    for name, item in sorted(((binding or {}).get("commands") or {}).items()):
        variants = item["descriptor"].get("variants")
        if not variants:
            continue
        lists = {value: set(entry.get("deny_read", [])) for value, entry in variants["values"].items()}
        for path in sorted(set().union(*lists.values())):
            found.setdefault(path, {})[name] = sorted(value for value, denied in lists.items() if path not in denied)
    return found


def _rows(db):
    return [(row[0], json.loads(row[1]), row[2], json.loads(row[3]))
            for row in db.execute("SELECT path, chain, source_command, allowed FROM path_locks ORDER BY created, path")]


def recorded(db, workspace):
    """{workspace-relative path: {source command: [allowing values]}} of the stored locks inside the workspace."""
    root = Path(workspace).resolve(strict=True)
    here = _identity(root)
    found = {}
    for path, chain, command, allowed in _rows(db):
        relative = next((suffix for dev, ino, suffix in chain if (dev, ino) == here), None)
        if relative is None and Path(path).is_relative_to(root):
            relative = Path(path).relative_to(root).as_posix()
        if relative in (None, "."):
            continue
        found.setdefault(relative, {}).setdefault(command, [])
        found[relative][command] = sorted(set(found[relative][command]) | set(allowed))
    return found


def refuse_inside(db, workspace):
    """ValueError when the workspace is a locked path or lies inside one."""
    root = Path(workspace).resolve(strict=True)
    ancestry, current = set(), root
    while True:
        try:
            ancestry.add(_identity(current))
        except OSError:
            pass
        if current.parent == current:
            break
        current = current.parent
    for path, chain, _, _ in _rows(db):
        identities = {(dev, ino) for dev, ino, suffix in chain if suffix == "."}
        try:
            identities.add(_identity(path))
        except OSError:
            pass
        if identities & ancestry or root == Path(path) or root.is_relative_to(path):
            raise ValueError(f"{INSIDE} ({path}); choose a folder that contains it or lies beside it")


def persist(db, workspace, binding):
    """Store the binding's locked paths (inside the caller's transaction). A path already locked for this
    workspace keeps its first allowance: a later command whose variants list it adds nothing."""
    found = binding_locks(binding)
    if not found:
        return
    root = Path(workspace).resolve(strict=True)
    existing = {_key(Path(relative).parts) for relative in recorded(db, root)}
    for relative, commands in found.items():
        if _key(Path(relative).parts) in existing:
            continue
        path = (root / relative).resolve()
        chain = json.dumps(_chain(path))
        for command, allowed in commands.items():
            db.execute("INSERT OR IGNORE INTO path_locks VALUES(?,?,?,?,?)",
                       (str(path), chain, command, json.dumps(allowed), time.time()))


def for_workspace(db, workspace):
    """The Lock of a workspace, or None when nothing is locked there. A vanished or unreadable workspace is a
    refusal (a failed receipt), never an uncertain call."""
    try:
        found = recorded(db, workspace)
        return Lock(workspace, sorted(found), {path: sorted({v for values in commands.values() for v in values})
                                               for path, commands in found.items()}) if found else None
    except (OSError, ValueError) as exc:
        raise Refused(f"the workspace is unavailable ({type(exc).__name__}); nothing was done") from None


class Lock:
    """Locked workspace-relative paths of one workspace; built per check, so it sees the current file system."""

    def __init__(self, workspace, paths, allowed=None):
        self.root = Path(workspace).resolve(strict=True)
        self.paths = sorted(set(paths))
        self.allowed = allowed or {}
        self.keys = {}
        for relative in self.paths:
            self.keys.setdefault(_key(Path(relative).parts), relative)
            resolved = (self.root / relative).resolve()
            if resolved.is_relative_to(self.root) and resolved != self.root:
                self.keys.setdefault(_key(resolved.relative_to(self.root).parts), relative)
        self._files = None

    def reason(self, relative):
        values = self.allowed.get(relative, [])
        rule = f"only {' or '.join(values)} runs may read it" if values else "no run may read it"
        return f"{relative} is locked for this task; {rule}"

    def _prefix(self, path):
        if not path.is_relative_to(self.root):
            return None
        parts = _key(path.relative_to(self.root).parts)
        for length in range(1, len(parts) + 1):
            if parts[:length] in self.keys:
                return self.keys[parts[:length]]
        return None

    def _roots(self):
        found = {}
        for relative in self.paths:
            try:
                info = os.stat(self.root / relative)
            except OSError:
                continue
            found[(info.st_dev, info.st_ino)] = relative
        return found

    def files(self):
        """{(dev, ino): (lock, file path relative to the workspace)} of regular files under existing locked paths,
        walked without following symlinks; more than WALK_LIMIT entries is a refusal (incomplete check)."""
        if self._files is not None:
            return self._files
        found, seen = {}, 0
        for relative in self.paths:
            pending = [self.root / relative]
            while pending:
                path = pending.pop()
                try:
                    info = os.lstat(path)
                except OSError:
                    continue
                seen += 1
                if seen > WALK_LIMIT:
                    raise Refused(f"the locked paths hold more than {WALK_LIMIT} entries, so hard links to them "
                                  "cannot be checked; the action was not performed")
                if stat.S_ISREG(info.st_mode):
                    found[(info.st_dev, info.st_ino)] = (relative, path.relative_to(self.root).as_posix(), info.st_nlink)
                elif stat.S_ISDIR(info.st_mode):
                    try:
                        pending += sorted((Path(entry.path) for entry in os.scandir(path)), reverse=True)
                    except OSError:
                        continue
        self._files = found
        return found

    def linked(self):
        """Files under locked paths that have another hard link, sorted (workspace-relative)."""
        self._files = None  # always a fresh walk
        return sorted(name for _, name, links in self.files().values() if links > 1)

    def match(self, path):
        """The locked path that covers path (absolute, below the workspace), or None."""
        path = Path(path)
        resolved = path.resolve()
        for candidate in (path, resolved):
            hit = self._prefix(candidate)
            if hit:
                return hit
        roots = self._roots()
        current = resolved
        while current.is_relative_to(self.root) and current != self.root:
            try:
                info = os.stat(current)
            except OSError:
                current = current.parent
                continue
            if (info.st_dev, info.st_ino) in roots:
                return roots[(info.st_dev, info.st_ino)]
            current = current.parent
        try:
            info = os.stat(resolved)
        except OSError:
            return None
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            hit = self.files().get((info.st_dev, info.st_ino))
            if hit:
                return hit[0]
        return None

    def check(self, relative):
        """Refuse a model tool's workspace-relative path that a lock covers."""
        if not isinstance(relative, str) or not relative or relative == ".":
            return
        try:
            hit = self.match(self.root / relative)
        except (OSError, ValueError):
            raise Refused("path is invalid or unavailable") from None
        if hit:
            raise Refused(self.reason(hit))
