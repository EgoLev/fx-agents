"""T2.3 / T4.1 offline: which extracted rows do the DreamRAG rules accept although the quote does not
support them? Loads a dataset with an extraction (gold, noisy or a recorded LLM extraction) into the real
rules and lists accepted memories (dr#Memory) whose value is not in the quote, and those from trap
(hedge / negation) sentences.

    uv run python reports/live/quote_check.py M meta-llama--llama-3.1-8b-instruct
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "evaluation" / "dreamrag"))
from framex.tools import decode  # noqa: E402

import datamemory  # noqa: E402

size, extractor = sys.argv[1], sys.argv[2]
folder = ROOT / "evaluation" / "dreamrag" / "datasets" / size
utts = {json.loads(l)["uid"]: json.loads(l) for l in open(folder / "conversation.jsonl")}
if extractor in ("gold", "noisy"):
    rows = datamemory.extraction(list(utts.values()), extractor)
else:
    rows = datamemory.extraction(None, "llm", path=folder / f"extractions-{extractor}.jsonl")

with datamemory.Memory(folder, rows, binary=str(ROOT / ".venv/bin/framex"), max_matches=50_000_000) as m:
    ans, _ = m.query("?P:dr#Memory[dr#of -> ?U; dr#value -> ?V; dr#quote -> ?Q; dr#about -> ?X]")
    mems = [{k: str(decode(b[k])) for k in "PUVQX"} for b in ans.get("bindings", [])]
    cur, _ = m.query("?P[dr#current -> true]")
    current = {str(decode(b["P"])) for b in cur.get("bindings", [])}

unsupported = [x for x in mems if x["V"].lower() not in x["Q"].lower()]
trap = [x for x in mems if "trap" in utts.get(x["U"], {}).get("tags", [])]
print(json.dumps({
    "dataset": size, "extraction": extractor, "accepted_memories": len(mems),
    "value_not_in_quote": len(unsupported), "value_not_in_quote_current": sum(x["P"] in current for x in unsupported),
    "from_trap_sentences": len(trap), "from_trap_sentences_current": sum(x["P"] in current for x in trap),
    "examples_unsupported": [{"uid": x["U"], "text": utts.get(x["U"], {}).get("text"), "about": x["X"], "value": x["V"],
                              "quote": x["Q"], "current": x["P"] in current} for x in unsupported[:6]],
    "examples_trap": [{"uid": x["U"], "text": utts.get(x["U"], {}).get("text"), "about": x["X"], "value": x["V"],
                       "quote": x["Q"], "current": x["P"] in current} for x in trap[:6]],
}, indent=1))
