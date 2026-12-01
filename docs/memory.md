# Memory

The agent can remember things about you across conversations. It never decides that alone:
**the model proposes a fact together with an exact quote from your request, and FrameX rules
decide** whether it is accepted, replaces an older value or conflicts with another one.

There are two kinds of memory profiles:

| Kind | Holds | Rules |
|---|---|---|
| Key/value (default) | Values for declared keys, such as `response_style` or `language` | `policies/memory.fx` |
| DreamRAG (`--kind dreamrag`) | The system overview's memory: messages, facts, procedures, episodes; answers through a router | `policies/dreamrag.fx`, `policies/dreamrag-route.fx` plus the profile's own rules |

`bin/startagent.sh` sets up two profiles: `personal` (key/value) and `dreamrag` (DreamRAG,
preselected in the browser with permission to remember).

## How a fact is remembered

| Step | Who | What |
|---|---|---|
| You say something | you | the request is a *message* `uN`, dated, with you (`me`) as speaker |
| Propose | model | `remember`: who it is `about`, the `key` (slot), the `value`, the `quote` |
| Check the quote | host | the quote must appear word for word in your request |
| Decide | FrameX | accept, reject with a reason, replace an older value, or mark a conflict |
| Recall | FrameX | each step shows the model the current memory; a conflict makes the next task ask first |
| Ask | FrameX router | a question about the memory goes through `ask_memory`: the rules pick the route (DreamRAG) |

The rules in short:
- **Accepting a proposal:** it needs a verbatim quote, a known person or slot, and a message
  that was not forgotten.
- **Single slots:** on a `single` slot, the later date wins.
- **Conflicts:** two different values with the same date are a conflict, and neither value
  counts until a later message settles it. (Your own requests are dated to the moment, so two
  requests are two dates; messages entered with a day can share one.)
- **Absence:** a missing fact is unknown, not false.

Memory is used only when a request selects a profile. Remembering also needs the separate
permission (browser: **Permissions → Propose memories**, CLI: `--allow-memory-write`); it
grants nothing else.

## On the command line

```sh
bin/framex-agents memory init personal --key response_style=single --key likes=many
bin/framex-agents ask "Remember: I prefer brief answers." --workspace ~/files \
  --memory personal --memory-key response_style --allow-memory-write
bin/framex-agents ask "Explain a receipt." --workspace ~/files \
  --memory personal --memory-key response_style
bin/framex-agents memory show personal
bin/framex-agents memory forget personal u3 --reason "no longer true" --dry-run   # what would go
bin/framex-agents memory forget personal u3 --reason "no longer true"             # withdraw (record kept)
bin/framex-agents memory forget personal u3 --reason "delete it" --purge          # withdraw and delete
```

A DreamRAG profile:

```sh
bin/framex-agents memory init family --kind dreamrag \
  --person me --person alice --key lives_in=single --key likes=many
```

## DreamRAG: the system overview in code

DreamRAG implements the course's system overview (*The memory of a personal assistant*,
`studio/EX10_Hackathon3/System-overview.pdf`) box by box. The colours of the overview tell who acts:
orange a model proposes, blue FrameX rules decide, grey Python, green stored data.

### 1 · Remember (every new message)

| Box | Where | What happens |
|---|---|---|
| Message (date · speaker · text) | `dreamrag_pipeline.remember_message`, `memory._source` | A message `uN` with its date and speaker. The agent's own requests are messages of `me`, dated to the moment they were made. |
| Extraction (LLM) | `EXTRACT_PROMPT` in `dreamrag_pipeline.py` | Proposes rows: person · slot · value · quote, or a step of a procedure. In the agent, its own model is the extraction (`remember`, `remember_step`). |
| Quote check (Python) | `memory.remember`, `memory.remember_step` | Python's only check: is the quote word for word in the message? → `quoteFound` |
| Journal | SQLite, mirrored as `journal.fx` | Append-only: every message and proposal with its source `uN`. Forgetting marks a message inactive. |
| FrameX memory rules | `policies/dreamrag.fx`, the profile in `profile.fx` | accept · supersede (later date wins) · conflict (same date, two values → ask) · current view · derived slots (profile rules, `dr#clock` for today) · procedures (steps, versions, «unclear», gaps) · forget · explain / why |
| Embeddings | `dreamrag.store_message`, `dreamrag_retrieval.py` | Every message is also embedded: `hash` (default, offline) or a provider's embedding model (`embedder`); optional forgetting curve (`forgetting_days`). |

### 2 · Answer (every question)

| Box | Where | What happens |
|---|---|---|
| Question | `dreamrag_pipeline.answer` | From `memory ask`, **Ask the memory** in the panel, or the agent's `ask_memory` action |
| Interpretation (LLM) | `INTERPRET_PROMPT`, `interpret()` | kind · person · slot (· value · procedure). Only words, never a route. |
| Router (rules) | `policies/dreamrag-route.fx` | A rule picks the memory that answers, not the model. |
| Route 1 · exact | `_exact()` | If the question names a known person and slot: FrameX queries the current view and Python writes the answer, with no answer model. Never said → «unknown», conflict → «please clarify», sources from the proof. |
| Route 2 · steps | `_steps()` | If the question names a known procedure: the steps of the current version, with no answer model |
| Route 3 · search | `_search()` | Everything else: ① the 20 most similar messages ② MMR keeps 8 ③ the rules label each line («superseded», «in conflict», …) ④ reorder (best at the start and at the end) ⑤ the answer model writes JSON (answer, status, cited `uN`) ⑥ citation check (rules): was every cited line shown? The verdict is recorded. |
| Episode route | `_episodes()` | An open question about a person with episodes: a model picks episodes by id; the answer is their quoted words |
| Answer + trace | the returned trace | answer · route · outcome (answered · conflict · unknown · fallback) · sources `uN` · rule proof · interpretation · citation verdict · model calls |

`fallback` (profile setting): `strict` (default) leaves an unknown exact answer unknown; `contextual`
lets search try. An episode route without a matching episode always falls back to search.

### 3 · Consolidate / dream

| Box | Where | What happens |
|---|---|---|
| When? (rules) | `dr#night[dr#dreamDue]` in `policies/dreamrag.fx` | at least 50 new messages and at least 60 quiet minutes. Checked at a task's first recall; **Dream now** in the panel and `memory dream --force` dream at once. |
| Archive (rules) | `dreamrag.dream`, `archive.fx` | Outdated and rejected memories leave the active memory, with their source; a same-day contradiction stays active. What the memory holds must stay the same, which the host checks. Forgetting resets the archive. |
| Episodes (LLM) | `DREAM_PROMPT`, `_propose_episodes()` | Reads messages that hold no memory and proposes person · topic · detail · quote. Only with a model: `memory dream --model`, or **propose episodes** in the panel. |
| Accept an episode (rules) | `policies/dreamrag.fx` | quote in the message · detail in the quote · it is the speaker's own story |
| Episode route | `policies/dreamrag-route.fx`, `_episodes()` | Open questions about a person are answered with the quoted words. |

### Try it on the command line

```sh
bin/framex-agents memory init group --kind dreamrag --person alice --person bob --person dana \
  --key lives_in=single --key likes=many
bin/framex-agents memory remember group "I live in Zurich." --speaker dana --date 2026-09-01
bin/framex-agents memory remember group "I moved to Bern last week." --speaker dana --date 2026-09-10
bin/framex-agents memory remember group "Dana lives in Basel." --speaker bob --date 2026-09-10
bin/framex-agents memory ask group "Where does Dana live?"        # route exact, outcome conflict
bin/framex-agents memory dream group --force --model MODEL       # archive, propose episodes
```

`remember` and `ask` call the configured model (`FRAMEX_MODEL_*`, or `--model`). The profile's own
files are in `~/.framex-agents/memory/group/`.

### Measuring it

[`evaluation/dreamrag/`](../evaluation/dreamrag/README.md) runs the same rules, router and prompts on
generated conversations (S, M, L) with gold answers: six strategies, correct / abstained / wrong per
question type, cost and time, offline from recorded model calls.

### The profile

**People and things.** The `dreamrag` profile is a small knowledge graph. Its vocabulary,
[`src/framex_agents/profiles/dreamrag/dreamrag.json`](../src/framex_agents/profiles/dreamrag/dreamrag.json), declares
about 28 slots, among them relations with a domain and a range (`works_at`, `leads`,
`part_of`, `child`, `partner`, …). A relation's value names a thing by its identifier, so
`me[works_at -> uni_bsp]` links two objects, and types follow from domain and range.

**Derived facts.** A profile can carry rules that derive what nobody stated:
- `graph.fx` derives `parent`, `family` and `belongs_to`;
- `age.fx` stores what was said (`age_said` with its day, `birthday`, `born`) and derives
  `born_year`, `age_now` and `age_now_range`, because an age goes stale.

Derived slots are never proposed by the model.

**Sensitive slots.** A slot marked `--sensitive` (for example `health`) is shown to the model only
for people the current request names.

**Basis.** Every proposal states its basis: `stated`, `observation`, `assessment` (a
professional's judgement, naming who) or `assumption`.

**Explain and forget.** The model can answer *why* something is remembered (the FrameX proof,
or why not) and forget on request (`forget`, with the quote of the request asking for it).
Forgetting withdraws the whole utterance; everything derived from it disappears, and the record
stays.

**Forget and purge.** A message is named the way answers cite it (`u3`), or by its `source_…` or
`claim_…` id. There are two strengths:

| | Forget (default) | Purge (`--purge`, "Delete permanently") |
|---|---|---|
| Counts for answers, search, conversation history | no | no |
| Text, quotes, values in SQLite, `journal.fx`, `report.md`, view snapshots | kept (audit) | replaced by `[purged DATE: sha256 …]` |
| Embedding | kept | deleted |
| Id, number `uN`, speaker, date, reason | kept | kept |
| Database file | unchanged | compacted (`VACUUM`), so freed pages hold no copy |

A purge receipt lists what was deleted per store and names what the memory does not own (an agent
task's own transcript). The agent's own forget also withdraws the forget request itself, so its words
aren't searchable. Forgetting resets only the dream archive of the same person and slot.
Messages of sensitive proposals (current, outdated, in conflict or rejected) stay hidden from search
for people the request doesn't name. A first name that two people share names neither of them.

**New rules.** Ask the agent "write a rule that reminds me of birthdays". It drafts F-Logic
(`propose_rule`), FrameX checks it and previews what it would derive. It applies only when you
click **Apply** in the memory panel.

**Readable files.** After every change, `~/.framex-agents/memory/PROFILE/` holds exactly what
FrameX ran:

| File | Content |
|---|---|
| `policy.fx`, `profile.fx`, `journal.fx` | The rules, the profile and every utterance and proposal |
| `archive.fx` | What dreaming archived, each fact with its utterance (only after a dream) |
| `report.md` | Each proposal with the rules' decision and reason, then the current view |
| `view.json`, `view.fx` | What the model was shown |

You can rerun it yourself:

```sh
cd ~/.framex-agents/memory/dreamrag
/path/to/framex-agents/.venv/bin/framex query policy.fx profile.fx journal.fx '?- ?X[lives_in -> ?V].'
```

## The memory panel (Settings → Memory)

For each profile the panel shows:
- **What the model is shown:** the current view.
- **Decisions of the rules:** every request, what the model wanted to remember, and what the
  rules made of it, with the reason.
- **Forget** one statement, or **Start over**, which withdraws everything. The model then sees
  an empty memory, and the record stays, unless **Delete permanently** is ticked (purge).
- **Take a text into memory:** paste a text. One model call proposes its facts, and the rules
  decide each one.
- **Procedures** and **Episodes**, when there are any.
- **Ask the memory** (part 2, with the trace), **New message** (part 1, with speaker and date) and
  **Dream now** (part 3).
- **Show as F-Logic**, and the profile's own rules.

## Limits

- A DreamRAG profile holds at most 16 named people (unless people are open), 32 slots,
  256 proposals (forgotten ones included, archived ones not), 128 steps, 128 episodes and 512
  recorded requests.
- Retrieval with `hash` is lexical (hashed words and trigrams); a neural embedding needs a provider.

## From DreamRAG lite

DreamRAG grew out of DreamRAG lite. A profile of the former kind `dreamrag-lite` is migrated the first
time it is read: its kind becomes `dreamrag`, the namespace of its own rules `lite#` becomes `dr#`, and
the policy becomes the current one. The journal stays as it was; the change is recorded with both
policy hashes. Tasks recorded with the lite manifests (`+memory-lite-1` to `5`) keep them.
- `SQLite` is the transactional store; the files are a complete mirror.
