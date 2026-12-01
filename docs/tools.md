# Tools: what the agent can use

Out of the box the agent can list folders, inspect file metadata, read text files, and answer
or ask questions. Everything else is granted per request ([configuration](configuration.md#permissions-per-request)).
Each tool is an action in the catalogue (`catalog.py`): the rules decide whether a proposed
call is allowed, and the host executes it and records a receipt.

`bin/framex-agents tools` prints the action catalogue without creating a task.

## Files: create, edit, undo

- **Create** (`--allow-write`): new files only; an existing file is never overwritten.
- **Edit** (`--allow-edit`): the model must first read the file in the same task and supply
  its hash. FrameX checks the current version, saves a checkpoint, then replaces the file.
- **Undo:** in a follow-up, ask to restore a checkpoint ("Undo the change to notes.md").
  Restoring refuses to overwrite a change made in between.

In the browser, **Files from this task** shows every recorded version. It reports whether the
current file still matches, has changed or is missing.

## Commands

Commands are programs the operator registered in advance: tests, PDF/DOCX/XLSX builds, Git
checkpoints, data analysis. There is no shell. The model picks a registered command and fills
its declared arguments; the rules decide; the host runs the program in an OS sandbox.

```sh
bin/framex-agents command add examples/commands/pdf.json
bin/framex-agents command list
bin/framex-agents ask "Make a PDF from notes.md." --workspace ~/files --allow-command pdf
```

Templates are in [`examples/commands/`](../examples/commands/). A descriptor
(`framex-agents-command-1`):

```json
{"version": "framex-agents-command-1", "name": "docx",
 "description": "Convert a Markdown file to a Word document (DOCX) with pandoc.",
 "program": "/opt/homebrew/bin/pandoc",
 "argv": ["{input}", "-o", "{output}"],
 "arguments": {"input": {"kind": "path", "suffix": [".md"], "exists": true},
               "output": {"kind": "path", "suffix": [".docx"], "exists": false}},
 "runs_workspace_code": false, "timeout_seconds": 60, "output_bytes": 65536}
```

| Field | Meaning |
|---|---|
| `program` | Absolute path; its SHA-256 is checked before every run |
| `argv` | Fixed argument template; `{name}` placeholders are whole elements; started with `execve`, never a shell |
| `arguments` | Up to eight; kinds `path` (inside the workspace), `enum` or `pattern`. No value may start with `-` |
| `runs_workspace_code` | `true` for commands that run workspace content (pytest). They need a trusted workspace: `bin/framex-agents trust PATH` |
| `timeout_seconds`, `output_bytes` | Limits of one run |
| `background`, `max_seconds` | Optional: the model may start, poll and stop the command (at most three at a time) |
| `listen_ports`, `connect_ports` | Optional: local ports on 127.0.0.1 (a test server) |
| `allowed_hosts`, `key_env` | Optional: internet hosts reachable through a filtering proxy, and named credentials passed from the environment |

The sandbox (macOS `sandbox-exec`; Linux `bwrap` is untested) has no network unless
`allowed_hosts` says so, and writes only in the workspace. A receipt records the exit code,
output tails and hashes of changed files. The state database must lie outside the workspace.
Register a command for the browser by adding its name to `commands` in `service.json`.

**Analysis commands** (`run-analysis`, `run-notebook`, `render-report`) run workspace scripts in
a fixed analysis environment and produce reports in which every number comes from executed
code. They can keep a holdout folder unreadable while exploring. Set up the environment once
with `sh scripts/setup-analysis-env.sh`.

## Web: sources, search, citations

| Grant | What the agent may do | Completion requires |
|---|---|---|
| `--web-source NAME=URL` (up to four) | Read exactly these URLs | A confirmed capture of every source |
| `--allow-search` (needs `BRAVE_SEARCH_API_KEY`) | Up to four searches, then read result pages | A search and, if there were results, a page read |
| `--require-citations` | Register a claim with an exact quote from a capture, then cite its marker | Every source is cited; invented quotes fail |

Pages are untrusted data. The adapter reads static HTML, plain text and Markdown; it does not
automate a browser. A citation checks that the quote appears in the captured text, not that it
supports the claim.

## Skills

A skill is a small package of guidance the model can choose to load. Two are included:
[`skills/meeting-brief`](../skills/meeting-brief/) and [`skills/file-inspection`](../skills/file-inspection/).

```sh
bin/framex-agents skill add skills/meeting-brief
bin/framex-agents skill activate meeting-brief 1.0.0
bin/framex-agents ask "Read notes.md and create briefing.md." --workspace ~/files \
  --allow-write --skill meeting-brief
```

A package is a folder with `skill.json` and `GUIDE.md`:

```json
{"format": "praxis-skill-1", "name": "meeting-brief", "version": "1.0.0",
 "description": "Turn supplied meeting notes into a briefing with decisions, actions and unresolved questions.",
 "requires": ["workspace.read", "workspace.create"],
 "completion_mode": "files", "checks": ["source_read"]}
```

`--skill` offers only the description; the full guide reaches the model after it selects the
skill (`use_skill`). FrameX refuses a selection whose required capabilities are missing, and adds
the skill's `checks` to the completion audit. A skill never grants additional rights.

## MCP servers

The agent can read registered MCP servers (stdio or HTTP, protocol `2025-11-25`). A server is
registered in `service.json` under `mcp` with its command, pinned file hashes and a reviewed list
of read tools. Each request grants `allow_mcp` afresh, and a task that selected MCP needs at least
one successful result before it may complete. Included: a small read-only reference library
(`framex_agents/mcp_library.py`) and an optional Tavily web search (`mcp_internet`). An MCP
program runs with your OS permissions, so only register servers you trust.

Optional **reviewed writes** (`mcp_writes`) let the agent prepare one write that runs only after
you approve the exact destination and payload.

## More

| Grant | What it does |
|---|---|
| `--allow-retrieval` | `find_files`: up to five ranked text excerpts across workspace files |
| `allow_session_retrieval` (service) | Search in earlier conversations, with source and date |
| `--allow-delegation` | Ask up to two reviewers (one model call each, no tools) about a file already read; their advice stays marked as unverified |
