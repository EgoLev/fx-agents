# Development: tests and extending the agent

## Setup

```sh
uv sync                          # .venv with the FrameX client and framex_agents (editable, from src/)
sh scripts/install-engine.sh     # builds the FrameX engine of the pinned commit into .venv/bin/framex
```

`uv sync` installs `framex_agents` editable, so `bin/framex-agents`, the tests and the examples
always use the code in `src/`. The FrameX client and engine come from
<https://gitlab.com/ds-unisg/framex-core> at the `rev` in `pyproject.toml`; the install script
builds the engine from the same commit. To move to a newer FrameX release, change the `rev`,
rerun both commands and run the tests.

## Tests

Every test file is a standalone script; they run offline with scripted model replies and the
real FrameX engine, so they need no key and cost nothing.

```sh
sh scripts/verify-agents.sh                    # all tests (takes a while)
uv run python tests/test_dreamrag.py            # one file
uv run python tests/test_service.py ServiceTests.test_real_http_idempotence_and_status   # one test
```

The browser test drives a real Chromium through the interface. It needs Node and Playwright:

```sh
npm install playwright && npx playwright install chromium
node tests/test_browser.cjs                    # or PLAYWRIGHT_MODULE=/path/to/playwright node …
```

| Folder | Content |
|---|---|
| `tests/test_*.py` | One file per feature, for example `test_assistant.py` (the loop), `test_service.py`, `test_dreamrag.py`, `test_commands*.py` |
| `tests/fixtures/` | Recorded test data: tasks of earlier versions (`assistant-v*.json`), analysis datasets, `research.fx` |
| `tests/helpers/` | Fake servers the tests start: MCP, web pages, an HTTP receiver, the browser test's service |

## Extending the agent

**A new tool for the agent** (an action like `read` or `search`):
1. Describe the action in `src/framex_agents/catalog.py`: its shape for the model, input and
   output checks, and its capability, effect and scope.
2. Implement the host side, so the action actually runs and returns a receipt.
3. Teach the rules when it is allowed. Either extend `policies/assistant.fx`, or add a
   fragment that is loaded only for tasks using the feature.
4. Test it with a scripted model reply, the way `tests/test_assistant.py` and the feature
   tests do.

**An external program** usually does not need a new action. Register it as a command with a
JSON descriptor ([tools](tools.md#commands)).

**Guidance** for a kind of task is a skill: `skill.json` plus `GUIDE.md` ([tools](tools.md#skills)).

**Business rules** that should be adjustable without code belong in a rule file read by a
command ([rules](rules.md#your-own-rule-files)).

**A new memory slot or derived fact** belongs in a DreamRAG profile and its rules
([memory](memory.md)).

**The browser interface** is plain HTML, CSS and JavaScript in `src/framex_agents/static/`,
with no build step. The service reads these files at start, so restart it after a change.
Visible text is German source text; `i18n.js` holds the English wording and `L(text)` looks it
up. Add an entry for every new text.

### Things to keep in mind

- **Fingerprints.** A task records the hashes of the rule source, runtime code and engine, so a
  change to `src/` or `policies/` means unfinished tasks cannot resume. Finished tasks stay
  readable.
- **Legacy names.** The project was once called Praxis. Internal identifiers keep that name
  (`_praxis_*` actions, `praxis-*` protocol versions, `PRAXIS_*` variables), because recorded
  tasks and fixtures depend on them. `FRAMEX_AGENTS_*` variables work next to `PRAXIS_*`.
- **Keys.** Keys come from the environment only. Never write one into code, a fixture or a test.

## Evaluation

[`evaluation/`](../evaluation/README.md) compares the hybrid agent with a plain tool-using LLM
agent on the same tasks. `evaluation/tau2/` runs FrameX rules as a gate on τ²-bench 2.0.

## Where this repository comes from

FrameX-Agents started as the `agents/` part of the FrameX development repository (FrameX commit
`1ec292a9`, November 2026) and is developed independently since. The FrameX core (engine and
Python client) is not part of this repository; it is the public framex-core release, pinned to
one commit. Parts that only served the original setup (a server deployment, demos, the login system and the old
`praxis` command alias) were removed.
