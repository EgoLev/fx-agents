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

## Part B · Stream 3: "Don't trust, verify": input gates for facts

**Owner:** Lucrezia · **Developed on branch:** [`lucrezia.volpato`](https://github.com/EgoLev/fx-agents/tree/lucrezia.volpato) · **Categories:** 1 Memory quality, 2 Trust & explainability, 3 Robustness

### The problem

The only check before a proposed fact reached the rules was `quote in text`: the quote had to appear in the
message, but the value did not have to appear in the quote, and hedges and negations passed. With the Llama-3.1-8B
extractor on M, 31 of the 33 trap messages («I might move to Vevey next year», «I can't stand cilantro») produced
proposals and **23 became memories**. Quotes such as `I` or `Alice` were enough for any value («I can't stand
cilantro» → `likes cilantro`, quote `I can`). An empty subject quietly became the speaker.

### What we changed

| Feature | Where | What it does |
|---|---|---|
| **Value in quote** | `src/framex_agents/dreamrag.py` | `value_in_quote`: the value must appear in its quote, case- and accent-folded («zurich» matches «Zürich»). Dates match their spoken form (`2026-08-06` in «6 August», `11-23` in «23. November»). A note in parentheses is ignored, and link slots (a value naming a thing) are exempt. Stated to the rules as `dr#valueInQuote`, next to `dr#quoteFound`. |
| **Hedge and negation cues** | `src/framex_agents/dreamrag.py` | One short list, `HEDGE_CUES`: might, maybe, perhaps, one day, don't, do not, can't stand, cannot stand, never, no longer, heard. It is checked on the sentence that holds the quote, because a quote can cut the hedge off («live in Zug» from «Maybe one day I'll live in Zug.»). Stated as `dr#hedgedOrNegated`. |
| **Accept rule** | `src/framex_agents/policies/dreamrag.fx` | A proposal becomes a memory only with `dr#valueInQuote`, without `dr#hedgedOrNegated` and with a named person. Three new visible rejection reasons: «value not in the quote», «hedged or negated: the message does not state the fact», «no subject: the proposal names no person». Only the accept rule changed (plus two `closed slot` declarations); supersede and conflict are untouched. |
| **No default subject** | `src/framex_agents/dreamrag_pipeline.py` | An extracted row without a subject is refused instead of being attributed to the speaker. |
| **Trap audit** | `evaluation/dreamrag/stream3_traps.py` | Counts the proposals from trap messages (tag `trap`) that become `dr#Memory`, with the rejection reasons of the rest. |
| **Tests** | `tests/test_dreamrag.py`, `tests/test_dreamrag_bench.py`, `tests/fixtures/dreamrag/dreamrag-test.fx` | 6 new offline tests (value not in quote, «I might move to Bern», «I can't stand cilantro», a plain statement still accepted, empty subject, helpers). Tests that asserted the old behaviour were changed on purpose: two lists of rejection reasons gain «value not in the quote», text import now rejects the inferred label «Partnerin», and hand-written proposals state `dr#valueInQuote`. |

### Results (offline replay plus live `gpt-6-luna` for calls not yet recorded, run on macOS)

| Run (M · hybrid) | Before (correct / abstained / wrong) | After | Trap memories accepted |
|---|---|---|---|
| gold extraction | 31 / 8 / 11 | **36 / 5 / 9** | 0 → 0 (no trap proposals) |
| Llama-3.1-8B extraction | 23 / 10 / 17 | 21 / 12 / 17 | **23 → 0** |
| noisy extraction | 23 / 10 / 17 | **26 / 8 / 16** | **4 → 0** |

- On gold, current, list, never, procedure and gift stay 5/5. Rumour 0/5 → 2/5 and conflict 0/5 → 3/5, because
  «I heard X moved to Y» is no longer stated as a fact.
- **Regression:** Llama gift 5/0/0 → 0/5/0. Llama cuts quotes at the apostrophe («Alice's birthday is on 1 August»
  → quote `Alice`) and invents birthdays (`2026-01-01`, quote `I`), so those birthdays are now rejected. The old
  correct gift answers rested on facts nobody could check. One Llama current question went from abstained to wrong.
- The gate changes the memory lines a search answer sees, so 12 answer calls were new. They were made live once
  (`--max-usd 0.50`, `--only` the affected types; 5,405 input and 1,005 output tokens, ≈ $0.0010) and recorded.
  Every number above is from a full offline replay of all 50 questions. Run files are in `runs-stream3/before`,
  `runs-stream3/after` and `runs-stream3/after-LIVE`.
- `bench.py explain --dataset M --extraction llm --extractor meta-llama/llama-3.1-8b-instruct 'u142_1[dr#rejected -> ?R]'`
  traces «I might move to Vevey next year.» to `dr#hedgedOrNegated`.

### Known limits

- The cue list matches the dataset's trap templates. «I hate olives» or «I'm thinking about moving» still pass.
- The value check is a substring check without word boundaries («art» matches «party»).
- A cue anywhere in the quote's sentence rejects every fact in that sentence («I don't work at UBS anymore, I work at SBB»).
- Only DreamRAG facts are gated. The key/value memory, episodes and procedure steps are not.
- `ReplayTests.test_bundled_runs_replay_to_their_recorded_numbers` fails: the bundled S runs record pre-gate grades.
- Overlap with Stream 1: both change how hearsay counts. The numbers with both streams merged are not measured yet.

### Reproduce

macOS or Linux. After `uv sync` and `sh scripts/install-engine.sh` (on macOS with the 27 SDK:
`SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk sh scripts/install-engine.sh`):

```sh
git show ec0168a:src/framex_agents/policies/dreamrag.fx > /tmp/dreamrag-original.fx   # the rules before Stream 3
B="uv run python evaluation/dreamrag/bench.py run --dataset M --strategy hybrid"
$B --memory /tmp/dreamrag-original.fx --out /tmp/before                                       # 31/8/11
$B --out runs-stream3/after                                                                   # 36/5/9, offline
$B --extraction llm --extractor meta-llama/llama-3.1-8b-instruct --out runs-stream3/after     # 21/12/17
$B --extraction noisy --out runs-stream3/after                                                # 26/8/16
uv run python evaluation/dreamrag/stream3_traps.py --dataset M     # trap memories accepted
uv run python tests/test_dreamrag.py && uv run python tests/test_dreamrag_bench.py
```

For live calls on macOS, uv's Python needs `SSL_CERT_FILE=/etc/ssl/cert.pem` (otherwise `CERTIFICATE_VERIFY_FAILED`).

### Coding agents and models used

- **Coding agent:** Claude Code (Claude Opus 5.5) for the code reading, the gate, the tests, the before/after runs
  and this section. Every number above comes from a run we made, not from the agent's estimate.
- **Model inside the system:** only `openai/gpt-6-luna` (our team key) for live runs. The Llama extraction is the
  organisers' recording, which replays offline.

## Part B · Stream 4: "Forget means forget": privacy and control

**Owner:** Wee Siang · **Developed on branch:** [`stream4-privacy`](https://github.com/EgoLev/fx-agents/tree/stream4-privacy) · **Categories:** 5 Privacy & control, 2 Trust & explainability, 6 UX / UI

### The problem (Part A findings PR-1 to PR-6, RO-3)

Forgetting only marked a message inactive. Its text, quotes and embedding stayed in SQLite, `journal.fx`,
`report.md` and the vector table (confirmed live), and it needed an internal `source_<id>`: the `u1` an answer cites
was refused with «unknown memory source». Withdrawn requests could still reach the model through session search
and conversation history. The forget request itself («Forget that my therapist is Dr Meier») stayed searchable.
Sensitive messages were hidden only while the person had a *current* sensitive value. Our audit showed that
forgetting one sensitive fact exposed another, a rejected one. `/forget` and `/reset` skipped the write-permission check.

### What we changed

| Feature | Where | What it does |
|---|---|---|
| **Forget by what the user sees** (PR-4) | `memory.py` | `forget` accepts `u3` (as answers cite it), `claim_…` or `source_…`. `--dry-run` lists the facts, steps and episodes that would go with it (PR-8). |
| **Purge** (PR-2) | `memory.py`, `service.py`, `static/memory.js` | `--purge` / «Delete permanently» / Start over with purge: text, quotes and values become `[purged DATE: sha256 …]`, the embedding is deleted, view snapshots and change payloads are redacted, the mirrors are rewritten and the database is `VACUUM`ed. Ids, `uN`, speaker and date stay, so numbering and the journal order are unchanged. A value another live message holds is kept. It returns a receipt that also names what the memory doesn't own (agent task transcripts). Soft forget stays the default. |
| **No re-reading forgotten text** (PR-3) | `session_retrieval.py`, `conversation_context.py`, `memory_actions.py` | Withdrawn requests are redacted in session search and conversation history. The agent's forget also withdraws its own forget request. |
| **Sensitive sources** (PR-1) | `dreamrag.py`, `dreamrag_pipeline.py` (`answer()` hidden set only) | Messages of *every* sensitive proposal (current, outdated, in conflict, rejected) are withheld for people the request doesn't name. A first name two people share («Anna») names neither. |
| **Permissions** (PR-5) | `service.py` | `/forget` and `/reset` need `allow_memory_write`. |
| **Scoped archive reset** (PR-6) | `memory.py` | A forget resets only the dream archive of the same person and slot, not the whole archive. |
| **Settings kept** (RO-3) | `memory.py`, `memory_rules.py` | `fallback`, `embedder`, `forgetting_days` and `procedures` survive init and rule edits. |
| **Tests and audit** | `tests/test_privacy.py`, `reports/live/privacy_audit.py` | 10 new tests. One assertion in `test_dreamrag.py` was changed on purpose (forget no longer wipes the whole archive). |

### Results (privacy audit: the real pipeline with a scripted model, offline, no key)

| Check | Before | After: forget | After: `--purge` |
|---|---|---|---|
| Forget by the `u1` an answer cites | ❌ refused | ✅ | ✅ |
| Places still holding a forgotten sentence (all SQLite columns, raw db + WAL, mirror files) | 6 | 6 (audit kept, by design) | **0** |
| Embeddings of forgotten messages | 2 | 2 | **0** |
| Rejected sensitive statement sent to the model for an unnamed person, after forgetting | ❌ sent | ✅ withheld | ✅ withheld |
| M · hybrid benchmark | 31 / 8 / 11 | 31 / 8 / 11 | 31 / 8 / 11 (privacy changes no answer) |

### Known limits and hand-offs

- Purge doesn't delete the agent's own task transcripts (`tasks`, `events`, `calls`). The receipt names them.
- A message with sensitive text but **no** extracted proposal isn't recognised as sensitive.
- Part A's «sensitive slot unreachable via ask» (SA 5.9) was a misdiagnosis: focus works. `_exact()` treats an
  interpreted value («surgery planned») as an exact yes/no match. Handed to Stream 2.
- Stream 4 also edits `dreamrag.py` and `dreamrag_pipeline.py` (different functions from Stream 1), so merge after Stream 1.

### Reproduce

```sh
git checkout stream4-privacy        # after uv sync and sh scripts/install-engine.sh
uv run python reports/live/privacy_audit.py --out /tmp/after.json --purge   # 0 residual, vectors 0
uv run python tests/test_privacy.py
bin/framex-agents memory forget PROFILE u3 --reason "..." --dry-run | --purge
```

Full write-up: [`reports/stream4-privacy.md`](https://github.com/EgoLev/fx-agents/blob/stream4-privacy/reports/stream4-privacy.md).
Full suite: 48 of 62 files plus `test_rule_editor`, `test_schedules` and `test_service` pass. The run was stopped
before the last 11 files (none of them touch memory), so run `sh scripts/verify-agents.sh` before merging.

### Coding agents and models used

- **Coding agent:** Claude Code (Claude Opus 5.5) for the plan, the code, the tests, the privacy audit and this section.
  Every number comes from a run we made.
- **Model inside the system:** the audit and tests use a scripted model (no key). Earlier live checks used only
  `openai/gpt-6-luna`.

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
