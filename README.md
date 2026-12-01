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

## Part B: Stream 2 (EgoLev)

**What changed and why.** Questions of kind `count` ("How many times has Carol said she likes baking?") and `history` ("Where did Alice live before Lucerne?") used to fall through to search, where 8 MMR-diversified lines hide exactly the repeats and the earlier values; both are now answered by FrameX plus Python from the stored statements (live and dream-archived), with no answer-model call, a proof and citations. Only the interpretation call remains.

**Files changed.** `src/framex_agents/policies/dreamrag-route.fx` (routes `count` and `history`, same gate as `exact`: a known person and a known slot; outcomes from `dr#recallStatus`, nothing found is `unknown` in every mode), `src/framex_agents/dreamrag_pipeline.py` (`_statements`, `_count`, `_history`, dispatch; `answer_question(sensitive=...)`, passed from `answer()`), tests: new `tests/test_dreamrag_routes.py`, deliberately updated `tests/test_dreamrag_bench.py` (history no longer routes to search; `rules` answers count/previous; `ReplayTests`), `.gitignore` (`*.key`, `*.pem`, needed by `push.py`). Plan and handoff: `audit_reports/stream2-plan.md`, `audit_reports/stream2-handoff.md`.

**Results** (offline replay, gpt-6-luna, gold extraction, original `grade.py`; correct / abstained / wrong; before = `evaluation/dreamrag/runs/before/stream2/`, after = `runs/after/stream2/`, commands in `COMMANDS.md` there; L needs `--max-matches 2000000`, 1,500,000 fails):

| Run (hybrid) | previous | count | total before | total after | USD/question | model calls |
|---|---|---|---|---|---|---|
| M plain | 1/3/1 -> 5/0/0 | 0/0/5 -> 5/0/0 | 31/8/11 | **40/5/5** | 0.000085 -> 0.000064 | 65 -> 55 |
| M `--dream rules` | 1/3/1 -> 5/0/0 | 0/0/5 -> 5/0/0 | 31/8/11 | **40/5/5** | 0.000085 -> 0.000064 | 65 -> 55 |
| L plain | 1/3/1 -> 5/0/0 | 0/0/5 -> 5/0/0 | 29/10/11 | **38/7/5** | 0.000084 -> 0.000063 | 65 -> 55 |
| L `--dream rules` | 1/3/1 -> 5/0/0 | 0/0/5 -> 5/0/0 | 29/10/11 | **38/7/5** | 0.000084 -> 0.000063 | 65 -> 55 |

The `rules` strategy (reported separately) goes from 25/20/5 to 35/10/5 on M and on L (plain and `--dream rules`), same cost (it already paid one interpretation call per question). Per count/previous question on M hybrid the cost falls from 0.000152 / 0.000187 to 0.000061 / 0.000067 USD.

**Regressions.** None found. Regression gate: for hybrid on M and L, plain and `--dream rules`, the grades **and answers** of current, rumour, conflict, list, never, free, procedure and gift are identical to the before runs (checked per question); the before runs are identical to the bundled runs. Rumour (0/5) and conflict (0/5 correct) are not touched by this stream (Stream 1).

**Follow-ups (one commit each; after every one the M and L hybrid/rules runs, plain and `--dream rules`, were re-run and the gate held: grades identical on all ten types, `never` 5/5, so the table above is unchanged).**

| Follow-up | What changed | Visible in the runs |
|---|---|---|
| MQ-4 | the steps route names a missing step ("step 2 is missing") instead of answering with the gap | nothing (the datasets have no gaps); unit tests |
| UX-1 | the exact route's conflict answer names each value with speaker, date and message (withheld for a sensitive slot out of focus) | `conflict` answer texts (still abstained) |
| MQ-7 | a one-value slot with a different known value answers "No, <value> (uN)"; several-value slots stay unknown | nothing (no benchmark question asks it); unit tests |
| UX-2 | distinct unknown texts: never said (plain text), asked value not among the known ones, derived slot, unsupported question, procedure without steps | `never` and `free` answer texts (grades unchanged, `never` 5/5) |
| UX-3 | readable slot names in answer texts ("Alice's home: baden"), values unchanged | `current`/`gift` answer texts; `record["values"]` identical (checked) |
| RO-4 | an interpreted person I/my/me/ich is `me` before routing | nothing (the datasets have no `me`); unit tests |

`tests/test_dreamrag.py` line 777 was edited by hand to the new exact-answer text and **has not been run** (Windows, `fcntl`); run it, and `scripts/verify-agents.sh`, on Linux/macOS before the final merge.

**For Stream 4 (merge note).** `answer()` in `src/framex_agents/dreamrag_pipeline.py` got a one-argument change: `sensitive=set(stored.get("sensitive", []))` is passed to `answer_question`, so count and history withhold a sensitive slot of a person who is not in focus. Expect it when merging; it is the only change inside a Stream 4 function. History is routed for one-value slots only (multi-valued questions still go to search).

**Notes.** The deltas use the original `grade.py`, which is lenient (for example the gold word anywhere in the answer text counts); the new answers return exactly one value and one city, so they do not depend on that leniency. Windows: set `PYTHONUTF8=1` (otherwise a recorded prompt hash of a search question no longer matches) and pass an absolute `--binary .../framex.exe`. Coding agent: Claude Code (Sonnet 5.5); the route tests were written from the plan by a separate Claude Code subagent, and the diff was reviewed by another fresh read-only subagent (its findings are fixed or documented in `audit_reports/stream2-handoff.md`).

## License

MIT, see [LICENSE](LICENSE).
