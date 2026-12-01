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

## Part B · Stream 1: "Who may change a fact": own statement beats hearsay

**Owner:** Ethan · **Developed on branch:** `Ethan` · **Categories:** 1 Memory quality, 2 Trust & explainability, 3 Robustness, 4 Privacy & control

### The problem (Part A finding MQ-1)

When Alice says «I moved to Bern» and Bob later says «Alice lives in Basel now», the memory answered **Basel**. A
same-day report by someone else turned Alice's own statement into a «please clarify». The rules for
superseding and conflicts in `policies/dreamrag.fx` compared only dates and never asked *who* said it. In the
benchmark every rumour question was wrong (0/5) and every conflict question abstained (0/5), with every model and
strategy. Anyone could overwrite what a person had said about themselves, including through an injected sentence.

### What we changed

| Feature | Where | What it does |
|---|---|---|
| **Speaker authority** | `src/framex_agents/policies/dreamrag.fx` | `dr#selfSaid`: a memory the person stated about themselves (speaker = subject). Hearsay never supersedes or ties with it, whatever its date (`dr#overruledBy` names the overruling statement). A later own statement still replaces everything earlier. Hearsay still replaces older hearsay and still counts while the person has said nothing. A same-day conflict needs equal authority (two own statements, or two hearsay reports). |
| **Correct explanation** | `src/framex_agents/dreamrag.py` | The memory panel, `report.md` and the dream archive now say «accepted, overruled by alice's own statement (u3)» instead of the false «replaced by a later utterance». |
| **Speaker case folding** | `src/framex_agents/dreamrag_pipeline.py` | A speaker typed as «Alice» is the person `alice`, so their own statement is recognised (it was refused before). |
| **Date validation (RO-5)** | `src/framex_agents/dreamrag_pipeline.py` | Dates decide what supersedes what, so impossible dates (`2026-02-30`, `2026-13-45`) and future dates (`2099-01-01`) are refused before anything is journaled. |
| **Tests** | `tests/test_dreamrag.py`, `tests/test_dreamrag_bench.py` | 11 new tests for authority and the edge cases. Two tests that asserted the old behaviour were changed on purpose, and the replay test now expects rumour and conflict to be correct for the rule strategies. |
| **Run viewer** | `evaluation/dreamrag/web/explore.html` | Runs named `*_stream1-before/after.json` are labelled, so they can be compared side by side. |

### Results (offline replay plus live `gpt-6-luna` for calls not yet recorded, run on Linux)

| Run | Before (correct / abstained / wrong) | After |
|---|---|---|
| S · hybrid | 13 / 3 / 4 | **17 / 1 / 2** |
| M · hybrid | 31 / 8 / 11 | **40 / 4 / 6** |
| L · hybrid | 29 / 10 / 11 | **39 / 5 / 6** |
| M · rules only | 25 / 20 / 5 | **34 / 16 / 0**: the rules never answer wrongly |

- Rumour 0/5 → 5/5 and conflict 0/5 → 5/5 on M and L. Every other question type keeps its grades, except the one gift question below.
- **One regression, on purpose:** the gift question for Fatima on M. Fatima said «My birthday is on 19 February»,
  and later Paula said «10 December». The generator treats the later hearsay as true for birthdays, but as false
  for where people live. Our rule treats both the same way: the person's own word wins.
- Cost per question is unchanged (≈ $0.00008, hybrid). The 10 newly recorded live calls cost ≈ $0.0009.
- In the agent UI (live): Alice «I moved to Bern.» (11 Sep), Bob «Alice lives in Basel now.» (14 Sep) →
  «Where does Alice live?» → **bern** (exact route, source: Alice's message), with Bob's claim marked overruled.
  When the person has said nothing, Bob's report still counts.

### Known limits

- An own statement wins over newer hearsay forever: if Alice said «Bern» years ago, a recent «she moved» is ignored
  until Alice says so herself. A next step would be to flag such a fact as *contested* in the answer.
- «Alice told me she moved to Basel» is hearsay too (speaker ≠ subject), and a professional's `assessment` doesn't
  outrank the person yet.
- Only one-value slots (`livesIn`, `birthday`, …) use authority. Hearsay still adds to many-value slots such as `likes`.

### Reproduce

Linux, WSL or macOS (the agent needs `fcntl`). After `uv sync` and `sh scripts/install-engine.sh`:

```sh
git show ec0168a:src/framex_agents/policies/dreamrag.fx > /tmp/dreamrag-original.fx   # the rules before Stream 1
B="uv run python evaluation/dreamrag/bench.py run --model openai/gpt-6-luna"
$B --dataset M --strategy hybrid --memory /tmp/dreamrag-original.fx --out /tmp/before   # 31/8/11
$B --dataset M --strategy hybrid --out /tmp/after                                       # 40/4/6, offline
$B --dataset L --strategy hybrid --max-matches 50000000 --out /tmp/after                # 39/5/6
$B --dataset M --strategy rules --out /tmp/after                                        # 34/16/0
uv run python tests/test_dreamrag.py && uv run python tests/test_dreamrag_bench.py
uv run python evaluation/dreamrag/explore.py   # compare the *_stream1-before / -after runs
```

The after runs replay offline, because their new calls are recorded in `evaluation/dreamrag/recorded/calls/`.

### Coding agents and models used

- **Coding agent:** Claude Code (Claude Opus 5.5) for the analysis of the bundled runs, the rule change, the tests,
  the before/after runs and this section. Every number above comes from a run we made, not from the agent's estimate.
- **Model inside the system:** only `openai/gpt-6-luna` (our team key) for live runs. The Llama and Sonnet runs in
  `evaluation/dreamrag/runs/` are the organisers' recordings, which replay offline.
- **Windows note:** run the benchmark on Linux, WSL or Docker. On Windows, Python reads files as cp1252, which garbles
  non-ASCII prompts («Zürich»), so recorded calls don't match, and the agent itself doesn't start.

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

## License

MIT, see [LICENSE](LICENSE).
