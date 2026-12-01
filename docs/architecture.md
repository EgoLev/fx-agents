# Architecture: how the agent loop works

FrameX-Agents is a **hybrid agent**: a language model proposes the next step, FrameX rules
decide whether it is allowed and when the task is done, and the Python host carries out
only what the rules admitted. Every proposal, decision and effect is written to a journal,
so a task can be inspected, explained and replayed.

```
 request ─► task (journal) ─► ┌──────────────────────────────────────────────┐
                              │ 1. model proposes   (provider adapter)        │
                              │ 2. FrameX decides   (policies/*.fx)           │
                              │ 3. host executes    (tool adapters, sandbox)  │
                              │ 4. result recorded  (journal) ─► next context │
                              └──────────────────────────────────────────────┘
                                         │ finish proposed
                                         ▼
                              audit by the rules ─► status (completed, blocked, …)
```

## The parts

| Part | Where | What it does |
|---|---|---|
| CLI, journal, task loop | `runtime.py` | Creates tasks, runs `framex agent`, records intents and replies in SQLite, replays and resolves |
| Assistant | `assistant.py` | Builds a task from a request: grants, completion contract, prompt, tool catalogue |
| Action catalogue | `catalog.py` | One description per action: shape for the model, input/output checks, capability, effect and scope facts for the rules |
| Model adapters | `providers.py`, `responses.py`, `openrouter.py`, `chatgpt.py`, `dialogue.py`, `tool_dialogue.py` | Talk to OpenAI Responses, OpenRouter, Ollama or a ChatGPT plan; turn replies into proposals |
| Model context | `context.py`, `conversation_context.py` | What the model sees each step: request, conversation, tool results, rule feedback |
| Rules | `policies/*.fx` | The decisions: what is allowed, when to continue, whether completion holds, when to stop ([rules](rules.md)) |
| Tools | `commands.py`, `command_runner.py`, `processes.py`, `research.py`, `search.py`, `citations.py`, `mcp*.py`, `skills.py`, `editing.py`, `retrieval.py` | Adapters that execute admitted actions and return receipts ([tools](tools.md)) |
| Memory | `memory.py`, `dreamrag.py`, `dreamrag_pipeline.py`, `dreamrag_retrieval.py`, `memory_actions.py`, `memory_rules.py` | Key/value memory and DreamRAG as in the system overview: remember (extraction, quote check, journal, rules, embeddings), answer (interpretation, router, routes, trace), dream ([memory](memory.md)) |
| Service and browser | `service.py`, `service_http.py`, `web.py`, `static/`, `schedules.py`, `delivery.py` | The local HTTP service, the web interface, schedules and the inbox ([service](service.md)) |

The FrameX engine itself (`framex`, Rust) and its Python client come from the public
framex-core release; see the [README](../README.md#setup).

## One task, step by step

1. **Request.** `bin/framex-agents ask "…"` or a message from the browser becomes a task.
   The task freezes its grants (for example `--allow-write`), the model configuration, the
   rule source and the engine fingerprint.
2. **Completion contract.** The model's first answer declares what "done" means:
   - `answer`: a reply to the user;
   - `files`: up to eight required output files;
   - `memory`: the memory keys to remember.
3. **Proposals.** Each further model answer proposes one action: list, read, create, edit,
   search, fetch a page, run a registered command, use a skill, remember, answer, ask a
   question or report a blocker.
4. **Decision.** FrameX evaluates the proposal against the task's grants and the rules.
   It either admits it, or returns feedback the model sees in its next context.
5. **Execution.** The host runs an admitted action. The intent is committed to the journal
   *before* dispatch and the reply *before* it is acknowledged.
6. **Finish.** A finish proposal triggers an audit. For a `files` contract every declared
   file must have been written in this task and still match its recorded hash. For a
   `memory` contract the rules must have accepted a claim for every declared key.
7. **Status.** The rules derive the final status:

| Status | Meaning |
|---|---|
| `completed` | The completion contract passed. It does not certify that the answer is true |
| `awaiting_user` | The agent asked a question; the next message answers it in the same conversation |
| `blocked` | The agent reported a blocker, or the rules refused to continue |
| `budget_exhausted`, `token_budget_exhausted`, `cost_budget_exhausted` | A step, token or cost limit was reached |
| `usage_unknown`, `cost_unknown` | The provider did not report usage, so a limit cannot be checked (unknown is never zero) |
| `repair_stalled` | The same error or failed audit repeated, so the rules stopped repairs |

A follow-up message creates a new task in the same conversation. It sees the earlier turns
(bounded to 48 KiB) but does **not** inherit write or memory permissions; they are granted
again per request.

## What the model sees

Each step the model receives:
- the original request and the bounded conversation;
- the accepted contract and the granted actions (derived by the rules);
- the actual tool results, labelled with their source;
- rule feedback, for example why a proposal was refused or an audit failed.

Raw provider envelopes and earlier proposal bodies stay in the journal and are not sent
again. The exact prepared context and its hash are recorded before each provider call. The
context has a hard bound of 512 KiB; an oversized context stops the task instead of
silently dropping information.

## Limits per task

| Limit | Default | Notes |
|---|---|---|
| Steps (`--steps`) | 12 (3–32) | The last two are a reserve: they may only finish, ask or report a blocker |
| Time (`--timeout`) | 180 s (service: up to 3600 s) | Bounds the native process group |
| Tokens (`--token-limit`) | none | Checked after each response, so one call can exceed it |
| Cost (`--cost-budget` with `--prices`) | none | Prices per model are pinned to the task; `--cost-request-bytes` also checks before each call |

## Journal, replay and recovery

The journal (`state.sqlite`) holds every task, event, model call and tool call. Because
intents are written before dispatch and replies before acknowledgement:

- **Restart** recomputes the task in the engine with the recorded replies; nothing that
  already happened is executed twice.
- **Uncertain calls.** An action that was dispatched but never answered (crash, timeout)
  stays an intent without reply. It is never retried automatically. Inspect what really
  happened, then record it:

```sh
bin/framex-agents resolve TASK_ID CALL_NAME \
  --reply observed.json --reason "Checked the workspace"
```

- **Fingerprints.** A task records the hashes of its rule source, runtime code and engine.
  If they change, an unfinished task cannot resume; finished tasks stay readable.

Inspect any task with `bin/framex-agents show TASK_ID`, or open it in the browser.

## Trust boundary

- Model output cannot introduce rules, tools, imports or shell commands.
- Paths are checked against the workspace, including escaping symlinks. It is not a
  sandbox against other processes swapping directories during access.
- Registered commands run in an OS sandbox ([tools](tools.md#commands)).
- The service listens on 127.0.0.1 only and has no sign-in ([service](service.md)).
- Hashes are fingerprints, not signatures. The journal contains requests and model
  responses; treat it as private data.
