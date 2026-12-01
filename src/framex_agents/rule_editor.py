"""Operator rule files of local applications: list, change a parameter, replace the text.

A principal may register a rules directory (`"rules": "/abs/dir"` in service.json). Each
application is a subdirectory with NAME.fx and optionally NAME-test.fx (expectations).
Applications such as the admission or briefing examples read these files in their
commands; the agent itself never writes them. A change is installed only when the
candidate parses (`framex check`) and its regression file passes (`framex test`); the
previous text is kept under versions/ with its hash. Parameters are single lines of the
form `policy[NAME -> VALUE].` with an optional comment.
"""
import difflib
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

PARAM = re.compile(r'^policy\[(\w+) -> (.+?)\]\.(\s*//.*)?$')
NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
MAX_BYTES = 262144


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def files(root):
    root = Path(root)
    found = []
    for path in sorted(root.glob("*/*.fx")) if root.is_dir() else []:
        if path.name.endswith("-test.fx") or not NAME.fullmatch(path.stem) or path.is_symlink():
            continue
        found.append(path)
    return found


def find(root, name):
    matches = [p for p in files(root) if p.stem == name]
    if len(matches) != 1:
        raise LookupError(f"no unique rule file {name}")
    return matches[0]


def params(text):
    return [{"line": n, "name": m.group(1), "value": m.group(2), "comment": (m.group(3) or "").strip()}
            for n, line in enumerate(text.splitlines(), 1) if (m := PARAM.match(line))]


def listing(root):
    result = []
    for path in files(root):
        text = path.read_text()
        tests = path.with_name(path.stem + "-test.fx")
        versions = sorted((path.parent / "versions").glob(path.stem + "-*.fx")) if (path.parent / "versions").is_dir() else []
        result.append({"name": path.stem, "application": path.parent.name, "sha256": digest(text), "text": text,
                       "params": params(text), "has_tests": tests.exists(), "versions": len(versions)})
    return {"rules": result}


def literal(value):
    value = str(value).strip().strip('"')
    try:
        float(value)
        return value
    except ValueError:
        if not re.fullmatch(r'[^"\\\n]{1,120}', value):
            raise ValueError("A text value has 1 to 120 characters, without quotes or backslashes.")
        return json.dumps(value)


def install(path, new_text, binary, expected_sha256=None):
    """Check and test a candidate; replace the file only when both pass. Returns a report."""
    old = path.read_text()
    if expected_sha256 is not None and expected_sha256 != digest(old):
        return {"installed": False, "reason": "the rules changed since they were loaded; reload and repeat",
                "message": "The rules changed in the meantime. Reload them and repeat the change."}
    if len(new_text.encode()) > MAX_BYTES:
        return {"installed": False, "reason": "rule file too large"}
    if new_text == old:
        return {"installed": False, "reason": "unchanged", "message": "No change."}
    tests = path.with_name(path.stem + "-test.fx")
    with tempfile.TemporaryDirectory() as folder:
        candidate = Path(folder) / path.name
        candidate.write_text(new_text)
        check = subprocess.run([binary, "check", str(candidate)], capture_output=True, text=True, timeout=60)
        if check.returncode != 0:
            return {"installed": False, "reason": "the rules do not parse",
                    "message": "FrameX cannot read the changed rules; nothing was applied. "
                               "The previous rules stay active; the error is shown below.",
                    "detail": (check.stderr or check.stdout).strip().replace(str(candidate), path.name)[-800:]}
        summary, failed = "no regression file", []
        if tests.exists():
            test = subprocess.run([binary, "test", str(candidate), str(tests)], capture_output=True, text=True, timeout=60)
            summary = (test.stdout.strip().splitlines() or ["?"])[-1]
            failed = [line.replace(str(tests.parent) + "/", "") for line in test.stdout.splitlines() if line.startswith("FAIL")]
            if test.returncode != 0 or " 0 failed" not in summary:
                counts = re.match(r"(\d+) passed, (\d+) failed", summary)
                broken, total = (int(counts[2]), int(counts[1]) + int(counts[2])) if counts else (len(failed), None)
                return {"installed": False, "reason": "regression tests fail", "tests": summary, "failures": failed[:12],
                        "message": f"This change would break {broken} of {total or '?'} test cases. "
                                   "The previous rules stay active.",
                        "broken_expectations": expectations(tests, failed)[:12]}
    versions = path.parent / "versions"
    versions.mkdir(exist_ok=True)
    (versions / f"{path.stem}-{time.strftime('%Y%m%d-%H%M%S')}-{digest(old)[:12]}.fx").write_text(old)
    path.write_text(new_text)
    diff = [line for line in difflib.unified_diff(old.splitlines(), new_text.splitlines(), lineterm="", n=0)
            if not line.startswith(("+++", "---", "@@"))]
    return {"installed": True, "tests": summary, "diff": diff, "previous_sha256": digest(old), "sha256": digest(new_text)}


def expectations(tests, failed):
    """The source text of each failed expectation, e.g. 'complete[status -> "..."]' (expected true, got unknown)."""
    lines = tests.read_text().splitlines()
    found = []
    for entry in failed:
        match = re.search(r":(\d+):\d+ (expected \w+, got .+)$", entry)
        if match and 0 < int(match[1]) <= len(lines):
            text = re.sub(r"^expect \w+:\s*", "", lines[int(match[1]) - 1].strip()).rstrip(".")
            found.append({"expectation": text, "outcome": match[2]})
    return found


def change_param(path, name, op, value, binary, expected_sha256=None):
    lines = path.read_text().splitlines()
    matches = [(i, m) for i, line in enumerate(lines) if (m := PARAM.match(line)) and m.group(1) == name]
    if not matches:
        raise LookupError(f"no parameter {name}")
    value = literal(value)
    if op == "add":
        lines.insert(matches[-1][0] + 1, f"policy[{name} -> {value}].")
    elif op == "remove":
        hits = [i for i, m in matches if m.group(2) == value]
        if not hits:
            raise LookupError(f"{name} has no value {value}")
        del lines[hits[0]]
    elif op == "set":
        if len(matches) > 1:
            raise ValueError(f"{name} has several values; add or remove one.")
        index, match = matches[0]
        lines[index] = f"policy[{name} -> {value}]." + (match.group(3) or "")
    else:
        raise ValueError("op is set, add or remove")
    return install(path, "\n".join(lines) + "\n", binary, expected_sha256)
