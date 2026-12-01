# Configuration: models, keys and permissions

## Model and key (`.env`)

Copy the template and put in your key:

```sh
cp .env.example .env
```

`bin/startagent.sh` reads `.env` by itself. A variable already set in the shell wins, so one
start can override a value: `FRAMEX_MODEL=gpt-6-luna sh bin/startagent.sh`. The command-line
client `bin/framex-agents` does not read `.env`; load it first with `set -a; . ./.env; set +a`.

| Variable | Example | Meaning |
|---|---|---|
| `OPENAI_API_KEY` | `sk-…` | The key. Its variable *name* is stored in a task, never the key |
| `FRAMEX_MODEL_PROVIDER` | `openai` | `openai` (any OpenAI-compatible API) or `ollama` |
| `FRAMEX_MODEL_ENDPOINT` | `https://api.openai.com/v1/responses` | API endpoint |
| `FRAMEX_MODEL` | `gpt-6-astra` | Model id |
| `FRAMEX_MODEL_KEY_ENV` | `OPENAI_API_KEY` | Name of the variable that holds the key |
| `FRAMEX_MODEL_EFFORT` | `medium` | Reasoning effort; required for the Responses API |
| `PRAXIS_MODEL_ADAPTER` | `praxis-openai-responses-1` | How proposals are requested (table below) |
| `PRAXIS_MODEL_TIMEOUT` | `120` | Seconds per model call |
| `PRAXIS_MODEL_OUTPUT_TOKENS` | `8192` | Output token cap per call |
| `BRAVE_SEARCH_API_KEY` | | Optional: enables web search |

The model configuration is frozen into each task when it is created; changing `.env` later
does not change an existing task. `.env.example` also lists the FrameX core options for `_llm`
requests in your own rule programs.

### Adapters

| `PRAXIS_MODEL_ADAPTER` | Provider | Notes |
|---|---|---|
| `praxis-openai-responses-1` | OpenAI Responses API | Default of `.env.example` and of `--profile reference` |
| `praxis-openrouter-tools-1` | OpenRouter Chat Completions | `FRAMEX_MODEL_ENDPOINT=https://openrouter.ai/api/v1/chat/completions`, key `OPENROUTER_API_KEY`, models like `openai/gpt-6-sol` |
| `praxis-json-2` | Ollama | Local models, schema-guided JSON; `FRAMEX_MODEL_ENDPOINT=http://127.0.0.1:11434` |
| `praxis-ollama-tools-1`, `praxis-ollama-tools-2` | Ollama | Native tool calls (opt-in) |
| `praxis-chatgpt-responses-1` | ChatGPT plan | Uses the Codex CLI sign-in (`codex login`); selected per request with a model named `chatgpt/MODEL` |

Without `.env` you can use the built-in reference profile, which reads only `OPENAI_API_KEY`:

```sh
bin/framex-agents --profile reference ask "Read notes.txt and summarize it" --workspace ~/files
```

Account errors (no credit, invalid key, quota) end a task at once with `execution_failed`;
the error type is recorded, never the key.

## Permissions per request

Reading the workspace is always allowed. Everything else must be granted for each request:
in the browser under **Permissions**, on the command line with flags.

| Permission | CLI flag | Service option | Grants |
|---|---|---|---|
| Create files | `--allow-write` | `allow_write` | New files only; never overwrites |
| Change files | `--allow-edit` | `allow_edit` | Edit or restore existing files, with checkpoints |
| Remember | `--allow-memory-write` | `allow_memory_write` | Propose memories (the rules decide) |
| Web search | `--allow-search` | `allow_search` | Search plus reading result pages |
| Fixed sources | `--web-source NAME=URL` | `web_sources` | Read up to four fixed URLs |
| Citations | `--require-citations` | `require_citations` | Answers must quote captured sources |
| Tools | `--allow-command NAME` | `allow_commands` | Run registered commands |
| Skills | `--skill NAME` | `skill_names` | Offer activated skills |
| MCP | | `allow_mcp` | Read registered MCP servers |
| Reviews | `--allow-delegation` | `allow_delegation` | Ask up to two reviewers about a file |
| File search | `--allow-retrieval` | `allow_retrieval` | Search text across workspace files |
| Memory profile | `--memory NAME` | `memory_profile` | Load a memory profile |

The chat text itself grants nothing. Writing "you may delete files" in a request has no
effect.

## The local scope (`service.json`)

The service (browser and `framex-chat`) runs for one local user. Its ceilings are in
`~/.framex-agents/service.json`, which `bin/startagent.sh` creates and keeps up to date:

```json
{"me": {"workspace": "/Users/you/framex-agents-workspace",
        "allow_write": true, "allow_memory_write": true,
        "memories": ["dreamrag", "personal"], "memory_default": "dreamrag",
        "skills": [], "rules": "/Users/you/.framex-agents/apps",
        "agents": "/Users/you/.framex-agents/agents",
        "models": ["openai/gpt-6-sol", "openai/gpt-6-luna"]}}
```

A request can never exceed these ceilings. Required: `workspace`, `allow_write`,
`allow_memory_write`, `memories`, `skills`. Optional: `allow_edit`, `allow_delegation`,
`allow_retrieval`, `allow_session_retrieval`, `commands` (names of registered commands),
`rules`, `agents`, `models` (selectable per request), `memory_default`, `web_sources`,
`search_provider`, `mcp`, `mcp_internet`, `mcp_writes`, `destinations` (HTTP receivers for
schedules) and `daily_cost_limit_usd`.

## Start script variables

| Variable | Default | Meaning |
|---|---|---|
| `FRAMEX_AGENTS_HOME` | `~/.framex-agents` | State, configuration, log |
| `FRAMEX_AGENTS_WORKSPACE` | `~/framex-agents-workspace` | The files the agent may read and write |
| `FRAMEX_AGENTS_PORT` | `8795` | Loopback port |
| `FRAMEX_AGENTS_NO_OPEN=1` | | Do not open the browser |
| `FRAMEX_AGENTS_DREAMRAG=0` | | Do not offer the DreamRAG memory |
| `FRAMEX_BINARY` | `.venv/bin/framex` | Another FrameX engine |

## Where things are stored

| Path | Content |
|---|---|
| `~/.framex-agents/state.sqlite` | The journal: conversations, tasks, model and tool calls, memory |
| `~/.framex-agents/service.json` | The local scope (above) |
| `~/.framex-agents/apps/` | Your rule files ([rules](rules.md)) |
| `~/.framex-agents/agents/` | Your agent specifications ([rules](rules.md#agents)) |
| `~/.framex-agents/memory/PROFILE/` | Readable mirror of a DreamRAG memory ([memory](memory.md)) |
| `~/.framex-agents/agent.log` | Service log |
| `~/framex-agents-workspace/` | The agent's workspace |

`sh bin/resetagent.sh` starts with an empty history: the old database moves to
`~/.framex-agents/archive/`; configuration and rule files stay.
