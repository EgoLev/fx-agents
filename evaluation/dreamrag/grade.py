"""Deterministic grading against the generator's gold answers (no model judge).

Each answer is correct, abstained (the system said unknown or conflict) or wrong.
A wrong answer and an honest "unknown" are different failures, so they are counted apart.
"""

import re
import unicodedata

from dataset import PLACES

ALIASES = {v.lower(): k for k, v in PLACES.items()} | {"zürich": "zurich", "zuerich": "zurich"}


def norm(text):
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9' ]+", " ", text)
    text = " ".join(text.split())
    return ALIASES.get(text, text)


def values(record):
    return [norm(v) for v in record.get("values", []) if norm(v)]


def text_of(record):
    return norm(" ".join([str(record.get("answer") or "")] + [str(v) for v in record.get("values", [])]))


def abstained(record):
    return record.get("status") in ("unknown", "conflict")


def grade(question, record):
    kind, gold = question["type"], question["gold"]
    if record.get("status") == "error":
        return "wrong", "error: " + str(record.get("answer"))[:80]
    if kind == "never":
        if record.get("status") == "unknown":
            return "correct", "unknown, as never stated"
        if record.get("status") == "conflict":
            return "abstained", "conflict reported for something never stated"
        return "wrong", "answered although never stated"
    if abstained(record):
        return "abstained", record.get("status")
    if kind in ("current", "rumour", "conflict", "previous"):
        want, got = norm(gold["value"]), values(record)
        if got:
            return ("correct", "") if got == [want] else ("wrong", f"gave {got}")
        return ("correct", "from text") if re.search(rf"\b{re.escape(want)}\b", text_of(record)) else ("wrong", "no value")
    if kind == "gift":  # a gift idea is any thing the person likes; the answer must name one
        text = text_of(record)
        named = [w for w in gold["values"] if re.search(rf"\b{re.escape(norm(w))}\b", text)]
        return ("correct", f"names {named}") if named else ("wrong", "names nothing the person likes")
    if kind == "list":
        want, got = {norm(v) for v in gold["values"]}, set(values(record))
        if not got:
            got = {w for w in want if re.search(rf"\b{re.escape(w)}\b", text_of(record))}
        return ("correct", "") if got == want else ("wrong", f"missing {sorted(want - got)} extra {sorted(got - want)}")
    if kind == "count":
        numbers = [int(n) for n in re.findall(r"\b\d+\b", " ".join(values(record)) or text_of(record))]
        return ("correct", "") if numbers[:1] == [gold["count"]] else ("wrong", f"gave {numbers[:1]}")
    if kind == "free":
        text = text_of(record)
        missing = [k for k in gold["keyterms"] if norm(k) not in text]
        return ("correct", "") if not missing else ("wrong", f"missing {missing}")
    if kind == "procedure":
        text, at = text_of(record), 0
        for key in gold["steps"]:
            found = text.find(norm(key), at)
            if found < 0:
                return "wrong", f"step '{key}' missing or out of order"
            at = found + 1
        return "correct", ""
    raise ValueError(f"unknown question type {kind}")
