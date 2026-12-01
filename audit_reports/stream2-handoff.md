# Stream 2 handoff: count and history routes

Branch `egor-memory-analysis` · starting commit `ec0168a1a8d7dc77436e5d453a87b7c1afbeb274` · HEAD: see `git log` (this file is committed in the last commit of Phase 4; the commit list below is complete up to the commit before it).
Author: Claude Code (Sonnet 5.5) with two subagents (test-writer, reviewer). Plan: `audit_reports/stream2-plan.md` (section 9 = Gemini changes).

## 1. What was built

`count` ("How many times has Carol said she likes baking?") and `history` ("Where did Alice live before Lucerne?") are now answered by FrameX + Python from the stored statements, live and archived by a dream. No answer-model call; the interpretation call is unchanged and its recorded outputs are reused, so everything replays offline.

## 2. Commits (oldest first, since `ec0168a`)

| Commit | What |
|---|---|
| 74ecbce | plan (Phase 1) |
| 4671393, 7516aba | `.gitignore`: `*.key`, `*.pem` (both are required by `push.py`; the second was not in the approval text, same purpose) |
| 32677d6 | plan rev 2 (Gemini changes) |
| 23baf7c | BEFORE runs `runs/before/stream2/` |
| 11697c1 | routes: `dreamrag-route.fx`, `dreamrag_pipeline.py` |
| bd33350 | existing bench tests updated on purpose (history no longer routes to search, etc.) |
| 73bddd0 | `tests/test_dreamrag_routes.py` + first AFTER runs |
| next commits | reviewer follow-ups (`_fold`, tests), final AFTER runs, README section, this file |

## 3. Diff summary per file

- `src/framex_agents/policies/dreamrag-route.fx` (+12): primary `count` / `history` for a known `dr#Person` and a known `dr#ViewSlot` (same gate as `exact`); outcomes from `dr#recallStatus` (`found` → answered, `conflict` → conflict, `none` and `incomplete` → unknown). There is no `fallback` outcome for these routes in any mode.
- `src/framex_agents/dreamrag_pipeline.py`: `import unicodedata`; `answer_question(..., sensitive=())` and dispatch; new `PHRASES`, `_fold`, `_words`, `_is_evidence` (Stream 1 hook), `_statements`, `_recall_context`, `_finish`, `_count`, `_runs`, `_history`; **one argument added in `answer()`** (`sensitive=set(stored.get("sensitive", []))`), the only touch of a Stream 4 function. `_exact` and `_steps` are unchanged (they are listed in my scope for the follow-ups).
- `tests/test_dreamrag_routes.py` (new, 43 tests, 2 skipped): written from the plan by a subagent that did not read the implementation, plus 5 tests added after the review.
- `tests/test_dreamrag_bench.py`: router test (`d` history → `history`, new `e` unknown person → search, `f` count, `g` unknown slot → search); `rules` strategy on S now correct for previous and count; `ReplayTests` rewritten (non-router baselines keep exact grades and cost; hybrid/rules keep the 8 unchanged types, cost ≤ recorded, count/previous correct with one model call when the recorded interpretation is the gold one; guard that at least one such answer was checked).
- `README.md`: "Part B: Stream 2" section (with the note for Stream 4 about `answer()`). `.gitignore`: two lines.
- Not touched: `dreamrag.fx`, `dreamrag.py`, `memory*.py`, `service.py`, `grade.py`, `datamemory.py`, `llm.py`, citation code.

## 4. Design decisions and why

1. **Primary by kind, gated like `exact`.** A question with an unknown person or slot behaves exactly as before (search in hybrid, `none` in rules). Over all 280 recorded count/history interpretations in the bundled hybrid/rules runs there are no misroutes.
2. **`_count` counts only the person's own statements** (`saidBy == person`), distinct messages, folded spelling. Matches the gold (`like()` is always self-said; recomputed from gold rows for S/M/L with zero mismatches). Consequence for single-user profiles: facts the owner (`me`) states about another name are not "said by" that name; "how many times did I say…" depends on follow-up RO-4. Zero matches is `unknown` (open world), never "0".
3. **`_history` prefers the person's own statements**, falling back to all statements only when none exist. This already keeps rumours out whenever the person has at least one own statement for that (person, slot). Filtering `dr#outranked` on archived rows would need Stream 1/4 to persist that flag in `archive_source` / `dream.py`. The hook `_is_evidence(row, purpose)` is the single place to plug authority in; the skipped test `test_todo_stream1_a_rumour_never_becomes_the_previous_city` documents the case (a person with no own statement).
4. **Runs and ties.** Statements are grouped by their date string; consecutive equal values form a run; the answer is the run before the latest run of the named value (no value named: before the last run). A date with two different values is a tie, never ordered by uid; if the target or predecessor group is a tie the outcome is `conflict`. Two moves to the same city: the latest run.
5. **One value in the answer.** "Before that, Alice lived in Biel (u476)." names only the earlier value; `values` has one entry; `cites` has the predecessor and the first row of the named run. This avoids the grader's lenient "gold word anywhere in the text" path.
6. **Sensitive slots.** Withheld for a person who is not `dr#inFocus` with the same text and status as the exact route, before any row is read or any message is built. The sensitive list lives only in the stored schema, hence the keyword.
7. **Wording is data.** `PHRASES` per slot (livesIn, worksAt, likes, birthday), generic text built from the slot name otherwise.
8. **Added after the review:** `_fold` keeps letters of other scripts and compares punctuation-only values as themselves (first version collapsed Cyrillic/CJK/punctuation to the empty string, so `count("Москва")` also counted "Париж" and "!!!"); regression tests added.
9. **History is routed for functional slots only (decision after the review).** `dr#primary -> "history"` also requires `dr#FunctionalSlot` (the router's vocabulary gets one fact per functional slot from `router_facts`). "What did Carol like before opera?" (a multi-valued slot) falls through to search in hybrid and `none` in rules, exactly as before this stream. Re-run after the change: all 8 after runs identical to the previous ones in grades **and** answers. Tests: `test_history_of_a_slot_with_several_values_falls_through_to_search`.
10. **Note for Stream 4 when merging:** `answer()` in `dreamrag_pipeline.py` got a one-argument change (`sensitive=set(stored.get("sensitive", []))` passed to `answer_question`); expect it in the merge. It is the only change inside a Stream 4 function.

## 5. Reproduce

```
export PYTHONUTF8=1                       # without it recorded prompt hashes of search questions can miss (cp1252)
B=c:/_Programming/_GitHub/fx-agents/.venv/bin/framex.exe      # absolute path; relative failed with WinError 2
PY=.venv/Scripts/python.exe
# before (code of 32677d6): git stash-free way: check out ec0168a's src in a worktree, or use the committed files in runs/before/stream2/
# after (HEAD), same flags; L needs --max-matches 2000000 (1,000,000 and 1,500,000 fail)
$PY evaluation/dreamrag/bench.py run --dataset M --strategy hybrid [--dream rules] --model openai/gpt-6-luna --binary $B --out evaluation/dreamrag/runs/after/stream2
$PY evaluation/dreamrag/bench.py run --dataset L --strategy hybrid [--dream rules] --model openai/gpt-6-luna --binary $B --max-matches 2000000 --out evaluation/dreamrag/runs/after/stream2
$PY evaluation/dreamrag/bench.py run --dataset M|L --strategy rules [--dream rules] ...   # reported separately
$PY evaluation/dreamrag/bench.py report <explicit file paths>                                 # no globs (PowerShell)
$PY tests/test_dreamrag_routes.py                                                              # 43 tests
$PY <scratchpad>/run_tests.py tests/test_dreamrag_bench.py   # Windows: patches BINARY, the file looks for .venv/bin/framex without .exe
```
The before files in `runs/before/stream2/` are identical (grades and cost) to the bundled `runs/*.json` of the same name.

## 6. Results (original `grade.py`; correct / abstained / wrong)

| Run | before | after | previous before → after | count before → after | USD/question | model calls |
|---|---|---|---|---|---|---|
| M hybrid, plain and `--dream rules` | 31/8/11 | **40/5/5** | 1/3/1 → 5/0/0 | 0/0/5 → 5/0/0 | 0.000085 → 0.000064 | 65 → 55 |
| L hybrid, plain and `--dream rules` | 29/10/11 | **38/7/5** | 1/3/1 → 5/0/0 | 0/0/5 → 5/0/0 | 0.000084 → 0.000063 | 65 → 55 |
| M rules strategy (separate) | 25/20/5 | 35/10/5 | 0/5/0 → 5/0/0 | 0/5/0 → 5/0/0 | 0.000057 → 0.000057 | 50 → 50 |
| L rules strategy (separate) | 25/20/5 | 35/10/5 | 0/5/0 → 5/0/0 | 0/5/0 → 5/0/0 | 0.000056 → 0.000056 | 50 → 50 |

Regression gate: for hybrid on M and L, plain and dream, current, rumour, conflict, list, never, free, procedure and gift have identical grades **and** answers before and after (checked per question). Per count/previous question on M hybrid the cost falls from 0.000152 / 0.000187 to 0.000061 / 0.000067 USD. Rumour 0/5 and conflict 0/5 correct are untouched (Stream 1). FrameX timings in the run files are not comparable (the after runs ran four processes in parallel).

## 7. Known limitations

- Count/history read raw `dr#Memory` rows: for `livesIn` the view filters values through `dr#Place`, the raw rows do not, so a junk place value from a noisy extractor can become "the previous city" (not fixed: no profile-specific code).
- Weaker extractors under-count (a dropped row is a missed statement); not measured.
- `C++` and `C#` fold to the same text; ø/æ are kept distinct from o/ae (no false merges, some missed matches).
- A 400-message count lists 400 uids in the answer and `cites`.
- An open question mislabelled count/history by the interpreter (none in the recordings) gets unknown.
- The agent SQLite path (`answer()` with real profiles) was not run: `tests/test_dreamrag.py` cannot import on Windows (`fcntl`), WSL is not installed. The routes use only generic frame attributes.
- `grade.py` is lenient (free-text fallback); the deltas use it unchanged.
- `tests/test_dreamrag_bench.py` and `bench.py` look for `.venv/bin/framex` without `.exe`; bench needs `--binary`, the test file needs the scratchpad runner.

## 8. What a reviewer should try to break

1. A same-day tie on the target or predecessor date for a person who has both a self-said and a third-party statement (self-said filter runs first).
2. A rumour as the person's only evidence after Stream 1 lands (the hook is a no-op today).
3. Sensitive slot, person out of focus: any text, sources or proof that leaks existence.
4. Archived rows: a source forgotten after the dream (agent path resets the archive, benchmark path rebuilds; the `dr#active` join is the safety net but is only exercised with active sources).
5. Question text that makes the interpreter emit person/slot with unusual characters; value that is empty, punctuation only, or in another script.
6. History on a person with moves A, B, A (latest-run rule) and with the same date twice.
7. `contextual` fallback: confirm no count/history question ever ends with outcome `fallback`.
8. Replay: any search question whose `label_lines` changed would raise `NotRecorded` (none seen: errors 0, missing 0 on all 16 runs).

## 10. Phase 5 follow-ups (agreed order, one commit + M/L re-run + push each)

Gate after every follow-up (M and L, hybrid and rules, plain and `--dream rules`, 8 runs): grades identical to the previous after runs on all ten types, `never` 5/5, errors 0, missing 0. Answer texts changed only where the follow-up says so; `record["values"]` unchanged (checked for UX-3).

| Commit | Follow-up | Behaviour | Where |
|---|---|---|---|
| 49774bb | MQ-4 | `dr#stepsMissing` from `missingStep`; outcome `unknown`, "step N is missing, so I will not guess it" | route file (outcome rules), `_steps` |
| 21debeb | UX-1 | conflict answer: "Carol's home is contested: chur (said by carol on 2026-11-03, u597) and thun (said by paula ..., u598). Which one is right?"; for a sensitive slot out of focus the old generic text | `_exact` |
| 820f0c9 | MQ-7 | `dr#exactStatus -> "no"` when the slot is functional and a different value is current: "No, Bob's home: basel (u1), not bern."; `values == ["no"]` | `_exact`, route file |
| 72e3483 | UX-2 | unknown texts: derived slot / asked value not among the known ones / unsupported question / no steps; never-said and withheld keep "The memory does not say." on purpose | `_exact`, `_steps`, dispatch |
| ec70d27 | UX-3 | `LABELS` (home, employer, likes, birthday, gift idea, birthday reminder), `_key` (livesIn = lives_in), phrase table keyed by folded slot | `_words`, `PHRASES` |
| 5f57816 | RO-4 | `FIRST_PERSON` words resolve to `me` before routing; `record["resolved_person"]`; no `me` in the memory: unchanged | `answer_question` |

New tests: 65 in `tests/test_dreamrag_routes.py` (2 skipped), 14 in `tests/test_dreamrag_bench.py`. **Unrun:** `tests/test_dreamrag.py` (its line 777 was changed to "Dana's home: Bern (from the rules)." for UX-3; reasoned, not executed). Any other answer-text assertion in that file should be checked on Linux/macOS.

## 9. Gemini implementation audit (of b893a04: "approve with changes", no blockers): findings 1-6

| # | Finding | How it was resolved |
|---|---|---|
| 1 | History on multi-valued slots | Done in 44207dd, before the audit arrived: `router_facts()` states one `dr#FunctionalSlot` fact per functional slot and `dr#primary -> "history"` requires it, so `likes` history falls through to search in hybrid and to `none` in rules. Test: `test_history_of_a_slot_with_several_values_falls_through_to_search` covers both strategies; router outcome tests use a functional slot for history. After runs identical in grades and answers. |
| 2 | Message for "nothing found" | Empty value: "The memory holds no <slot words> history for <Person>."; value named: "The memory holds no statement for <Person> naming <value>." (no "by <Person>": third-party rows can be the fallback). `HistoryNothingFoundTests`. |
| 3 | Direct test of the `dr#active` guard on archived rows | `ArchivedGuardTests`: a hand-written journal with `u1` inactive and `u1_1:dr#Archived[...]`, plus an active archived row and a live memory; `_count` and `_history` exclude the inactive one. |
| 4 | Capitalisation | The history answer capitalises the earlier value only when it is all lowercase ("biel" → "Biel", "eBay" stays). `HistoryCapitalisationTests`. |
| 5 | Count proofs | The proof explains one representative live memory (the header line lists every counted uid); both routes clip at `CLIP = PROOF_LIMIT // 2` with an explicit `[proof truncated]` marker, so the shared clip in `answer_question` (Stream 3's area, untouched) never cuts our marker. The router's own derivation comes first in the final proof, then our header line. `ProofTests` (12 statements, 300 statements). |
| 6 | Non-identifier slot | `NonIdentifierSlotTests` call `_recall_context` and `_count` directly with "has space", "Likes", "9lives", "a-b", "": status `incomplete` / record `unknown`, no exception. |

Re-run after the fixes (M and L, hybrid and rules, plain and `--dream rules`): grades and answers identical to the previous after runs on all 8 runs (only proof text can differ).

**`tests/test_dreamrag.py` was not run** (it imports `fcntl`; Windows, no WSL). It should be run on Linux or macOS before the final merge, together with `scripts/verify-agents.sh`. The route and bench tests (57 + 14) were run here with the engine 0.4.4.

## 11. Known limitations from the read-only review of the Phase 5 follow-ups (b893a04..5b722bb), not fixed yet

Ranked by the reviewer; none is a sensitive-slot leak (checked with out-of-focus and in-focus probes). All six are open.

1. **`tests/test_dreamrag.py:785` breaks after UX-1** (reproduced with an `fcntl` stub): it asserts `assertIn("asks for clarification", conflict["answer"])`, but an exact conflict with known values now reads "Dana's home is contested: ... Which one is right?". Fix: assert "contested" or "Which one is right?". The line-777 and line-781 assertions are right. The file still must be run on Linux/macOS.
2. **MQ-7 "No, X, not Y" can be wrong on a format mismatch** (`dreamrag_pipeline.py` ~238-241): held-value matching is `casefold()` only, while count/history use `_fold`. Examples: stored "Café Noir" vs asked "Cafe Noir", stored "zurich" vs asked "Zürich", stored birthday "2026-05-12" vs "12 May" all answer "No" (before this change they were a safe unknown). The `never` benchmark types are unaffected (no `never` grade changed). Fix: compare with `_fold`; consider limiting "no" to slots with guaranteed formats or wording it softer.
3. **Pre-existing, makes the MQ-4 conflict branch dead** (`dreamrag_pipeline.py` ~467): `unclear` is computed from a query with a variable `?R`, whose status is `"bindings"`, never `"true"`, so `dr#procUnclear` is never stated. Probe: two same-day descriptions (steps 1,3 and steps 1,2,3) are answered with duplicate steps, status answered; "conflicting descriptions of ..." can never appear. The rules themselves are correct. Fix: check for non-empty bindings; add a test (none covers `unclear`).
4. **RO-4 ignores whether the interpreted person is a known Person**: a real person named mir, mein, my or mine is rewritten to `me`. Fix: map only when the word is not itself a known `dr#Person`.
5. **Wording**: after RO-4 texts read "Me's home: ...", "Me said 1 time ..."; special-case `me` ("Your home", "You said").
6. **Minor**: the "do not cover this kind of question" text also appears for a plain route `none`; `LABELS` maps slots called `reminder`/`giftIdea`/`livesIn` to fixed names, wrong for a profile that uses them differently.
