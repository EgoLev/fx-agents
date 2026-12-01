"""Stream 3: how many trap messages (hedges and negations, tag "trap" in conversation.jsonl) become memories?

For each extraction source it loads the journal into one FrameX session with the current memory rules, then
counts the proposals from trap messages, how many became dr#Memory, and the rejection reasons of the rest.

    uv run python evaluation/dreamrag/stream3_traps.py --dataset M            # gold, llm (Llama 3.1 8B), noisy
    uv run python evaluation/dreamrag/stream3_traps.py --dataset M --json out.json
Offline: it reads the recorded extractions only; no model is called.
"""
import argparse
import collections
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bench  # noqa: E402
import datamemory  # noqa: E402
from framex.tools import decode  # noqa: E402

SOURCES = {"gold": None, "llm": "meta-llama/llama-3.1-8b-instruct", "noisy": None}


def audit(folder, source, extractor, binary):
    utterances, _, _ = datamemory.load_dataset(folder)
    path = folder / f"extractions-{extractor.replace('/', '--')}.jsonl" if extractor else None
    rows = datamemory.extraction(utterances, source, path=path)
    traps = {u["uid"]: u["text"] for u in utterances if "trap" in u.get("tags", [])}
    with datamemory.Memory(folder, rows, binary=binary) as memory:
        def ids(query, var="P"):
            answer, _ = memory.query(query)
            return [b for b in answer.get("bindings", [])]
        accepted = {str(decode(b["P"])): b for b in ids("?P:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#value -> ?V]")}
        reasons = collections.defaultdict(list)
        for b in ids("?P:dr#Proposal[dr#rejected -> ?R]"):
            reasons[str(decode(b["P"]))].append(str(decode(b["R"])))
        proposals = [str(decode(b["P"])) for b in ids("?P:dr#Proposal")]
    trap_props = [p for p in proposals if p.split("_")[0] in traps]
    trap_mem = [p for p in trap_props if p in accepted]
    why = collections.Counter(r for p in trap_props if p not in accepted for r in reasons.get(p, ["(none)"]))
    return {"source": source, "trap_messages": len(traps), "trap_proposals": len(trap_props),
            "trap_memories_accepted": len(trap_mem),
            "trap_messages_with_memory": len({p.split("_")[0] for p in trap_mem}),
            "all_memories": len(accepted), "trap_rejection_reasons": dict(why),
            "accepted_examples": [f"{p}: {traps[p.split('_')[0]]}" for p in trap_mem[:5]]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="M")
    ap.add_argument("--binary")
    ap.add_argument("--json")
    args = ap.parse_args()
    folder = HERE / "datasets" / args.dataset
    binary = bench.binary_path(args.binary)
    out = [audit(folder, s, e, binary) for s, e in SOURCES.items()]
    for r in out:
        print(f"{r['source']:6} trap msgs {r['trap_messages']:3}  trap proposals {r['trap_proposals']:3}  "
              f"accepted {r['trap_memories_accepted']:3} (msgs {r['trap_messages_with_memory']})  "
              f"all memories {r['all_memories']:4}  rejected-why {r['trap_rejection_reasons']}")
    if args.json:
        Path(args.json).write_text(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
