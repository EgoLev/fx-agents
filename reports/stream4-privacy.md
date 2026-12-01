# Stream 4 · "Forget means forget": privacy and control

Branch `stream4-privacy` (from `weesiang`). Findings addressed: **PR-1, PR-2, PR-3, PR-4, PR-5, PR-6, RO-3** and the cheap
part of PR-8 (from `part-a-consolidated-findings.md`). No changes to `policies/*.fx`, to the routes, citations or
grader, or to Streams 1–3's code areas.

## Before → after

Measured with [`reports/live/privacy_audit.py`](live/privacy_audit.py). It runs the agent's real pipeline
(`remember_message` → `forget` → `answer`) on a scratch database with a scripted model, so it needs no key and is reproducible.
It searches every text column of every SQLite table, the raw database file and WAL, and every mirror file for the forgotten
sentences, and it captures every prompt that would leave the machine.

| Check | Before | After: forget | After: `--purge` |
|---|---|---|---|
| `forget audit u1` (the id the answer cites) | ❌ "unknown memory source" | ✅ | ✅ |
| Places that still hold "I live in Quintenfeld." | 6 (sources, claims ×2, raw db, `journal.fx`, `report.md`) | 6 (by design: audit kept) | **0** |
| Places that still hold the health sentence | 6 | 6 | **0** |
| Embeddings of forgotten messages | 2 | 2 | **0** |
| Rejected sensitive "Brightlung" statement sent to the model for a question not naming Dana, after her current health fact is forgotten | ❌ **sent** | ✅ withheld | ✅ withheld |
| Answer about the forgotten fact | "does not say" | "does not say" | "does not say" |
| M hybrid benchmark (offline replay) | 31/50 | 31/50 | 31/50 (no answer changes) |

Files: [`privacy_audit_before.json`](live/privacy_audit_before.json), [`privacy_audit_after.json`](live/privacy_audit_after.json).

The audit found something Part A missed. The rejected Brightlung statement was hidden **only by coincidence**,
while Dana had a current health value. Forgetting that value **exposed** the other sensitive message. Forgetting
made privacy worse.

## What changed

| Finding | Change | Where |
|---|---|---|
| PR-4 | `resolve_source()` accepts `u3` (as answers cite it), `source_…` or `claim_…`. CLI, service and UI all go through `forget()` | `memory.py` |
| PR-8 (part) | `forget(..., dry_run=True)` / `--dry-run` lists the facts, steps and episodes that would go | `memory.py`, `runtime.py` |
| **PR-2** | `forget(..., purge=True)` / `--purge` / "Delete permanently" checkbox / `forget_all(purge=True)`. It tombstones text, quotes and values of the message (and its steps and episodes), deletes its vector, redacts view snapshots and change payloads, rewrites the mirrors and `VACUUM`s. A value another live message still holds is kept. Ids, `uN`, speaker and date stay, so numbering and the journal order are unchanged. It returns a receipt and names residual copies the memory doesn't own (agent task transcripts) | `memory.py`, `service.py`, `static/memory.js`, `i18n.js` |
| PR-3 | Withdrawn requests are redacted in session retrieval and in conversation history. The agent's forget also withdraws the forget request itself | `session_retrieval.py`, `conversation_context.py`, `memory_actions.py` |
| PR-1 a/c | The sources of **every** sensitive proposal (current, superseded, conflicted, rejected) about a person outside the request's focus are withheld from the view and from search | `dreamrag.py` (project), `dreamrag_pipeline.py` (`answer()` hidden set only) |
| PR-1 b | `mentioned()` matches the full name ("Anna Meier"), and uses a first name only when no other person shares it | `dreamrag.py` |
| PR-5 | `/forget` and `/reset` require `allow_memory_write` | `service.py` |
| PR-6 | Forget resets only the archive entries of the same person and slot (or procedure), not the whole archive | `memory.py` |
| RO-3 | `fallback`, `embedder`, `forgetting_days` and `procedures` survive init and rule edits | `memory.py`, `memory_rules.py` |

The soft forget stays the default and keeps its meaning. Purge is opt-in and labelled differently everywhere
(`docs/memory.md` has the comparison table).

## Tests

- New `tests/test_privacy.py` (10 tests): forget by `uN` and claim id, readable errors; dry run; purge leaves 0 copies in
  every table, file and the WAL, and numbering stays stable; a shared value survives purge; Start over with purge; the
  forget request is withdrawn; a rejected sensitive statement stays hidden for unnamed people (and is shown when named);
  ambiguous first names; service permissions; settings round-trip.
- `tests/test_dreamrag.py`: **one assertion changed on purpose**.
  `test_archive_outdated_and_rejected_keeps_a_same_day_contradiction` asserted that forgetting wipes the whole archive.
  Now Carol's unrelated archived rejection stays (PR-6).
- `test_dreamrag` 57, `test_dreamrag_bench` 14, `test_memory` 15, `test_service` 22, `test_conversation_context` 3 and
  `test_rule_editor` 5 all pass.
- Full suite (`scripts/verify-agents.sh`): the first **48 of 62 files pass** (through `test_retrieval.py`), as do
  `test_rule_editor.py` and `test_schedules.py`. `test_review.py` was skipped on request, and the run was then stopped.
  Not run in the full pass: `test_search`, `test_skill_learning`, `test_skills`, `test_spool`, `test_steps`,
  `test_tau2_gate`, `test_task_options`, `test_tool_dialogue`, `test_web`, `test_web_activity` (none of them touch the
  memory code; `test_service` passed separately). Run `sh scripts/verify-agents.sh` before merging.

## Hand-offs and corrections

- **PR-1(d) / SA 5.9 was a misdiagnosis.** Focus works. "Does Dana have any surgery planned?" gives unknown because
  `_exact()` treats the interpreted value ("surgery planned") as an exact yes/no match against the free-text value. With
  an empty value the same question answers from the rules. → **Stream 2** (`_exact`, MQ-7 territory).
- Purge doesn't touch the agent's `tasks` / `events` / `calls` transcripts. The receipt names them. Deleting run
  transcripts is a runtime-wide decision, not a memory one.
- A message that holds sensitive text but had **no** extracted proposal can't be recognised as sensitive. It stays searchable.

## Still open (value-adds from the plan, not built yet)

1. `memory about PROFILE PERSON`: everything stored about a person, who said it and how to forget it (GDPR Art. 15).
2. An egress ledger in every answer trace (`sources_sent`, `sensitive_sent`) and a sensitive-leak-rate metric.
3. Retention per sensitive slot (`retention: {"health": 90}`), automatically withdrawn or purged at recall.
