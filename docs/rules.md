# Rules: what FrameX decides, and how to change it

FrameX rules are written in F-Logic and evaluated by the `framex` engine (installed into
`.venv/bin/framex`). There are three places where rules live:

| Rules | Where | Who changes them |
|---|---|---|
| The agent's policies | `src/framex_agents/policies/*.fx` | Developers, as code (with tests) |
| Your own rule files | `~/.framex-agents/apps/APP/NAME.fx` | The operator, in the browser (Settings → Rules) or with `framex-chat` |
| Memory rules | attached to a memory profile | The owner, through the memory panel ([memory](memory.md)) |

## F-Logic in two minutes

```
world open.                                  // unknown facts are unknown, not false
policy[limit -> 5].                          // a fact: object[slot -> value]
item[value -> 100].
item[over -> true] <- item[value -> ?V] AND policy[limit -> ?L] AND ?V > ?L.   // a rule
```

- `object[slot -> value]` states a fact; `?Variables` start with `?`.
- `head <- body.` derives the head when the body holds; combine with `AND`, `OR`, `NOT`.
- `?X:Class` states membership, as in `?A:Action[tool -> "cancel_reservation"]`.

The engine on the command line:

```sh
.venv/bin/framex check rules.fx                       # does it parse?
.venv/bin/framex test rules.fx rules-test.fx          # do the expectations hold?
.venv/bin/framex query rules.fx '?- item[over -> ?X].'
```

A test file holds facts plus expectations:

```
world open.
item[value -> 100].
expect true: item[over -> true].
expect unknown: item[under -> true].
```

More real examples: `src/framex_agents/profiles/dreamrag/graph.fx` (derived relations) and
`evaluation/tau2/rules/airline.fx` (a policy that gates tool calls).

## The agent's policies

`src/framex_agents/policies/assistant.fx` is the main control policy. For each task it decides:

- which proposed action the task's grants permit;
- when to read, list, create, edit, restore, verify or audit;
- whether to continue after an observation, or return feedback to the model;
- when the two-step completion reserve forbids further work;
- when repeated equal errors stop repair (`repair_stalled`);
- whether a finish proposal has the required evidence;
- whether to return a question, a blocker or an exhausted budget.

Feature rules are separate files, loaded only when a task uses the feature. Examples:
`editing.fx`, `search.fx`, `research.fx`, `citations.fx`, `commands.fx`, `processes.fx`,
`skills.fx`, `memory.fx`, `dreamrag.fx`, `dreamrag-route.fx`, `mcp.fx`, `delegation.fx` and `cost-bound.fx`.
The service has its own policies for dispatch (`service.fx`), schedules (`schedules.fx`) and
delivery (`delivery.fx`).

**Changing a policy** is a code change. Edit the `.fx` file, run the related tests
(`tests/test_assistant.py`, or the feature's test file) and the whole suite
([development](development.md)). Every task records the hash of its rule source, so an
unfinished task started under the old rules does not resume under the new ones.

## Your own rule files

Your own small applications can keep their business rules (thresholds, criteria, deadlines)
in rule files that the operator may adjust without touching code:

```
~/.framex-agents/apps/
└── grading/
    ├── grading.fx          the rules
    ├── grading-test.fx     optional: expectations that every change must keep
    └── versions/           every earlier version, with its hash
```

A rule file is read by a **registered command** (a tool the agent may call, see
[tools](tools.md#commands)). The command runs `framex` on the rule file and prints its verdict
as JSON, for example `{"status": "eligible", "reason": [...], "rules_sha256": "…"}`. So the
agent calls the tool, but the rules decide. The agent itself never loads these files.

**Parameters** are single lines of the form `policy[NAME -> VALUE].`, optionally with a
comment. The browser's Rules tab and `framex-chat` (`/param NAME VALUE`) change them directly.
The full text can be edited too (browser editor with syntax colours, or `/rules edit NAME`).

**A change is applied only if** the new text parses (`framex check`) and every expectation in
`NAME-test.fx` still holds (`framex test`). Otherwise the old version stays active and the
broken expectations are shown. The previous version is kept in `versions/`.

## Agents

An agent is a named, pre-configured request that you start with one click (browser:
**Agents**, terminal: `/run NAME`). It is a JSON file in `~/.framex-agents/agents/NAME.json`:

```json
{"format": "framex-agents-spec-1",
 "name": "weekly-summary",
 "title": "Weekly summary",
 "description": "Summarizes the new files in inbox/ into summary.md.",
 "request": "Read the files in inbox/ and write a summary with open questions to summary.md.",
 "options": {"allow_write": true, "steps": 16, "model": "openai/gpt-6-luna"},
 "rules": ["grading/grading.fx"]}
```

| Field | Meaning |
|---|---|
| `name` | Lowercase identifier; must equal the file name |
| `title`, `description` | Shown in the Agents panel |
| `request` | The request the agent sends |
| `options` | Permissions and limits: `allow_write`, `allow_edit`, `allow_search`, `allow_commands`, `skill_names`, `allow_mcp`, `memory_profile`, `memory_keys`, `allow_memory_write`, `steps`, `timeout`, `token_limit`, `model` |
| `rules` (optional) | Rule files it relies on, for display ("used by" in the Rules tab) |
| `schedule_hint`, `notes` (optional) | Free text |

Running an agent is an ordinary request through the same checks. A specification never grants
more than the local scope allows ([configuration](configuration.md#the-local-scope-servicejson)).
The panel shows each agent's runs, duration and measured cost from the journal.
