# Service: browser, terminal and API

`sh bin/startagent.sh` starts the local service with the browser interface at
<http://127.0.0.1:8795>; `sh bin/stopagent.sh` stops it. The service runs for **one local user
and has no sign-in**. It listens on 127.0.0.1 only, and what keeps others out is:
- **The exact `Host: 127.0.0.1:PORT`**, which prevents DNS rebinding.
- **Same-origin checks**, so no other website can drive the service.

Any program or other OS user on this computer can use it.

## The browser interface

| Section | What it is for |
|---|---|
| **Chats** | Give the agent work. One message is one task. Under the input: run now or on a schedule, **Permissions** for this task, the model. Under each answer: status, steps, tokens, cost, recorded files and evidence |
| **Agents** | Pre-configured requests you start with one click, with their runs and measured cost ([rules](rules.md#agents)) |
| **Schedules** | Tasks that run at set times, and the **Inbox** of their results |
| **Settings → General** | Language (English or German) and the workspace |
| **Settings → Rules** | Your own rule files: change parameters or text, applied only if it parses and its tests pass ([rules](rules.md#your-own-rule-files)) |
| **Settings → Memory** | What the agent remembers, every rule decision, forget, take a text into memory ([memory](memory.md)) |

Enter sends a message, Shift+Enter adds a new line. The page stores nothing but the chosen
language; a reload reads everything again from the journal.

## The terminal client

```sh
bin/framex-chat
```

It uses the same service and the same rules, shows each step live (proposal, decision, data that
left the computer) and has commands such as `/write on`, `/search on`, `/memory`, `/rules`,
`/run NAME`, `/agent every 10 x3: REQUEST`, `/why` (the FrameX proof) and `/export` (an audit
dossier). `/help` lists them all.

## Schedules and inbox

A scheduled request runs once, or repeats at a fixed interval (up to 32 runs), or follows a
calendar timing (once, daily or weekly, with a named time zone). The permissions chosen when
scheduling apply to every run, and each run starts its own conversation. A run whose start
window has passed is marked expired. Results land in the inbox and stay there until you
acknowledge them; by default a repeated identical result creates no new notice. The service
must be running for schedules to fire.

A schedule can also deliver its result to an HTTP receiver registered in `service.json`
(`destinations`), with stable ids and at most three attempts.

## HTTP API

All requests go to `http://127.0.0.1:PORT` with the exact `Host` header and JSON bodies; no
credential is needed.

```sh
curl -s http://127.0.0.1:8795/v1/messages -H 'Content-Type: application/json' \
  --data '{"idempotency_key":"r-001","request":"Read notes.txt and create draft.txt.","options":{"allow_write":true}}'
```

| Route | Purpose |
|---|---|
| `POST /v1/messages` | Send a message (`idempotency_key`, `request`, `options`; for a follow-up also `conversation` and `after`) |
| `GET /v1/messages/ID` | State, answer, uncertain calls and the rules' transitions |
| `POST /v1/messages/ID/stop` | Stop a running task (`{}`) |
| `GET /v1/conversations/ID` | Messages of a conversation and its current tail |
| `GET /v1/status` | Queue counts and engine hash |
| `POST /v1/schedules`, `GET /v1/schedules[/ID]`, `POST /v1/schedules/ID/cancel` | Schedules |
| `GET /v1/notifications[/ID]`, `POST /v1/notifications/ID/ack` | Inbox |
| `GET /v1/destinations`, `GET /v1/deliveries[/ID]` | Delivery to registered receivers |

Resending the same `idempotency_key` with the same body returns the same message (HTTP 200
instead of 202), also after a restart. So a lost response is handled by sending again. The
browser uses additional read-only routes under `/v1/ui/`, enabled with `serve --web-ui`.

`options` takes the permission names of [configuration](configuration.md#permissions-per-request)
plus `steps` (3–32), `timeout` (1–3600 s), `token_limit`, `memory_profile`, `memory_keys` and
`model`.

### Message states

| `execution_status` | Meaning |
|---|---|
| `queued` | Stored; waits until it may run (`waiting_reasons` says why) |
| `running` | A task is executing |
| `finished` | The task ended with a status from the rules (`completed`, `awaiting_user`, `blocked`, …) |
| `stopped` | Stopped on request |
| `needs_resolution` | A dispatched call has no confirmed reply; resolve it ([architecture](architecture.md#journal-replay-and-recovery)) |
| `failed`, `rejected`, `expired` | Ended without a result, could not start, or missed its start window |

There is one execution worker. A follow-up waits until the previous task in the conversation has
reached a safe boundary.

## Starting the service by hand

```sh
bin/framex-agents --db ~/.framex-agents/state.sqlite serve \
  --config ~/.framex-agents/service.json --port 8795 --web-ui
```

Stop the service before using the command-line client on the same database; it holds a lock.
