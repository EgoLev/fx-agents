"""render-report: turn a report source with references into a report backed by results files.

    python render.py SOURCE OUTPUT [--locale de-CH|de-DE|en]      (cwd = the workspace)

The source (`*.src.md`) holds prose and references; every number in the report must come from a
`framex-results-1` file in results/ (`{{r:id}}`), be a figure (`{{fig:id}}`) or be an explicit literal
with a reason (`{{lit:0.05|alpha level}}`). The renderer executes no workspace code. It writes OUTPUT
and OUTPUT.provenance.json together, and only after every check has passed; on any failure it writes
nothing. Standard library only (it runs under the analysis environment's Python).

References:
    {{r:id}}                 value with the default format of its unit
    {{r:id|pct:1}}           proportion x 100 (percent as is) with 1 decimal and a percent sign
    {{r:id|num:3}}           number with 3 decimals;  {{r:id.n|int}} integer with digit grouping
    {{r:id.ci|pct:1}}        confidence interval low-high, with the level when the value has one
    {{r:id.p|p}}             p = 0.003 or p < 0.001
    modifier `|sep:none`     no digit grouping, e.g. {{r:id.n|int|sep:none}}
Fields after the id: value (default), ci, n, p.
Every results/**/*.json is validated, even when unreferenced, so that ids stay unique; staleness (inputs_sha256)
is checked only for the results files the source references (ruling R21). An input render may not read (a
path locked for render-report, or an unreadable file) is not checked and is listed under "unchecked_inputs"
in the provenance file, never reported as missing.
Numbers exempted as years, dates or code are listed under "exempt" in the provenance file.
"""
import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import stat
import string
import sys
import threading
import tempfile
import unicodedata
import datetime
import errno
from decimal import Decimal, ROUND_HALF_EVEN, localcontext

try:
    from . import framex_results
except ImportError:  # run as a script (python -I omits its directory): the shipped sibling module
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import framex_results

PROVENANCE_VERSION = "framex-report-provenance-1"
MAX_BYTES = 1 << 20
LOCALES = {  # decimal separator, digit grouping, percent suffix, confidence-interval label
    "de-CH": (".", "'", " %", "{level} %-KI"),
    "de-DE": (",", ".", " %", "{level} %-KI"),
    "en": (".", ",", "%", "{level}% CI"),
}
ID = r"[a-z][a-z0-9_]{0,63}"
REF = re.compile(r"\{\{r:(" + ID + r")(?:\.(value|ci|n|p))?((?:\|[^{}|]*)*)\}\}")
FIG = re.compile(r"\{\{fig:(" + ID + r")\}\}")
LIT = re.compile(r"\{\{lit:([^|{}]*)\|([^{}]*)\}\}")
TOKEN = re.compile("|".join(p.pattern for p in (REF, FIG, LIT)))
FENCE = re.compile(r"^ {0,3}(?:(`{3,})[^`]*|(~{3,}).*)$")
CLOSE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
LIST_MARK = re.compile(r"^((?:[ \t]*>)*[ \t]*)(\d{1,2}(?:\.\d{1,2})*[.)])(?=\s)")
HEADING_NUM = re.compile(r"^([ ]{0,3}#{1,6}[ \t]+)(\d{1,2}(?:\.\d{1,2})*\.?)(?=\s)")
FOOTNOTE = re.compile(r"\[\^(\d{1,2})\]")
FOOTNOTE_DEF = re.compile(r"^ {0,3}\[\^(\d{1,2})\]:", re.M)
DATE = re.compile(r"(?<![0-9.\-/])(?:[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{4}|[0-9]{4}-[0-9]{2}-[0-9]{2})(?![0-9])")
ENTITY = re.compile(r"&[A-Za-z][A-Za-z0-9]*;?")
PUNCT = string.punctuation
MARKDOWN_SPECIALS = "\\*_`[]#|~"
STALE_NOTE = " (all results files are validated so that ids stay unique)"


class RenderError(Exception):
    """The render failed; nothing was written."""


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _rel(path, root):
    return path.relative_to(root).as_posix()


def _inside(path, root, what):
    """The resolved path, which must lie inside the workspace root."""
    resolved = Path(path).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise RenderError(f"{what} {path} is outside the workspace") from None
    return resolved


def _read(path, root, what):
    resolved = _inside(path, root, what)
    try:
        if resolved.stat().st_size > MAX_BYTES:
            raise RenderError(f"{_rel(resolved, root)} is larger than 1 MiB")
        return resolved.read_bytes()
    except OSError as error:
        raise RenderError(f"cannot read {what} {_rel(resolved, root) if resolved.is_relative_to(root) else path}: "
                          f"{error.strerror or error}") from None


# ---- results -------------------------------------------------------------------------------------

def _load_results(root):
    """Every results/**/*.json: validated, ids unique. Returns ({id: (file, entry)}, {file: sha}); staleness is
    checked later, only for the referenced files (_check_inputs)."""
    ids, hashes = {}, {}
    folder = root / "results"
    for path in sorted(folder.rglob("*.json")) if folder.is_dir() else []:
        name = _rel(path, root)
        data = _read(path, root, "results file")
        try:
            doc = json.loads(data.decode("utf-8"),
                             parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"{c} is not allowed")))
            framex_results.validate(doc)
        except (ValueError, UnicodeDecodeError, RecursionError) as error:
            raise RenderError(f"{name} is not a valid framex-results-1 file: {error}{STALE_NOTE}") from None
        for entry in doc["values"]:
            if entry["id"] in ids:
                raise RenderError(f"{entry['id']}: id appears in both {ids[entry['id']][0]} and {name}")
            ids[entry["id"]] = (name, entry)
        hashes[name] = _sha256(data)
    return ids, hashes


def _check_inputs(root, ids, used):
    """Ruling R21: staleness of every inputs_sha256 entry of the referenced results files (`used`). Raises on a
    changed, missing or outside input; returns [{file, input, reason}] for inputs render may not read."""
    unchecked = []
    pairs = sorted({(file, key, expected) for file, entry in ids.values() if file in used
                    for key, expected in entry.get("inputs_sha256", {}).items()})
    for file, key, expected in pairs:
        reason = _check_fresh(root, file, key, expected)
        if reason and {"file": file, "input": key, "reason": reason} not in unchecked:
            unchecked.append({"file": file, "input": key, "reason": reason})
    return unchecked


def _denial(error):
    """"locked" for a sandbox denial (EPERM), "unreadable" for any other refusal."""
    return "locked" if getattr(error, "errno", None) == errno.EPERM else "unreadable"


def _check_fresh(root, name, key, expected):
    """None when the input is unchanged; "locked" or "unreadable" when render may not read it. A missing input
    below a folder render may not read is not checked either (no existence oracle on a locked folder)."""
    target = root / key
    try:
        current = _sha256(_inside(target, root, "input").read_bytes())
    except RenderError:
        raise RenderError(f"{name} is stale: {key} is outside the workspace") from None
    except (FileNotFoundError, NotADirectoryError):
        parent = _inside(target, root, "input").parent
        while parent != root and parent.is_relative_to(root):
            try:
                os.stat(parent)
            except PermissionError as error:
                return _denial(error)
            except OSError:
                pass
            parent = parent.parent
        raise RenderError(f"{name} is stale: {key} is missing") from None
    except PermissionError as error:
        return _denial(error)
    except OSError:
        return "unreadable"
    if current != expected:
        raise RenderError(f"{name} is stale: {key} changed")
    return None


# ---- number formatting ---------------------------------------------------------------------------

def _decimal(value):
    return Decimal(value) if isinstance(value, int) else Decimal(repr(value))


def _group(digits, sep):
    if not sep:
        return digits
    head = len(digits) % 3 or 3
    parts = [digits[:head]] + [digits[i:i + 3] for i in range(head, len(digits), 3)]
    return sep.join(parts)


def _fixed(dec, places, locale, group=True):
    """dec rounded half-even to `places` decimals, with the locale's separators."""
    point, thousands, _, _ = LOCALES[locale]
    with localcontext() as ctx:
        ctx.prec = 400
        q = dec.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    if q == 0:
        q = abs(q)
    text = format(q, "f")
    sign = "-" if text.startswith("-") else ""
    whole, _, frac = text.lstrip("-").partition(".")
    return sign + _group(whole, thousands if group else "") + (point + frac if frac else "")


def _shortest(dec, locale, group=True):
    places = max(0, -dec.normalize().as_tuple().exponent)
    return _fixed(dec, places, locale, group)


def _text(value):
    """Text for the report: newlines flattened, Markdown punctuation and HTML escaped."""
    value = re.sub(r"[\r\n\t\x0b\x0c\x85\u2028\u2029]+", " ", value)
    for char in MARKDOWN_SPECIALS:
        value = value.replace(char, "\\" + char)
    return html.escape(value, quote=False)


def _percent_fits(unit):
    return unit in ("proportion", "percent")


def _parse_format(spec, ref, where):
    """('', None, {}) for the default; otherwise (name, argument, modifiers)."""
    mods, name, arg = {}, None, None
    for part in spec.split("|"):
        if part == "":
            continue
        key, _, value = part.partition(":")
        if key == "sep":
            if value != "none":
                raise RenderError(f"{where}: {ref}: sep must be sep:none")
            mods["sep"] = False
        elif key in ("pct", "num"):
            if not re.fullmatch(r"\d{1,2}", value) or int(value) > 10:
                raise RenderError(f"{where}: {ref}: {key} needs a number of decimals from 0 to 10, e.g. {key}:1")
            name, arg = key, int(value)
        elif key in ("int", "p"):
            if value:
                raise RenderError(f"{where}: {ref}: {key} takes no argument")
            name = key
        else:
            raise RenderError(f"{where}: {ref}: unknown format {part!r} (pct:N, num:N, int, p, sep:none)")
    return name, arg, mods


def _number_parts(value, unit, fmt, locale, ref, where):
    """(prefix, body, suffix) of one number; raises when the format does not fit the unit."""
    name, arg, mods = fmt
    group = mods.get("sep", True)
    _, _, percent, _ = LOCALES[locale]
    dec = _decimal(value)
    if name == "pct":
        if not _percent_fits(unit):
            raise RenderError(f"{where}: {ref}: pct fits only proportion and percent values, not unit {unit!r}")
        return "", _fixed(dec * 100 if unit == "proportion" else dec, arg, locale, group), percent
    if name == "num":
        return "", _fixed(dec, arg, locale, group), ""
    if name == "int":
        return "", _fixed(dec, 0, locale, group), ""
    if name == "p":
        raise RenderError(f"{where}: {ref}: p fits only the p field, e.g. {{{{r:id.p|p}}}}")
    # default format of the unit
    if unit == "proportion":
        return "", _fixed(dec * 100, 1, locale, group), percent
    if unit == "percent":
        return "", _fixed(dec, 1, locale, group), percent
    if unit == "count":
        return "", _shortest(dec, locale, group), ""
    if unit == "ratio":
        return "", _fixed(dec, 2, locale, group), ""
    if unit.startswith("currency:"):
        return _text(unit[9:]) + " ", _fixed(dec, 2, locale, group), ""
    if unit == "none":
        return "", _shortest(dec, locale, group), ""
    return "", _shortest(dec, locale, group), " " + _text(unit)


def _p_text(value, locale):
    point = LOCALES[locale][0]
    dec = _decimal(value)
    if dec < Decimal("0.001"):
        return "p < 0" + point + "001"
    return "p = " + _fixed(dec, 3, locale)


def _render_ref(identifier, field, spec, entry, locale, ref, where):
    fmt = _parse_format(spec, ref, where)
    name = fmt[0]
    unit = entry["unit"]
    if field in (None, "value"):
        value = entry["value"]
        if isinstance(value, str):
            if name:
                raise RenderError(f"{where}: {ref}: a text value takes no format")
            return _text(value)
        prefix, body, suffix = _number_parts(value, unit, fmt, locale, ref, where)
        return prefix + body + suffix
    if field not in entry:
        raise RenderError(f"{where}: {ref}: {identifier} has no {field}")
    if field == "n":
        if name in ("pct", "p"):
            raise RenderError(f"{where}: {ref}: n is a count; use int or num")
        prefix, body, suffix = _number_parts(entry["n"], "count", fmt, locale, ref, where)
        return prefix + body + suffix
    if field == "p":
        if name in (None, "p"):
            return _p_text(entry["p"], locale)
        if name == "int":
            raise RenderError(f"{where}: {ref}: p is a probability; use p, num:N or pct:N")
        prefix, body, suffix = _number_parts(entry["p"], "proportion", fmt, locale, ref, where)
        return prefix + body + suffix
    # ci
    if isinstance(entry["value"], str):
        raise RenderError(f"{where}: {ref}: a text value has no ci")
    if name == "p":
        raise RenderError(f"{where}: {ref}: p fits only the p field")
    low = _number_parts(entry["ci"][0], unit, fmt, locale, ref, where)
    high = _number_parts(entry["ci"][1], unit, fmt, locale, ref, where)
    text = low[0] + low[1] + "–" + high[1] + low[2]
    if "ci_level" in entry:
        level = _shortest(_decimal(entry["ci_level"]) * 100, locale, group=False)
        text += " (" + LOCALES[locale][3].format(level=level) + ")"
    return text


# ---- source scanning -----------------------------------------------------------------------------

def _blank(text, start, end):
    return text[:start] + " " * (end - start) + text[end:]


def _isnum(char):
    return unicodedata.category(char).startswith("N")


def _candidates(text):
    """(start, end) of every number as the reader sees it: any Unicode numeric characters joined by . , ' / ."""
    i, n = 0, len(text)
    while i < n:
        if not _isnum(text[i]):
            i += 1
            continue
        j = i + 1
        while j < n:
            if _isnum(text[j]):
                j += 1
            elif text[j] in ".,'\u2019/" and j + 1 < n and _isnum(text[j + 1]):
                j += 2
            else:
                break
        yield i, j
        i = j


def _code_spans(line):
    """(start, end) of the code spans of one line; a backslash-escaped backtick opens none."""
    spans, i, n = [], 0, len(line)
    while i < n:
        char = line[i]
        if char == "\\" and i + 1 < n and line[i + 1] in PUNCT:
            i += 2
        elif char == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            close = next((m for m in re.finditer(r"`+", line[j:]) if len(m.group()) == j - i), None)
            if close:
                end = j + close.end()
                spans.append((i, end))
                i = end
            else:
                i = j
        else:
            i += 1
    return spans


def _code_numbers(text, number):
    return [{"text": text[a:b], "line": number, "reason": "code"} for a, b in _candidates(text)]


def _valid_date(text):
    try:
        if "." in text:
            day, month, year = (int(x) for x in text.split("."))
        else:
            year, month, day = (int(x) for x in text.split("-"))
        datetime.date(year, month, day)
    except ValueError:
        return False
    return True


def _footnote_definitions(source):
    """Labels n of `[^n]:` definitions that start a real line: not in fenced code and not near a stray backtick."""
    labels, fence, stray = set(), None, False
    for line in source.split("\n"):
        if fence:
            close = CLOSE_FENCE.match(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence):
                fence = None
            continue
        match = FENCE.match(line)
        if match:
            fence = match.group(1) or match.group(2)
            continue
        if not line.strip():
            stray = False
            continue
        work = line
        for a, b in _code_spans(line):
            work = _blank(work, a, b)
        if "`" in work:
            stray = True  # a code span may stay open across lines; count no definition until the paragraph ends
            continue
        definition = FOOTNOTE_DEF.match(line)
        if definition and not stray:
            labels.add(definition.group(1))
    return labels


def _scan(work, number, name, footnotes=frozenset()):
    """Raise on the first bare number of `work` (code and tokens blanked); return the exempted numbers."""
    exempt = []

    def fail(column, text, why):
        raise RenderError(f"{name}:{number}:{column + 1}: {why} {text!r}; write {{{{r:id}}}} from a results file "
                          "or {{lit:value|reason}} (a link or entity with a number needs a literal or code span)")

    if "&#" in work:
        fail(work.index("&#"), "&#", "numeric character references are not allowed:")
    for m in ENTITY.finditer(work):
        decoded = html.unescape(m.group())
        if decoded != m.group() and any(_isnum(c) for c in decoded):
            fail(m.start(), m.group(), "an entity that renders a number:")
    for pattern in (LIST_MARK, HEADING_NUM):
        m = pattern.match(work)
        if m:
            rest = work[m.end(m.lastindex):].lstrip()
            first = rest[:1]
            if first and (unicodedata.category(first).startswith("L") or unicodedata.category(first) in ("Ps", "Pi")
                          or first in "\"'*_"):
                exempt.append({"text": m.group(m.lastindex), "line": number, "reason": "numbering"})
                work = _blank(work, m.start(m.lastindex), m.end(m.lastindex))
    for m in list(FOOTNOTE.finditer(work)):
        if m.group(1) in footnotes:
            exempt.append({"text": m.group(), "line": number, "reason": "footnote"})
            work = _blank(work, m.start(), m.end())
    for m in list(DATE.finditer(work)):
        if not _valid_date(m.group()):
            continue
        exempt.append({"text": m.group(), "line": number, "reason": "date"})
        work = _blank(work, m.start(), m.end())
    for start, end in _candidates(work):
        text = work[start:end]
        before = work[start - 1] if start else ""
        after = work[end] if end < len(work) else ""
        if re.fullmatch(r"[0-9]+", text) and not after.isalpha() and after != "_":
            if before and before in string.ascii_letters:
                continue  # digits after letters: H1, Q3, x2
            if before == "-" and start >= 2 and work[start - 2] in string.ascii_letters:
                word = re.search(r"[A-Za-z]+$", work[:start - 1]).group()
                if word[0].isupper():
                    exempt.append({"text": f"{word}-{text}", "line": number, "reason": "name"})
                    continue  # a hyphenated name with an integer: GPT-6
        if re.fullmatch(r"[0-9]{4}", text) and 1900 <= int(text) <= 2100:
            exempt.append({"text": text, "line": number, "reason": "year"})
            continue
        fail(start, text, "bare number")
    return exempt


def _read_figure(root, identifier, cache):
    if identifier not in cache:
        png, txt = root / "figures" / f"{identifier}.png", root / "figures" / f"{identifier}.txt"
        for path, what in ((png, "image"), (txt, "description")):
            if not path.is_file():
                raise RenderError(f"figure {identifier}: the {what} {_rel(path, root)} is missing")
        png_data = _read_bytes(png, root)
        txt_data = _read_bytes(txt, root)
        try:
            lines = [l.strip() for l in txt_data.decode("utf-8").strip().splitlines() if l.strip()]
        except UnicodeDecodeError:
            raise RenderError(f"figure {identifier}: {_rel(txt, root)} is not UTF-8 text") from None
        if not lines:
            raise RenderError(f"figure {identifier}: {_rel(txt, root)} is empty")
        cache[identifier] = (lines, {"id": identifier, "png": _rel(png, root), "png_sha256": _sha256(png_data),
                                     "txt": _rel(txt, root), "txt_sha256": _sha256(txt_data)})
    return cache[identifier]


def _read_bytes(path, root):
    resolved = _inside(path, root, "figure file")
    try:
        return resolved.read_bytes()
    except OSError as error:
        raise RenderError(f"cannot read {_rel(resolved, root)}: {error.strerror or error}") from None


def _figure_markdown(identifier, lines):
    return f"![{_text(lines[0])}](figures/{identifier}.png)\n\n*{_text(' '.join(lines))}*"


def _transform(source, ids, hashes, locale, root, name):
    out_lines, references, literals, used_files, figures, exempt = [], [], [], {}, {}, []
    fence = None
    footnotes = _footnote_definitions(source)
    for number, line in enumerate(source.split("\n"), 1):
        if fence:
            close = CLOSE_FENCE.match(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence):
                fence = None
            else:
                exempt.extend(_code_numbers(line, number))
            out_lines.append(line)
            continue
        match = FENCE.match(line)
        if match:
            fence = match.group(1) or match.group(2)
            out_lines.append(line)
            continue
        work = line
        for a, b in _code_spans(line):
            exempt.extend(_code_numbers(line[a:b], number))
            work = _blank(work, a, b)
        pieces, last = [], 0
        for m in TOKEN.finditer(work):
            where = f"{name}:{number}:{m.start() + 1}"
            ref = line[m.start():m.end()]
            pieces.append(line[last:m.start()])
            last = m.end()
            work = _blank(work, m.start(), m.end())
            if ref.startswith("{{r:"):
                rm = REF.fullmatch(ref)
                identifier = rm.group(1)
                if identifier not in ids:
                    raise RenderError(f"{where}: unknown result id {identifier!r}")
                file, entry = ids[identifier]
                text = _render_ref(identifier, rm.group(2), rm.group(3), entry, locale, ref, where)
                used_files[file] = hashes[file]
                references.append({"ref": ref, "id": identifier, "file": file, "text": text})
                pieces.append(text)
            elif ref.startswith("{{fig:"):
                identifier = FIG.fullmatch(ref).group(1)
                try:
                    lines, record = _read_figure(root, identifier, figures)
                except RenderError as error:
                    raise RenderError(f"{where}: {error}") from None
                pieces.append(_figure_markdown(identifier, lines))
            else:
                value, reason = LIT.fullmatch(ref).groups()
                value, reason = value.strip(), reason.strip()
                if not value:
                    raise RenderError(f"{where}: a literal needs a value: {{{{lit:VALUE|reason}}}}")
                if not 3 <= len(reason) <= 80:
                    raise RenderError(f"{where}: a literal needs a reason of 3 to 80 characters: {ref}")
                literals.append({"value": value, "reason": reason})
                pieces.append(_text(value))
        pieces.append(line[last:])
        position = work.find("{{")
        if position >= 0:
            raise RenderError(f"{name}:{number}:{position + 1}: malformed reference "
                              "(use {{r:id}}, {{fig:id}} or {{lit:value|reason}})")
        exempt.extend(_scan(work, number, name, footnotes))
        out_lines.append("".join(pieces))
    return ("\n".join(out_lines), references, literals, used_files,
            [record for _, record in figures.values()], exempt)


# ---- render --------------------------------------------------------------------------------------

_UMASK_LOCK = threading.Lock()


def _default_mode():
    """0o666 minus the process umask (read by setting and restoring it, under a lock)."""
    with _UMASK_LOCK:
        mask = os.umask(0)
        os.umask(mask)
    return 0o666 & ~mask


def _temporary(directory, data, mode):
    """A new file with unpredictable name (O_EXCL), complete, with the given permission bits."""
    descriptor, name = tempfile.mkstemp(dir=directory, prefix=".render-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            os.fchmod(handle.fileno(), mode)
    except BaseException:
        os.unlink(name)
        raise
    return Path(name)


def _mode_of(path):
    return stat.S_IMODE(path.stat().st_mode) if path.exists() else _default_mode()


def _write_pair(provenance_path, provenance_data, output_path, output_data):
    """Replace provenance, then report; a failure leaves the previous pair (or nothing) in place."""
    for path in (provenance_path, output_path):
        if path.is_symlink() or path.is_dir():
            raise RenderError(f"{path.name}: the target must be a regular file path, not a symlink or directory")
    old = provenance_path.read_bytes() if provenance_path.exists() else None
    old_mode = _mode_of(provenance_path)
    temporaries = []
    try:
        temporaries.append(_temporary(provenance_path.parent, provenance_data, old_mode))
        temporaries.append(_temporary(output_path.parent, output_data, _mode_of(output_path)))
        os.replace(temporaries[0], provenance_path)
        try:
            os.replace(temporaries[1], output_path)
        except BaseException as original:
            restore_error = None
            try:
                if old is None:
                    provenance_path.unlink(missing_ok=True)
                else:
                    restore = _temporary(provenance_path.parent, old, old_mode)
                    temporaries.append(restore)
                    os.replace(restore, provenance_path)
            except BaseException as error:  # noqa: BLE001 - the new provenance must never sit beside the old report
                restore_error = error
                try:
                    provenance_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if restore_error is not None:
                original.add_note(f"restoring the previous provenance also failed: {restore_error}")
            raise original from None
    finally:
        for temporary in temporaries:
            temporary.unlink(missing_ok=True)


def render(source, output, locale="de-CH", root=None):
    """Render `source` (*.src.md) to `output` (*.report.md, + `.provenance.json`) and return the provenance;
    RenderError writes nothing."""
    if locale not in LOCALES:
        raise RenderError(f"locale must be one of {', '.join(LOCALES)}, not {locale!r}")
    root = Path(root if root is not None else Path.cwd()).resolve()
    source, output = Path(source), Path(output)
    if not source.name.endswith(".src.md"):
        raise RenderError(f"the source {source.name} must end in .src.md")
    if not output.name.endswith(".report.md"):
        raise RenderError(f"the output {output.name} must end in .report.md")
    if not source.is_absolute():
        source = root / source
    if not output.is_absolute():
        output = root / output
    source_path = _inside(source, root, "source")
    output_path = _inside(output.parent, root, "output") / output.name
    if output_path == source_path:
        raise RenderError("the output must not be the source file")
    name = _rel(source_path, root)
    raw = _read(source_path, root, "source")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RenderError(f"{name} is not UTF-8 text") from None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    try:
        with localcontext() as ctx:
            ctx.prec = 400
            ids, hashes = _load_results(root)
            body, references, literals, used, figures, exempt = _transform(text, ids, hashes, locale, root, name)
            unchecked = _check_inputs(root, ids, used)
    except ArithmeticError as error:
        raise RenderError(f"{name}: a number cannot be formatted ({error.__class__.__name__}); "
                          "its magnitude or decimals are out of range") from None
    provenance = {"version": PROVENANCE_VERSION, "source": {"path": name, "sha256": _sha256(raw)},
                  "results": [{"path": path, "sha256": digest} for path, digest in sorted(used.items())],
                  "figures": figures, "references": references, "literals": literals, "exempt": exempt,
                  "unchecked_inputs": unchecked, "locale": locale}
    prov_data = (json.dumps(provenance, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        _write_pair(Path(str(output_path) + ".provenance.json"), prov_data, output_path, body.encode("utf-8"))
    except OSError as error:
        raise RenderError(f"cannot write {output.name}: {error.strerror or error}") from error
    return provenance


def main(argv=None):
    parser = argparse.ArgumentParser(description="Render a backed report from a source with references.")
    parser.add_argument("source")
    parser.add_argument("output")
    parser.add_argument("--locale", default="de-CH", choices=sorted(LOCALES))
    args = parser.parse_args(argv)
    try:
        render(Path(args.source), Path(args.output), args.locale, Path.cwd())
    except RenderError as error:
        print(f"render-report: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
