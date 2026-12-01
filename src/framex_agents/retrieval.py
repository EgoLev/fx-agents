"""Bounded lexical discovery in one task workspace; hits remain source candidates."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

VERSION = "praxis-file-retrieval-1"
MAX_FILES = 1000
MAX_ENTRIES = 4096
MAX_DIRECTORIES = 64
MAX_BYTES = 8 * 1024 * 1024
FILE_BYTES = 262144
METADATA_BYTES = 192 * 1024
EXTENSIONS = {".md", ".txt", ".json", ".csv"}


def search(workspace, query, skip=None):
    """skip(path) -> truthy: the entry is left out silently (a locked path; see locks.py)."""
    if not isinstance(query, str) or not 0 < len(query.encode()) <= 400:
        raise ValueError("query must contain 1..400 UTF-8 bytes")
    terms = list(dict.fromkeys(word.casefold() for word in re.findall(r"\w+", query)))
    if not 1 <= len(terms) <= 12:
        raise ValueError("query must contain 1..12 lexical terms")
    root = Path(workspace).resolve(strict=True)
    candidates, inventory, skipped, reasons = [], [], [], set()
    metadata_bytes = 0
    def record(collection, item):
        nonlocal metadata_bytes
        size = len(json.dumps(item).encode())
        if metadata_bytes + size > METADATA_BYTES:
            reasons.add("metadata_bound")
            return False
        metadata_bytes += size
        collection.append(item)
        return True
    stack = [(root, 0)]
    entries_seen, directories, bytes_read, files = 0, 0, 0, 0
    deadline = time.monotonic() + 3
    while stack:
        directory, depth = stack.pop()
        directories += 1
        if directories > MAX_DIRECTORIES or depth > 8 or time.monotonic() >= deadline:
            reasons.add("directory_or_time_bound")
            break
        try:
            entries = []
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    if skip is not None and skip(Path(entry.path)):
                        continue  # a locked entry is neither read nor counted
                    entries_seen += 1
                    if entries_seen > MAX_ENTRIES:
                        reasons.add("entry_bound")
                        break
                    entries.append(entry)
            if entries_seen > MAX_ENTRIES:
                break
        except OSError:
            reasons.add("directory_unavailable")
            continue
        for entry in sorted(entries, key=lambda item: item.name):
            if time.monotonic() >= deadline:
                reasons.add("time_bound")
                break
            path = Path(entry.path)
            name = path.relative_to(root).as_posix()
            try:
                if entry.is_symlink():
                    if not record(skipped, {"path": name, "reason": "symlink"}):
                        break
                    reasons.add("symlink_excluded")
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append((path, depth + 1))
                    continue
                if path.suffix.lower() not in EXTENSIONS:
                    continue
                if files >= MAX_FILES or bytes_read >= MAX_BYTES:
                    reasons.add("file_or_byte_bound")
                    break
                # Recheck containment and reject a swapped symlink at open time.
                if not path.resolve(strict=True).is_relative_to(root):
                    raise ValueError("outside workspace")
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode) or before.st_size > FILE_BYTES:
                        raise ValueError("nonregular or oversized")
                    if before.st_size > MAX_BYTES - bytes_read:
                        reasons.add("byte_bound")
                        break
                    data = stream.read(min(FILE_BYTES, MAX_BYTES - bytes_read) + 1)
                    bytes_read += len(data)
                    after = os.fstat(stream.fileno())
                    if len(data) > FILE_BYTES or bytes_read > MAX_BYTES:
                        raise ValueError("size changed during read")
                    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                        raise ValueError("changed during read")
                text = data.decode("utf-8")
                if "\x00" in text:
                    raise ValueError("binary data")
            except (OSError, ValueError, UnicodeError):
                if not record(skipped, {"path": name, "reason": "unreadable_or_changed"}):
                    break
                reasons.add("unreadable_or_changed")
                continue
            fingerprint = hashlib.sha256(data).hexdigest()
            if not record(inventory, {"path": name, "sha256": fingerprint, "bytes": len(data)}):
                break
            files += 1
            counts = Counter(word.casefold() for word in re.findall(r"\w+", text))
            matched = [term for term in terms if counts[term]]
            if not matched:
                continue
            score = 100 * len(matched) + sum(min(counts[term], 8) for term in matched)
            for number, line in enumerate(text.splitlines(), 1):
                token = next((word for word in re.finditer(r"\w+", line) if word[0].casefold() in matched), None)
                if token is None:
                    continue
                start = max(0, token.start() - 120)
                quote = line[start:start + 480]
                candidates.append({"path": name, "sha256": fingerprint, "bytes": len(data), "line": number,
                                   "column": start + 1, "quote": quote, "matched_terms": matched, "lexical_score": score})
                break
        if reasons & {"entry_bound", "time_bound", "byte_bound", "file_or_byte_bound", "metadata_bound"}:
            break
    ordered = sorted(candidates, key=lambda item: (-item["lexical_score"], item["path"]))
    result = {"query": query, "results": json.dumps(ordered[:5], ensure_ascii=False),
              "complete": not reasons, "scanned_files": files, "omitted_hits": max(0, len(ordered) - 5),
              "scope": "Lexical candidates in current UTF-8 .md/.txt/.json/.csv files only. Quotes and hashes identify observed source versions; not accepted memory, a required-file read receipt, semantic truth or proof of absence when incomplete."}
    return result, {"version": VERSION, "terms": terms, "inventory": inventory,
                    "inventory_sha256": hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest(),
                    "skipped": skipped, "limits_reached": sorted(reasons), "bytes_read": bytes_read,
                    "entries_seen": entries_seen, "scope": "bounded cooperative filesystem observation; concurrent changes and hostile directory swaps are not an atomic snapshot"}
