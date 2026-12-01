# FrameX-Agents

FrameX-Agents is a hybrid agent framework: a **language model proposes** the next action, and
**FrameX rules decide** whether it is allowed, whether the task continues, whether it is really
complete and when it stops. The host carries out only what the rules admitted and records every
step in a journal, so each result can be inspected, explained and replayed.

It runs locally: a browser interface, a terminal client and a command line, with a memory whose
decisions are readable rules, tools in an OS sandbox, schedules, and rule files you can change
safely.

## Setup

You need [uv](https://docs.astral.sh/uv/), Python 3.11+ and a Rust toolchain
([rustup](https://rustup.rs)) to build the FrameX engine.

```sh
uv sync                          # .venv with the FrameX client and framex_agents
sh scripts/install-engine.sh     # builds the FrameX engine into .venv/bin/framex
cp .env.example .env             # then put your OPENAI_API_KEY into .env
sh bin/startagent.sh             # opens http://127.0.0.1:8795
```

Stop it with `sh bin/stopagent.sh`. The FrameX core (Rust engine and Python client) is not part of
this repository; it comes from the public release <https://gitlab.com/ds-unisg/framex-core>, pinned
to one commit in `pyproject.toml`.

## Using it

- **Browser** (<http://127.0.0.1:8795>):
  - **Chats:** give the agent work, with permissions per task.
  - **Agents:** pre-configured requests.
  - **Schedules:** recurring work and an inbox.
  - **Settings:** language, rule files, memory.
- **Terminal:** `bin/framex-chat` shows every step live: the model's proposal, the rules'
  decision, and the data that left the computer.
- **Command line:**

```sh
set -a; . ./.env; set +a
bin/framex-agents ask "Read notes.txt and create summary.txt" --workspace ~/files --allow-write
bin/framex-agents show TASK_ID
```

Reading the workspace is always allowed. Creating or changing files, web search, tools and memory
are granted per request.

## Hackathon 3: the DreamRAG memory

The memory of the System overview (remember · answer · dream) is the agent's DreamRAG memory
([memory](docs/memory.md)); [`evaluation/dreamrag/`](evaluation/dreamrag/README.md) measures it on the
datasets S, M and L with six strategies. After the setup above (`uv sync` and the engine), it runs
**offline from recorded model calls**, without a key:

```sh
uv run python evaluation/dreamrag/bench.py run --dataset S --strategy all -v
uv run python evaluation/dreamrag/bench.py report evaluation/dreamrag/runs/M_*.json
uv run python evaluation/dreamrag/explore.py          # http://127.0.0.1:8797/
```

Live runs (a new prompt, new retrieval settings, your own data) need your team's key, in
`OPENAI_API_KEY` or `OPENROUTER_API_KEY`, and `--live`; only `openai/gpt-6-luna` is allowed. Label every
live run as such.

## Documentation

| Document | Content |
|---|---|
| [Architecture](docs/architecture.md) | How the loop works: proposals, rules, execution, journal, statuses |
| [Configuration](docs/configuration.md) | Models and keys, permissions, `service.json`, where data is stored |
| [Rules](docs/rules.md) | F-Logic basics, the agent's policies, your own rule files, agent specifications |
| [Memory](docs/memory.md) | Key/value memory and DreamRAG, the system overview's memory: remember, answer through a rules router, dream |
| [Tools](docs/tools.md) | Files, commands, web search and citations, skills, MCP |
| [Service](docs/service.md) | Browser, terminal client, schedules, HTTP API |
| [Development](docs/development.md) | Tests and how to extend the agent |
| [Examples](examples/README.md) | Tool templates |
| [Evaluation](evaluation/README.md) | Paired evaluator, the τ²-bench gate and the DreamRAG benchmark |

## Repository layout

```
framex-agents/
├── bin/                 framex-agents (CLI), framex-chat (terminal),
│                        startagent.sh / stopagent.sh / resetagent.sh
├── src/framex_agents/   the program (Python package)
│   ├── policies/        the agent's FrameX rules (*.fx); assistant.fx is the main policy
│   ├── profiles/        the DreamRAG memory profile startagent.sh sets up
│   ├── static/          the browser interface
│   └── *.py             runtime and journal, assistant, model adapters, service, memory, tools
├── docs/                the documentation above
├── tests/               offline tests (test_*.py, test_browser.cjs)
│   ├── fixtures/        recorded test data, analysis datasets
│   └── helpers/         fake servers the tests start
├── examples/            tool templates (commands/)
├── evaluation/          paired evaluator, LLM judges, τ²-bench gate (tau2/)
├── skills/              skill packages (guidance the model loads when a skill is selected)
└── scripts/             install-engine.sh, verify-agents.sh, setup-analysis-env.sh
```

## Tests

```sh
sh scripts/verify-agents.sh                    # all offline tests: scripted model, real engine, no key
uv run python tests/test_dreamrag.py            # one file
```

## Part A: Analysis

We tested the DreamRAG memory with coding agents (Claude Code, Codex, Antigravity/Gemini, plus one run live-checked with gpt-6-luna) and consolidated their findings into six categories: [audit_reports/part-a-consolidated-findings.md](audit_reports/part-a-consolidated-findings.md) (the individual reports are next to it in `audit_reports/`).

**Category order we chose:** 1 Memory quality, 2 Trust & explainability, 3 Privacy & control, 4 Robustness, 5 UX/UI, 6 Performance & cost.

**Top 5 findings**
1. Hearsay beats an own statement: a later "I heard Bob moved to X" replaces Bob's own words (rumour 0/5 and conflict 0/5 correct in every recorded hybrid/rules run).
2. No count route: "How many times did Carol say...?" goes to an LLM over 8 retrieved messages (count 0/5).
3. No history route: "Where did Alice live before Lucerne?" goes to search (previous 1/5), although the earlier values are in the memory.
4. The citation check is decorative: it only checks that a cited line was shown, not that it supports the answer, and it never blocks an answer.
5. Forget does not erase: the text stays in the database, the readable files, the vectors and the episodes.

[Team board photo]

Feature per person:
- EgoLev: Stream 2, symbolic count and history routes
- [Team member 2: feature]
- [Team member 3: feature]
- [Team member 4: feature]

## Part B: Stream 2 (EgoLev)

**The feature.** Questions like "How many times did Carol say she likes baking?" and "Where did Alice live before Lucerne?" used to be answered by an LLM that read 8 retrieved messages. The search step drops exactly the repeats and earlier values these questions need, so the answers were wrong (count 0/5, previous 1/5 on M and L). Now FrameX rules plus Python answer them from the full memory (live statements and those a dream archived), with a proof, citations, and **no answer-model call**; only the interpretation call remains.

**Files changed**
- `src/framex_agents/policies/dreamrag-route.fx`: routes `count` and `history` (a known person and slot; history only for one-value slots), outcome rules, steps gate, "no" outcome.
- `src/framex_agents/dreamrag_pipeline.py`: `_statements`, `_count`, `_history`, answer texts and the follow-ups below; `answer()` passes `sensitive=...` (the one touch of a Stream 4 function).
- `tests/test_dreamrag_routes.py` (new): 65 tests, no model calls.
- `tests/test_dreamrag_bench.py`: updated on purpose (history no longer routes to search, `rules` answers count/previous, `ReplayTests` rewritten).
- `tests/test_dreamrag.py`: one assertion (line 777) changed to the new answer text; not run (see limitations).
- `evaluation/dreamrag/runs/before/stream2/`, `runs/after/stream2/`: the runs, with `COMMANDS.md`.
- `audit_reports/stream2-plan.md`, `audit_reports/stream2-handoff.md`: plan, design decisions, audit trail. `.gitignore`: `*.key`, `*.pem`.

**Results** (offline replay, gpt-6-luna, gold extraction, original `grade.py`; correct / abstained / wrong; produced by `bench.py run`, runs in `runs/before|after/stream2/`; L with `--max-matches 2000000`). `--dream rules` runs are identical to the plain ones.

| Run | previous | count | total | USD/question | model calls |
|---|---|---|---|---|---|
| M hybrid before | 1/3/1 | 0/0/5 | 31/8/11 | 0.000085 | 65 |
| M hybrid after | **5/0/0** | **5/0/0** | **40/5/5** | 0.000064 | 55 |
| L hybrid before | 1/3/1 | 0/0/5 | 29/10/11 | 0.000084 | 65 |
| L hybrid after | **5/0/0** | **5/0/0** | **38/7/5** | 0.000063 | 55 |
| M rules strategy before / after | 0/5/0 → 5/0/0 | 0/5/0 → 5/0/0 | 25/20/5 → 35/10/5 | 0.000057 (same) | 50 (same) |
| L rules strategy before / after | 0/5/0 → 5/0/0 | 0/5/0 → 5/0/0 | 25/20/5 → 35/10/5 | 0.000056 (same) | 50 (same) |

**Regression gate.** After every change, for hybrid and rules on M and L (plain and `--dream rules`) the grades of current, rumour, conflict, list, never, free, procedure and gift are identical to the before runs (checked per question), and `never` stays 5/5. Nothing got worse. Answer *texts* changed on purpose for conflict, never, free, current and gift (follow-ups below); `record["values"]` did not. Rumour (0/5) and conflict (0/5 correct) are not touched by this stream.

**Follow-ups** (one commit each, M and L re-run each time)
- MQ-4: the steps route names a missing step instead of answering with the gap.
- UX-1: a conflict answer names each competing value with speaker, date and message (withheld for a sensitive slot out of focus).
- MQ-7: a one-value slot with a different known value answers "No, <value> (uN)"; several-value slots stay unknown.
- UX-2: distinct unknown texts (derived slot, value not among the known ones, unsupported question, no steps).
- UX-3: readable slot names in answer texts ("Alice's home: baden"), values unchanged.
- RO-4: an interpreted "I", "my", "me" is the speaker `me` before routing.

**Tests.** 65 route tests (`tests/test_dreamrag_routes.py`, 2 skipped) and 14 bench tests (`tests/test_dreamrag_bench.py`) pass here. The first 38 route tests were written from the plan by a separate subagent that had not read the implementation; five more came from a read-only review, nine from the Gemini implementation audit, the rest with each follow-up. The diff was reviewed by fresh read-only subagents.

**Reproduce.** The exact commands are in `evaluation/dreamrag/runs/before/stream2/COMMANDS.md` and `runs/after/stream2/COMMANDS.md`. On Windows set `PYTHONUTF8=1` (otherwise a recorded prompt hash of a search question misses) and pass the absolute `--binary c:/.../.venv/bin/framex.exe`; `bench.py report` needs explicit file paths, no globs. Tests: `PYTHONUTF8=1 .venv/Scripts/python.exe tests/test_dreamrag_routes.py`.

**Known limitations**
- `tests/test_dreamrag.py` was **not run** (it imports `fcntl`; Windows, no WSL). Run it and `scripts/verify-agents.sh` on Linux/macOS before the final merge. `tests/test_dreamrag_bench.py` needs a runner that patches the `.venv/bin/framex` path on Windows.
- For Stream 4 when merging: `answer()` got a one-argument change (`sensitive=set(stored.get("sensitive", []))` passed to `answer_question`); it is the only change inside a Stream 4 function.
- Count and history read raw memories: a junk place value from a noisy extractor can become "the previous city"; weaker extractors under-count. Rumours stay out of history only while the person has an own statement (the `_is_evidence` hook is for Stream 1).
- The deltas use the original `grade.py`, which is lenient (for example the gold word anywhere in the answer text); the new answers return exactly one value, so they do not depend on that.
- The agent SQLite path was not run. Findings of the last read-only review will be added to `audit_reports/stream2-handoff.md`.

**Coding agent:** Claude Code (Sonnet 5.5) with subagents; audits: Gemini (Antigravity), read-only.

## License

MIT, see [LICENSE](LICENSE).
