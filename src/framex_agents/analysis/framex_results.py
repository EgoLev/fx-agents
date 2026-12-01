"""framex_results: write analysis results in the framex-results-1 format.

Analysis scripts run by the `run-analysis` command import this module from the analysis
environment (scripts/setup-analysis-env.sh installs it into site-packages; the scripts run
with `python -I`, so the workspace is never on the import path). Typical use:

    import framex_results as fr          # import before matplotlib: it sets MPLBACKEND=Agg
    import pandas as pd

    data = pd.read_csv("data/churn.csv")
    fr.inputs("data/churn.csv")
    fr.record("churn_rate", data.churn.mean(), unit="proportion", n=len(data))
    fr.save_figure(fig, "churn_by_tenure", "Churn rate by tenure band ...")
    fr.write()                           # results/<script stem>.json

Every value is checked when it is recorded; `write` validates the whole document again.
Raw JSON written by hand stays valid when it passes `validate`.

Importing the module sets MPLBACKEND=Agg unless the variable is already set, so a figure
never needs a display. The command runner passes a fixed environment and has no field for
it. Import this module before matplotlib.pyplot; when matplotlib is already imported, the
import also calls matplotlib.use("Agg") (a failure there is ignored).

inputs() accepts only files inside the working directory (the workspace); the results file
names them relative to it. A results file is at most 1 MiB.

Standard library only.
"""
import hashlib
import json
import math
import operator
import os
from pathlib import Path
import re
import sys

os.environ.setdefault("MPLBACKEND", "Agg")
if "matplotlib" in sys.modules:
    try:
        sys.modules["matplotlib"].use("Agg")
    except Exception:  # noqa: BLE001 - a backend that cannot switch keeps its own; savefig still works
        pass

VERSION = "framex-results-1"
MAX_VALUES = 5000
ID = re.compile(r"[a-z][a-z0-9_]{0,63}")
UNITS = {"proportion", "percent", "count", "ratio", "none"}
CURRENCY = re.compile(r"currency:[A-Z]{3}")
SHA256 = re.compile(r"[0-9a-f]{64}")
FIELDS = {"id", "value", "unit", "ci", "ci_level", "n", "p", "script", "inputs_sha256"}
STRING_BYTES = 1024
INPUT_KEY_BYTES = 512
TEXT_BYTES = 4096
MAX_BYTES = 1 << 20

_values = []
_inputs = {}


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _encodable(text):
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:  # a lone surrogate
        return False


def _input_key(key):
    """A workspace-relative POSIX path: not absolute, no "..", backslash or NUL, at most 512 bytes."""
    return (isinstance(key, str) and key and _encodable(key) and len(key.encode()) <= INPUT_KEY_BYTES
            and "\0" not in key and "\\" not in key and not key.startswith("/")
            and ".." not in key.split("/"))


def _check_id(identifier):
    if not isinstance(identifier, str) or not ID.fullmatch(identifier):
        raise ValueError(f"{identifier!r}: id must match [a-z][a-z0-9_]{{0,63}}")
    return identifier


def _check_unit(name, unit):
    if not isinstance(unit, str):
        raise ValueError(f"{name}: unit must be a string")
    if not _encodable(unit):
        raise ValueError(f"{name}: unit must be valid text")
    if unit in UNITS or CURRENCY.fullmatch(unit):
        return
    if unit.startswith("currency:"):
        raise ValueError(f"{name}: unit currency needs an ISO 4217 code in capitals, for example currency:CHF")
    if not 1 <= len(unit) <= 32 or any(ord(c) < 32 or ord(c) == 127 for c in unit):
        raise ValueError(f"{name}: unit must be proportion, percent, count, currency:<ISO>, ratio, none "
                         "or free text of 1 to 32 characters without control characters")


def _check_entry(entry):
    """Raise ValueError naming the id and the field when one entry is not framex-results-1."""
    if not isinstance(entry, dict):
        raise ValueError("every value must be an object")
    name = _check_id(entry.get("id"))
    extra = set(entry) - FIELDS
    if extra:
        raise ValueError(f"{name}: unsupported field(s) {', '.join(sorted(extra))}")
    for field in ("value", "unit"):
        if field not in entry:
            raise ValueError(f"{name}: {field} is missing")
    value = entry["value"]
    if isinstance(value, str):
        if not _encodable(value) or len(value.encode()) > STRING_BYTES or "\0" in value:
            raise ValueError(f"{name}: value must be at most {STRING_BYTES} UTF-8 bytes without NUL")
    elif not _finite(value):
        raise ValueError(f"{name}: value must be a finite number or a string, not {value!r}")
    _check_unit(name, entry["unit"])
    if "ci" in entry:
        ci = entry["ci"]
        if not isinstance(ci, list) or len(ci) != 2 or not all(_finite(x) for x in ci):
            raise ValueError(f"{name}: ci must be two finite numbers [low, high]")
        if ci[0] > ci[1]:
            raise ValueError(f"{name}: ci low {ci[0]} is above high {ci[1]}")
    if "ci_level" in entry:
        if "ci" not in entry:
            raise ValueError(f"{name}: ci_level needs ci")
        if not _finite(entry["ci_level"]) or not 0 < entry["ci_level"] < 1:
            raise ValueError(f"{name}: ci_level must be a number between 0 and 1, for example 0.95")
    if "n" in entry and (type(entry["n"]) is not int or entry["n"] < 0):
        raise ValueError(f"{name}: n must be an integer of at least 0")
    if "p" in entry and (not _finite(entry["p"]) or not 0 <= entry["p"] <= 1):
        raise ValueError(f"{name}: p must be a number from 0 to 1")
    if "script" in entry and (not isinstance(entry["script"], str) or not _input_key(entry["script"])):
        raise ValueError(f"{name}: script must be a workspace-relative path")
    if "inputs_sha256" in entry:
        hashes = entry["inputs_sha256"]
        if (not isinstance(hashes, dict) or
                any(not _input_key(k) or not isinstance(v, str) or not SHA256.fullmatch(v)
                    for k, v in hashes.items())):
            raise ValueError(f"{name}: inputs_sha256 must map workspace-relative file paths (no absolute path, "
                             "'..', backslash or NUL, at most 512 bytes) to SHA-256 hex digests")
    return name


def validate(doc):
    """Check a whole framex-results-1 document; raise ValueError naming the id and field."""
    if not isinstance(doc, dict) or set(doc) != {"version", "values"}:
        raise ValueError("a results document has exactly the fields version and values")
    if doc["version"] != VERSION:
        raise ValueError(f"version must be {VERSION}")
    values = doc["values"]
    if not isinstance(values, list) or len(values) > MAX_VALUES:
        raise ValueError(f"values must be a list of at most {MAX_VALUES} entries")
    seen = set()
    for entry in values:
        name = _check_entry(entry)
        if name in seen:
            raise ValueError(f"{name}: id is recorded twice")
        seen.add(name)


def _number(name, field, value):
    """numpy and pandas scalars become plain int or float; bool is refused."""
    if value is None or isinstance(value, (str, bool)):
        return value
    try:
        return operator.index(value)
    except TypeError:
        pass
    try:
        return float(value)
    except OverflowError:
        raise ValueError(f"{name}: {field} is too large for a finite number") from None
    except (TypeError, ValueError):
        raise ValueError(f"{name}: {field} must be a number, not {type(value).__name__}") from None


def record(id, value, unit="none", ci=None, ci_level=None, n=None, p=None):
    """Record one result value; it is checked now and written by write()."""
    name = _check_id(id)
    if any(entry["id"] == name for entry in _values):
        raise ValueError(f"{name}: id is recorded twice")
    if isinstance(value, bool):
        raise ValueError(f"{name}: value must be a finite number or a string, not a boolean")
    entry = {"id": name, "value": value if isinstance(value, str) else _number(name, "value", value), "unit": unit}
    if ci is not None:
        try:
            entry["ci"] = [_number(name, "ci", x) for x in ci]
        except TypeError:
            raise ValueError(f"{name}: ci must be two finite numbers [low, high]") from None
    for field, given in (("ci_level", ci_level), ("n", n), ("p", p)):
        if given is not None:
            entry[field] = _number(name, field, given)
    _check_entry(entry)
    _values.append(entry)
    return entry


def _relative(path):
    """The resolved path relative to the working directory (the workspace) as POSIX text, or None outside it."""
    try:
        return Path(path).resolve().relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, ValueError, RuntimeError):
        return None


def inputs(*paths):
    """Hash the data files the script read; the hashes go into every value of the next write()."""
    hashed = {}
    for path in paths:
        key = _relative(path)
        if key is None or key == "." or not _input_key(key):
            raise ValueError(f"inputs: {path} is outside the workspace; record only workspace files")
        try:
            hashed[key] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError as error:
            raise ValueError(f"inputs: cannot read {path}: {error.strerror or error}") from None
    _inputs.update(hashed)


def _script():
    """The script as a workspace-relative path; outside the workspace only its file name."""
    if not sys.argv or not sys.argv[0]:
        return "unknown"
    key = _relative(sys.argv[0])
    return key if key and _input_key(key) else Path(sys.argv[0]).name or "unknown"


def _replace_from_temporary(target, fill):
    """Write target through a temporary file beside it; the temporary file never survives a failure."""
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        fill(temporary)
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def save_figure(fig, id, text):
    """Save fig (any object with savefig(path)) as figures/<id>.png with the description figures/<id>.txt."""
    name = _check_id(id)
    if (not isinstance(text, str) or not text.strip() or "\0" in text or not _encodable(text)
            or len(text.strip().encode()) > TEXT_BYTES):
        raise ValueError(f"{name}: text must describe what the figure shows in at most {TEXT_BYTES} UTF-8 bytes "
                         "without NUL")
    folder = Path("figures")
    folder.mkdir(exist_ok=True)
    png, txt = folder / f"{name}.png", folder / f"{name}.txt"
    image = folder / f".{name}.{os.getpid()}.png"  # keeps the .png suffix, which savefig uses for the format
    try:
        fig.savefig(str(image))
        _replace_from_temporary(txt, lambda path: path.write_text(text.strip() + "\n", encoding="utf-8"))
        os.replace(image, png)
    finally:
        try:
            image.unlink()
        except FileNotFoundError:
            pass
        _close(fig)
    return png, txt


def _close(fig):
    """Release the figure when it offers a way to (matplotlib keeps every open figure in pyplot)."""
    try:
        pyplot = sys.modules.get("matplotlib.pyplot")
        if pyplot is not None and fig.__class__.__module__.startswith("matplotlib"):
            pyplot.close(fig)
        elif callable(getattr(fig, "close", None)):
            fig.close()
    except Exception:  # noqa: BLE001 - closing is a courtesy; the files are written
        pass


def write(path=None):
    """Write all recorded values to path (default results/<script stem>.json) and return the path."""
    script = _script()
    target = Path(path) if path is not None else Path("results") / f"{Path(script).stem}.json"
    values = []
    for entry in _values:
        entry = dict(entry, script=script)
        if _inputs:
            entry["inputs_sha256"] = dict(sorted(_inputs.items()))
        values.append(entry)
    doc = {"version": VERSION, "values": values}
    validate(doc)
    data = (json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > MAX_BYTES:
        raise ValueError(f"results: {len(values)} values take {len(data)} bytes, more than the {MAX_BYTES} bytes "
                         "a results file may have; split them across scripts")
    target.parent.mkdir(parents=True, exist_ok=True)
    _replace_from_temporary(target, lambda path: path.write_bytes(data))
    return target
