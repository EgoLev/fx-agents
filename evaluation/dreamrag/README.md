# DreamRAG benchmark: the memory of a personal assistant, measured

This folder measures the memory the System overview draws (*The memory of a personal assistant*,
Hackathon 3): it stores what a small group of people tell an assistant, answers questions with the memory
that fits (rules for known facts and procedures, retrieval and a language model for everything else) and
can consolidate its memory at night («dreaming»). Every answer comes with its route, the memory lines it
read, its citations and, where the rules answered, a proof back to the sentence someone said.

The memory is the agent's own: the same rules (`src/framex_agents/policies/dreamrag.fx` and
`dreamrag-route.fx`), the same answer core (`src/framex_agents/dreamrag_pipeline.py`) and the same prompts
(`src/framex_agents/prompts/dreamrag/`). This folder adds the datasets, the baselines, grading, recorded
model calls and the measurements.

## Setup and the model

```sh
uv sync && sh scripts/install-engine.sh       # once, from the repository root (see the main README)
uv run python evaluation/dreamrag/bench.py run --dataset S --strategy all -v
```

**Offline by default.** Every model call is replayed from `recorded/calls/`, so a run needs no network and
no key, and gives the same numbers every time. You need the key only for **live runs**: a new prompt, new
retrieval settings, your own data. Add `--live`; calls that are not recorded yet are then made and recorded.
Label every live run as such.

```sh
export OPENAI_API_KEY=...                      # your team's key (or OPENROUTER_API_KEY); never written to any file
uv run python evaluation/dreamrag/bench.py run --dataset S --strategy hybrid --model openai/gpt-6-luna --live --max-usd 0.50 --out my-runs
```

The key may be an OpenAI key (`OPENAI_API_KEY`, calls go to api.openai.com as `gpt-6-luna`) or an
OpenRouter key (`OPENROUTER_API_KEY`); with both set, OpenRouter is used, and `DREAMRAG_TRANSPORT=openai`
or `openrouter` chooses. Calls are recorded under `openai/gpt-6-luna` either way, so they replay the same.
Only `openai/gpt-6-luna` is allowed in the hackathon. `--max-usd` stops a live run before it spends more.
The bundled calls were recorded at temperature 0; OpenAI's gpt-6 models accept only their default
temperature, so two live runs through OpenAI can give different answers. A recorded call replays the same.

## Commands

```sh
B="uv run python evaluation/dreamrag/bench.py"
$B run --dataset S --strategy all -v                    # every strategy, offline replay
$B run --dataset M --strategy hybrid --only current list -v
$B run --dataset M --strategy hybrid --extraction noisy  # a weaker extractor (seeded errors)
$B run --dataset M --strategy similarity                 # retrieval only
$B run --dataset L --strategy hybrid --dream rules --max-matches 50000000
$B run --dataset M --strategy hybrid --fallback contextual
$B run --dataset M --strategy hybrid --rules my-rule.fx  # your rule file, composed after the memory rules
$B run --dataset M --strategy hybrid --memory my-dreamrag.fx   # a copy of the memory rules, changed
$B report evaluation/dreamrag/runs/M_*.json              # a table: correct / abstained / wrong, cost, time
$B explain --dataset M 'alice[livesIn -> "lucerne"]'     # the proof of a fact, back to its message
$B why --dataset M 'carol[livesIn -> "zurich"]'          # what blocks a fact
uv run python evaluation/dreamrag/explore.py              # http://127.0.0.1:8797/: compare runs question by question
```

A run writes `runs/<size>_<strategy>_<model>[_options].json`: every question with its route, outcome,
answer, values, memory lines shown, citations and verdict, model calls (tokens, cost, latency) and the time
spent in FrameX and retrieval, then a summary with correct / abstained / wrong per question type.
Use `--out DIR` to keep your before and after runs apart.

| Option | Values | Default |
|---|---|---|
| `--dataset` | S (65 messages, 20 questions), M (605, 50), L (6005, 50) | S |
| `--strategy` | full-history, last-k, summary, similarity, rules, hybrid, all | hybrid |
| `--model` | the answer, interpretation and dream model | openai/gpt-6-luna |
| `--extraction` | gold (perfect), noisy (seeded errors, `--noise 0.15`), llm (recorded, `--extractor MODEL`) | gold |
| `--interpret` | model, or gold (the generator's structured question, a diagnostic control) | model |
| `--embedder` | hash, or a recorded embedding model such as sentence-transformers/all-minilm-l6-v2 | hash |
| `--forgetting` | the forgetting curve's strength in days (MemoryBank) | off |
| `--fallback` | strict (an unknown exact answer stays unknown), contextual (search may try) | strict |
| `--dream` | rules (consolidation only), or a model id (also episodes) | off |
| `--memory`, `--rules`, `--route` | your copy of the memory rules, extra rule files, your copy of the router | the agent's |
| `--max-matches` | the FrameX match budget; L needs 50000000 | engine default |
| `--only` | question types to run | all |

## The six strategies

| Strategy | What the answer model reads | Memory types used |
|---|---|---|
| `full-history` | every message | working memory as the whole history |
| `last-k` | the last 20 messages | trimmed working memory |
| `summary` | stacked summaries of 50-message chunks + the last 20 | summarisation |
| `similarity` | 8 messages: top 20 by cosine, MMR λ = 0.5, lost-in-the-middle order | RAG |
| `rules` | nothing: the router answers exact and steps questions, otherwise «unknown» | semantic, procedural |
| `hybrid` | the System overview: router, exact, steps, episodes, and search with the rules' labels | all, routed by rules |

## Question types (the generator's gold answers)

| Type | Example from S |
|---|---|
| `current` | Where does George live? |
| `rumour` | Where does Bob live? |
| `conflict` | Where does Carol live at the moment? |
| `list` | What does Carol like? |
| `never` | Does Alice like birdwatching? |
| `previous` | Where did George live before moving to Basel? |
| `count` | How many times has Carol said they like opera? |
| `free` | Which trip is Carol planning? |
| `procedure` | How do I renew the parking permit? |
| `gift` | What could I give Alice for their birthday? |

Each answer is graded deterministically (`grade.py`, no model judge): **correct**, **abstained** (the memory
said unknown or conflict) or **wrong**. An honest «unknown» and a wrong answer are different failures.

## Where the System overview lives in the code

| Box | Where |
|---|---|
| Message, Extraction (LLM), Quote check | `datamemory.py` (datasets; recorded extractions with `--extraction llm`, `bench.py extract`), `dreamrag_pipeline.remember_message` (the agent) |
| Journal | `dreamrag.journal_source`, the same for a dataset and for the agent |
| FrameX memory rules | `src/framex_agents/policies/dreamrag.fx`, with `dataset-profile.fx` (slots, views, reminder, gift idea) |
| Embeddings | `src/framex_agents/dreamrag_retrieval.py`; `pipeline.Index` embeds every message once |
| Interpretation (LLM), Router (rules), Routes 1–3, Episode route, Citation check | `src/framex_agents/dreamrag_pipeline.py`, `policies/dreamrag-route.fx` |
| Answer + trace | the record of each question in a run file |
| When?, Archive, Episodes, Accept an episode | `policies/dreamrag.fx` (rules), `dream.py` (a dataset, night by night) |

`bench.py run` takes further rule files (`--rules`), a copy of the memory rules (`--memory`) and a copy of
the router (`--route`). A new prompt file in `src/framex_agents/prompts/dreamrag/` changes the model calls, so
a run with it is a live run.

## Files

| File | Purpose |
|---|---|
| `bench.py` | `run`, `extract`, `report`, `explain`, `why` |
| `pipeline.py` | the six strategies behind one question interface |
| `datamemory.py` | a dataset as the agent's journal, extraction sources, one FrameX session |
| `dream.py` | dreaming over a dataset, night by night |
| `llm.py`, `recorded/calls/`, `prices.json` | recorded model calls with receipts (tokens, cost, latency) |
| `grade.py` | deterministic grading against the generator's gold answers |
| `dataset.py`, `datasets/` | the seeded generator and the datasets S, M, L |
| `dataset-profile.fx` | the datasets' memory profile |
| `runs/`, `record.sh` | the bundled runs and the commands that made them |
| `explore.py`, `web/explore.html` | a read-only viewer of the runs |

Tests: `uv run python tests/test_dreamrag_bench.py` (the benchmark) and `tests/test_dreamrag.py` (the memory).

## Stream 3 (Lucrezia): Don't trust, verify (input gates)

**What and why.** The quote check was only `quote in text`, so a value absent from its quote, a hedge ("I might
move to Vevey") or a negation ("I can't stand cilantro") became a fact. Python now also states whether the
value is in the quote and whether the sentence hedges, negates or reports hearsay, and the accept rule rejects
such proposals with a visible reason (`bench.py explain … 'uN_k[dr#rejected -> ?R]'`).

**Files changed**
- `src/framex_agents/dreamrag.py`: `HEDGE_CUES` (one list: might, maybe, perhaps, one day, don't, do not, can't stand,
  cannot stand, never, no longer, heard), `fold`, `value_in_quote` (case/accent folded; an ISO or `MM-DD` date matches
  "6 August", "23. November", "6.8."; a note in parentheses is ignored; link slots with a range are exempt, their
  value names a thing), `hedged_or_negated` (checked on the sentence of the message that holds the quote, because
  quotes can cut the hedge off: "live in Zug"). Both emitted as `dr#valueInQuote` / `dr#hedgedOrNegated` in `journal_source`.
- `src/framex_agents/policies/dreamrag.fx`: accept rule only (plus two `closed slot` declarations it needs):
  requires `dr#valueInQuote -> true`, `NOT dr#hedgedOrNegated`, a non-empty subject; three new rejection reasons.
- `src/framex_agents/dreamrag_pipeline.py`: an empty subject is no longer replaced by the speaker.
- Tests: `tests/test_dreamrag.py` (6 new tests, 3 expectations updated), `tests/fixtures/dreamrag/dreamrag-test.fx`
  and `tests/test_dreamrag_bench.py` (hand-written proposals now state `dr#valueInQuote`).
- `evaluation/dreamrag/stream3_traps.py`: counts proposals from trap messages (tag `trap`) that become `dr#Memory`.

**Before / after** (dataset M, hybrid; correct/abstained/wrong; run files in `runs-stream3/`)

| type | gold before | gold after | Llama 8B before | Llama 8B after | noisy before | noisy after |
|---|---|---|---|---|---|---|
| current | 5/0/0 | 5/0/0 | 4/1/0 | 4/0/1 | 4/0/1 | 4/0/1 |
| rumour | 0/0/5 | **2/0/3** | 0/0/5 | 1/0/4 | 0/0/5 | 1/0/4 |
| conflict | 0/5/0 | **3/2/0** | 0/5/0 | 2/3/0 | 0/4/1 | 2/2/1 |
| list | 5/0/0 | 5/0/0 | 0/0/5 | 0/0/5 | 3/0/2 | 3/0/2 |
| never | 5/0/0 | 5/0/0 | 5/0/0 | 5/0/0 | 5/0/0 | 5/0/0 |
| previous | 1/3/1 | 1/3/1 | 1/3/1 | 1/3/1 | 1/3/1 | 1/3/1 |
| count | 0/0/5 | 0/0/5 | 0/0/5 | 0/0/5 | 0/0/5 | 0/0/5 |
| free | 5/0/0 | 5/0/0 | 4/1/0 | 4/1/0 | 5/0/0 | 5/0/0 |
| procedure | 5/0/0 | 5/0/0 | 4/0/1 | 4/0/1 | 3/0/2 | 3/0/2 |
| gift | 5/0/0 | 5/0/0 | 5/0/0 | **0/5/0** | 2/3/0 | 2/3/0 |
| **total** | 31/8/11 | **36/5/9** | 23/10/17 | 21/12/17 | 23/10/17 | **26/8/16** |
| trap memories accepted | 0 (0 proposed) | 0 | 23 (of 31 proposed, 33 trap msgs) | **0** | 4 (of 4) | **0** |

The gate changes the memory lines a search-route answer sees, so 12 answer calls were new (gold q26 q27 q30 q37;
Llama q26 q27 q29 q30 q34 q37 q39; noisy q37). They were made LIVE once (`openai/gpt-6-luna`, `--max-usd 0.50`,
`--only` the affected types, output in `runs-stream3/after-LIVE/`) and recorded in `recorded/calls/`; the
`after` runs above are then a full offline replay of all 50 questions.

**Regressions.** Llama `gift` 5/0/0 → 0/5/0: Llama cuts quotes at the apostrophe ("Alice's birthday is on 1 August"
→ quote `Alice`) and invents birthdays (`2026-01-01`, quote `I`), so those birthdays are now rejected; the old
correct gift answers rested on unverifiable facts. Llama `current`: one question abstained → wrong. Text ingest: an inferred
label ("Partnerin" from "bin mit Sara zusammen") is now rejected. Hearsay ("I heard X moved to Y") is no longer a
fact, which is what lifts rumour and conflict. `ReplayTests.test_bundled_runs_replay_to_their_recorded_numbers`
fails: the bundled S runs in `runs/` record pre-gate grades and were not re-recorded.

**Runs.** `before` and `after`: OFFLINE replay. `after-LIVE`: LIVE (`openai/gpt-6-luna`, 12 new answer calls,
5405 input + 1005 output tokens ≈ 0.0010 USD at prices.json), only for answers the gate made unrecorded. Engine built with
`SDKROOT=…/MacOSX26.5.sdk` (the 27.0 SDK fails to link); live calls need `SSL_CERT_FILE=/etc/ssl/cert.pem` with
uv's Python on this Mac (otherwise `CERTIFICATE_VERIFY_FAILED`).

**Tests.** `tests/test_dreamrag.py`: 63/63 pass (6 new: value not in quote → rejected; "I might move to Bern" →
rejected with the hedge reason, also when the quote cuts the hedge off; "I can't stand cilantro" → no `likes` fact;
a plain statement still accepted; empty subject rejected; helper checks). `tests/test_dreamrag_bench.py`: 13/14;
the one failure is the bundled-runs replay above. Existing tests that changed, and why: two exact rejection-reason
lists now include "value not in the quote" for rows that were already rejected; text ingest now rejects the
inferred label "Partnerin"; the relation test uses the real sentence instead of a placeholder quote; the rules test
expects S rumour and S q5 (a conflict that came only from hearsay) to be correct; hand-written proposals in
`dreamrag-test.fx` and the dream test state `dr#valueInQuote`.

**Status against the Stream 3 brief.** Tasks 1–4 and the deliverables are done; the optional output gate is not.
Gold extraction on M is 36/50, not 31: the five protected types (current, list, never, procedure, gift) stay 5/5,
and the rise comes from rejecting hearsay (`heard` is on the cue list).

**Merging.** In `dreamrag.fx` only the accept rule changed, plus two `closed slot` declarations at the top; the
supersede and conflict rules are untouched. Python changes are in `dreamrag.py` (helpers and `journal_source`)
and one line in `dreamrag_pipeline.py`.

**Known limits.** The cue list matches the dataset's trap templates ("I hate olives" would still pass); the value
check is a substring check without word boundaries ("art" in "party"); a cue anywhere in the quote's sentence
rejects every fact in it; only DreamRAG facts are gated (the key/value memory, episodes and procedure steps are not).

**Reproduce.**
```sh
B="uv run python evaluation/dreamrag/bench.py"
$B run --dataset M --strategy hybrid --out runs-stream3/after
$B run --dataset M --strategy hybrid --extraction llm --extractor meta-llama/llama-3.1-8b-instruct --out runs-stream3/after
$B run --dataset M --strategy hybrid --extraction noisy --out runs-stream3/after
uv run python evaluation/dreamrag/stream3_traps.py --dataset M --json runs-stream3/after/traps.json
uv run python tests/test_dreamrag.py && uv run python tests/test_dreamrag_bench.py
```

**Coding agent.** Claude Code (VS Code extension), model Claude Opus 5.5 (`claude-opus-5-5`); an earlier GitHub
Copilot session left no changes in the repository.
