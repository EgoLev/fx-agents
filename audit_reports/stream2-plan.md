# Stream 2 plan: answer what the memory already knows (count + history routes)

Phase 1 document. No source file has been edited. Written by Claude Code (Sonnet 5.5) for the Stream 2 owner.

| | |
|---|---|
| Branch | `egor-memory-analysis` |
| Starting commit | `ec0168a1a8d7dc77436e5d453a87b7c1afbeb274` |
| Pushes go to | `origin egor-memory-analysis` only |
| Untracked files that are not mine (never committed, moved or overwritten) | `audit_reports/*` except this file, and everything already in `evaluation/dreamrag/runs/before/` (`audit_antigravity.md`, `S_full-history_*.json`, `S_last-k_*.json`) |

Baseline to beat (bundled replay, hybrid, gpt-6-luna, gold extraction, original `grade.py`): M count 0/5, previous 1/5 (M total 31 correct / 8 abstained / 11 wrong); L count 0/5, previous 1/5; S count 0/2, previous 1/2.

Every number below was produced by a command in this session unless it says *estimate*.

---

## 0. Environment checks (done)

| Check | Result |
|---|---|
| `.venv/bin/framex.exe --version` | `framex 0.4.4 (commit development-unqualified)`; not verified against the commit pinned in `pyproject.toml` |
| Load `policies/dreamrag.fx` + `dataset-profile.fx` and `policies/dreamrag-route.fx` with it | both load without error |
| Replay S hybrid, `--binary c:/_Programming/_GitHub/fx-agents/.venv/bin/framex.exe --out <scratchpad>`, default Windows encoding | **13 / 3 / 4 does not reproduce**: 13 / 2 / 4, one `MISSING` (q11, "answer call … is not recorded") |
| Same replay with `PYTHONUTF8=1` | **13 / 3 / 4, 0 errors, 0 missing, grades, answers and `cost_usd` identical to the bundled file** |

Findings for anyone on Windows:
- **Set `PYTHONUTF8=1`.** `datamemory.load_dataset` and `llm.py` call `read_text()` without an encoding, so `ü` is mojibake'd under cp1252 and the recorded prompt hash of a search question (q11) no longer matches. This is a real replay trap, not a rules problem. I will not edit those files (not in my scope); I will document it in the README section and in the handoff.
- Pass an **absolute** `--binary` (a relative path failed with `WinError 2`) or set `FRAMEX_BINARY` (`bench.py:40-43` honours it). `bench.py:42` and `tests/test_dreamrag_bench.py:24` look for `.venv/bin/framex` without `.exe`, so the existing bench tests need a scratchpad runner that patches `BINARY` and `session.__defaults__`; no tracked file is changed.
- `tests/test_dreamrag.py` cannot import on Windows (`fcntl` in `runtime.py:4`); WSL is not installed. I will not touch it.

---

## 1. Answers to a) to e)

### a) Gold semantics (`evaluation/dreamrag/dataset.py`, `grade.py`)

**What a count question counts.**
- `like()` (`dataset.py:149-154`) increments `self.likes[person][item]` once per utterance and says it as `person`. The generator never writes a third-party "likes" statement (`report()` only handles `livesIn` and `worksAt`, `dataset.py:165-173`). So gold count = number of the person's **own** utterances that state (person, likes, value), distinct by utterance.
- **Paraphrases count**: the four templates are "I like X", "I really enjoy X", "I love X", "X is still my favourite" (`dataset.py:151`). Each is one statement with its own gold row.
- **Superseded/archived**: `likes` is multi-valued (`dataset-profile.fx:13`), so nothing is superseded or archived for it. For a functional slot an archived-outdated statement was still said, so `_count` will include live and archived-outdated statements.
- Verified, not assumed: I recomputed the count from the gold rows of S, M and L. For all 12 count questions (2 + 5 + 5) the number of own-speaker gold rows equals `gold.count`, and the number of all-speaker rows equals it too (zero mismatches, zero third-party statements).

**What a previous question asks.**
- `home_history[p]` is appended only in `settle()` (`dataset.py:128-139`), i.e. from the person's own moves. Gold = `home_history[-2]`, asked as "before moving to `home_history[-1]`" (`dataset.py:353-358`). The named value in the question is the person's **last** city.
- Third-party `report()` events (`dataset.py:253-258`) restate the person's then-current true city. After collapsing consecutive equal values, the run before the named value is the gold answer. Checked on M: bob = chur(own) + 5 third-party "chur" + olten(own); fatima = rapperswil, zug, zug(third), locarno, winterthur. S george = frauenfeld, basel, basel(third, u47).
- Previous persons are disjoint from rumour/conflict persons in M and L. In S, bob is both; his rumour (u64, frauenfeld, 11-09) comes after the named value `locarno`, so it does not change the run before `locarno`.

**What `grade.py` reads.**
- count (`grade.py:60-62`): first integer in `" ".join(values)`, else in the answer text; must equal `gold.count`.
- previous (`grade.py:46-50`): `values` normalised must equal `[want]`; if `values` is empty the gold word anywhere in the answer text passes. So a sentence naming two cities could pass; **we return exactly one city in `values` and in the sentence**, and do not rely on this leniency.
- Abstentions: any `status` unknown/conflict is "abstained" (`grade.py:30-31, 44-45`).

### b) Recorded interpretations for count / previous questions

Source: hybrid `gpt-6-luna` runs for S, M, L, compared field by field with `questions.jsonl` `structured`.

| Size | count questions (person / value) | previous questions (person / named value) | deviations |
|---|---|---|---|
| S | carol/opera, dana/cycling | george/basel, bob/locarno | none |
| M | carol/baking, xenia/fondue, rosa/photography, dana/dark chocolate, vera/risotto | alice/lucerne, bob/olten, fatima/winterthur, hanna/aarau, ivan/lugano | none |
| L | hugo/opera, kai/sushi, hanna/photography, flora/hiking, zoe/kayaking | alice/baden, bob/vevey, carol/olten, dana/fribourg, emil/zug | none |

All 22 have `kind` = count / history, `person` and `slot` (`likes` / `livesIn`) set and equal to the generator's, and `value` set. **No field is missing or odd in the recordings.** Fallback behaviour for real users is still designed (section 3).

**Misrouting check (requested).** Over **all** hybrid and rules runs in `evaluation/dreamrag/runs/` (every answer model, extractor and dream setting): 140 interpretations have kind=count, all on `count` questions; 140 have kind=history, all on `previous` questions; every count/previous question has exactly that kind; **0 misroutes**. No free/current/list/never/gift/open question was ever labelled count or history, so making the new routes primary by kind does not take any recorded question away from search. For real users an open question mislabelled count/history would now get an honest "unknown, please rephrase" instead of a search answer; `contextual` mode would fall back to search for "nothing found" (section 3).

### c) Querying memories (executed on S, plain and `--dream rules`)

Live memories (the Proposal frame is the Memory, so `dr#of` is available):
```
?M:dr#Memory[dr#about -> carol; dr#slot -> slot#likes; dr#value -> ?V; dr#of -> ?U; dr#saidBy -> ?B; dr#validFrom -> ?T]
```
- Accepted vs rejected: `dr#Memory` exists only if `quoteFound`, known slot, known person, and an **active** source (`dreamrag.fx:35-42`). Rejected proposals are never `dr#Memory` (rejection reasons, `dreamrag.fx:44-47`).
- Forgotten sources: `dr#activeSource` requires `?U[dr#active -> true]` (`dreamrag.fx:37`), so their memories are not `dr#Memory`.

Archived memories after a dream (`archive_source`, `dreamrag.py:426-458`; fields kept: `dr#archive`, `dr#of`, `dr#about`, `dr#slot`, `dr#value`, `dr#validFrom`, `dr#saidBy`, plus `dr#superseded`/`dr#conflicted`):
```
?M:dr#Archived[dr#archive -> "outdated"; dr#about -> george; dr#slot -> slot#livesIn; dr#value -> ?V;
               dr#of -> ?U; dr#saidBy -> ?B; dr#validFrom -> ?T] AND ?U[dr#active -> true]
```
The explicit `?U[dr#active -> true]` is needed because an archived frame is not re-evaluated when its source is later forgotten (the agent resets its archive on forget, `memory.py:425`; the benchmark rebuilds, but a `forget=` run keeps archived frames only for utterances still in the journal).

Executed results on S:
| Query | plain | `--dream rules` |
|---|---|---|
| live carol likes opera | u18, u26, u31, u61 (gold 4) | same four |
| live george livesIn | u13 frauenfeld (01-29), u27 basel (03-18), u47 basel (08-19, said by bob) | **only u47** |
| archived-outdated george livesIn | class absent: `status: unknown`, no bindings | u13 frauenfeld, u27 basel |

So history must read **live ∪ archived** and tolerate an absent `dr#Archived` class. Rejected-archived frames (`dr#archive -> "rejected"`) are excluded (they were never memories).

### d) Does replay stay valid?

- The memory rules (`dreamrag.fx`) are not touched, so `label_lines` output and therefore every **search-route** prompt for every other question is byte-identical. The interpretation prompt is not touched, so every interpretation key is unchanged. A moved question loses only its answer call. Nothing new is requested from the model. Gate for Phase 2/4: `errors == 0`, no `MISSING`, `mode == "replay"` for every call, and identical grades for the types that do not change.
- Existing tests that depend on the old behaviour (will be updated deliberately, stated in commit messages):
  1. `tests/test_dreamrag_bench.py:97-107` `test_router_rules_decide_the_memory`: case `d` (history) expects route `search` (`:107`).
  2. `tests/test_dreamrag_bench.py:239-258` `ReplayTests`: replays every bundled S run and asserts equal grades **and** equal `cost_usd` (`:255`). After the change hybrid (and rules) S runs differ for count/previous. Update: compare all other question types exactly, assert the new expectations for count/previous, compare cost only over unchanged questions.
  3. `tests/test_dreamrag_bench.py:78-92` `test_rules_answer_what_the_schema_covers…`: expects `previous` and `count` = `abstained` for the **rules** strategy on S. The `rules` strategy gains count/history answers (it had route `none`), so these expectations change to `correct`.
- `--dream rules` runs rebuild `datasets/<size>/dreams/<hash>.json` (git-ignored; hash includes `dream.py`, `datamemory.py`, `dreamrag.py` and the memory rule files, none of which I change).
- Not verified yet: whether the S bundled runs of other strategies (full-history etc.) are unaffected. They do not use the router, so they should be; the updated `ReplayTests` will confirm.

### e) Commands (checked with `--help`)

```
# once per shell
export PYTHONUTF8=1
B=c:/_Programming/_GitHub/fx-agents/.venv/bin/framex.exe
PY=.venv/Scripts/python.exe

# run  (options: --dataset {S,M,L} --strategy {...,rules,hybrid,all} --model --interpret {model,gold}
#       --fallback {strict,contextual} --extraction --only [TYPES...] --dream {rules|model} --out DIR
#       --max-matches N --binary EXE -v --live --refresh --max-usd)
$PY evaluation/dreamrag/bench.py run --dataset M --strategy hybrid --model openai/gpt-6-luna \
    --binary $B --out evaluation/dreamrag/runs/before/stream2
$PY evaluation/dreamrag/bench.py run --dataset M --strategy hybrid --model openai/gpt-6-luna \
    --binary $B --dream rules --out evaluation/dreamrag/runs/before/stream2
# L: same with --dataset L and --max-matches N (README says 50000000; the Part A sweep says 2000000 already runs;
#    I will use the smallest value that runs and record it)
# rules strategy: --strategy rules (reported in its own table)
# compare
# explicit file paths, no globs (PowerShell does not expand them)
$PY evaluation/dreamrag/bench.py report <file1.json> <file2.json> ...
```
Run files are named `<size>_<strategy>_<model>[_options].json` (e.g. `_dream-rules`), so before and after never collide when written to separate `--out` folders. `--only count previous` makes quick partial runs. No `--live` anywhere.

---

## 2. Scope and ownership

Mine: `src/framex_agents/policies/dreamrag-route.fx` (new primary routes; later a steps gate), `src/framex_agents/dreamrag_pipeline.py` (`_exact`, `_steps`, new `_count`/`_history` and helpers, the dispatch in `answer_question`), new tests, deliberate updates to the three existing tests above. Not touched: `dreamrag.fx`, `answer_from_lines`, `take_answer`, `check_citations`, the citation rules in the route file (l.51-57), `answer()`'s hidden set, `memory.py`, `dreamrag.py`, `memory_actions.py`, `memory_rules.py`, `service.py`, `session_retrieval.py`, `grade.py`, `datamemory.py`, `llm.py`. I do not expect to need any of them. If I do, I stop and ask.

Run folders: `evaluation/dreamrag/runs/before/stream2/` and `evaluation/dreamrag/runs/after/stream2/`. Never the bundled runs; the other untracked files in `runs/before/` are never committed, moved or overwritten.

---

## 3. Exact code and rule changes (Phase 3)

> **Revision 2 (after the Gemini audit) overrides this section where they differ: routing gate, sensitive slots, same-day ties, templates, no contextual fallback, slot validation. See section 9.**

### 3.1 `policies/dreamrag-route.fx`

Add (next to the existing declarations, `dreamrag-route.fx:11-14`): `closed slot dr#recallStatus.`

Routes (after the episode route, `:23-24`):
```
// Route 4 · count and Route 5 · history: how many times something was said, and what a value was before another.
// Primary by kind, not by known person: a missing person, slot or value is an honest "unknown", never a search guess.
?Q[dr#primary -> "count"]   <- ?Q:dr#Question[dr#kind -> "count"].
?Q[dr#primary -> "history"] <- ?Q:dr#Question[dr#kind -> "history"].
```
Outcomes (after the steps outcomes, `:41-44`); Python adds one fact `dr#recallStatus` ∈ `"found" | "none" | "incomplete"`:
```
?Q[dr#outcome -> "answered"] <- ?Q[dr#route -> ?R; dr#recallStatus -> "found"]      AND (?R = "count" OR ?R = "history").
?Q[dr#outcome -> "unknown"]  <- ?Q[dr#route -> ?R; dr#recallStatus -> "incomplete"] AND (?R = "count" OR ?R = "history").
?Q[dr#outcome -> "unknown"]  <- ?Q[dr#route -> ?R; dr#recallStatus -> "none"] AND (?R = "count" OR ?R = "history")
    AND dr#config[dr#fallback -> "strict"].
?Q[dr#outcome -> "fallback"] <- ?Q[dr#route -> ?R; dr#recallStatus -> "none"] AND (?R = "count" OR ?R = "history")
    AND dr#config[dr#fallback -> "contextual"] AND dr#config[dr#episodic -> true].
```
(`contextual` fallback mirrors the exact route (`:36-40`) and is not requested: can be dropped. `answer_question` already turns outcome `fallback` into "<route>, then search", `dreamrag_pipeline.py:179-182`.) Phase 5 item 1 later adds a steps gate (`missingStep`) in this file.

### 3.2 `dreamrag_pipeline.py`

Dispatch (`answer_question`, next to `:168-178`): `elif route == "count": _count(...)`, `elif route == "history": _history(...)`.

Helpers (new, near `_exact`):
- `_fold(text)`: NFKD, drop non-ASCII, lowercase, non-alphanumerics → single space, strip (same idea as `grade.norm`, no import from evaluation).
- `_statements(memory, person, slot)`: returns rows `{id, uid, value, by, said, archived}` from the two queries in c), live ∪ archived-outdated, sorted by `(said, int(uid[1:]))`. Archived frames carry the proposal id, so ids are unique.
- `_is_evidence(row, purpose)`: **the one filter for what counts as evidence.** Today it returns `True`. Hook for Stream 1: skip `dr#outranked` / not-`dr#selfSaid` rows once `dreamrag.fx` defines them. A skipped test documents the intent.
- Validation shared by both: `person` matches `NAME` (`dreamrag_pipeline.py:42`) and exists as a `dr#Person`; `slot` is a stored view slot, not derived (`derived` set already passed to `answer_question`); count needs a value; history without a value is allowed (see below). Otherwise `recallStatus = "incomplete"`.

`_count(memory, router, qid, it, derived, record)`:
- rows = `_statements`, keep `_is_evidence(row, "count")`, `row.by == person`, folded value == folded `it["value"]`, distinct `uid`.
- n ≥ 1 → status `found`; `values = [str(n)]`; answer e.g. "Carol said she likes baking 5 times (u40, u96, u203, u288, u503)."; `cites = shown = sources` = counted uids in numeric order; `proof` = `memory.explain(f"{id}:dr#Memory")` for live rows (at most 20), a note line for archived rows, truncated to `PROOF_LIMIT`; `status="answered"`.
- n = 0 → `none`: status `unknown`, "The memory holds no statement that <person> likes <value>." (open-world, consistent with the `never` type; not "0").
- Missing/unknown person, slot not stored, value missing → `incomplete`: status `unknown`, "Tell me whom and what you mean, for example: how many times did Carol say she likes opera?".
- Only one model call remains (interpretation). Record shape identical to `_exact`: `route, outcome, status, answer, values, cites, sources, shown, proof, model_calls`.

`_history(memory, router, qid, it, derived, record)`:
- rows = `_statements`, keep `_is_evidence(row, "history")`. **Self-said preference (requested):** use rows with `by == person`; only if none exist for this (person, slot) use all rows. Matches the gold (`home_history` from `settle()` only) and already keeps rumours out before Stream 1.
- Collapse consecutive equal folded values (ties by uid) into runs: `[(value, first_row, last_row)]`.
- Named value given: take the **latest** run whose folded value matches; the answer is the run before it. No such run, or no earlier run → `none`.
- No value named: the run before the last run ("the latest superseded value"). Fewer than two runs → `none`.
- Exactly one value in `values`; the sentence names only that city, e.g. "Alice lived in Biel before Lucerne (u476, u535)." For "no value named" the sentence names the previous city only. `cites = shown` = predecessor uid and the matched-run uid, both in numeric order; proof = `explain` of the predecessor memory if live, note if archived.
- Two moves to the same city: latest run wins (documented assumption).

### 3.3 What does not change
exact, steps, episodes, search routing; interpretation call and prompt; `check_citations` still runs for count/history because `answer_question` calls it after every route (`cite_always`), so the citation verdict is recorded (cited = shown → "accepted").

---

## 4. Test list

New file `tests/test_dreamrag_routes.py` (stdlib `unittest`, no model calls). The engine path comes from `FRAMEX_BINARY`, else `.venv/bin/framex` or `.exe`. Synthetic mini-datasets built like `folder_with` in `test_dreamrag_bench.py`.

Count
1. repeats + paraphrases ("I like opera", "I really enjoy opera", "Opera is still my favourite") → n
2. folded spelling "Opera"/"opera"; "Zürich"/"zurich" for a place-valued slot
3. unknown person → unknown (no search), answer asks to clarify
4. **12 repeats** → 12 (MMR/top-8 irrelevant): also a search-route control on the same data showing ≤ 8 lines
5. third-party statement about the person is not counted
6. forgotten source excluded
7. archived (after `--dream rules`) still counted; value missing → unknown; count 0 → unknown

History
8. three moves → predecessor of the named value; no value named → previous city
9. two moves to the same city → latest run
10. consecutive duplicate and third-party restatement of the same city collapsed
11. value never stated → unknown; only one city ever → unknown
12. after `--dream rules` (earlier values archived, third-party restatement live) still correct
13. forgotten source excluded
14. self-said + third-party mix: third party ignored; third-party-only: fallback to all; a wrong third-party city after the person's own move never becomes the previous city
15. answer text contains exactly one city
16. TODO(Stream 1), skipped: rumour must not become the previous city through the evidence hook

Router (extend the existing router test)
17. count/history are primary even when the person is unknown; strict vs contextual outcome; `none`/`incomplete`/`found` facts; exact/steps/episodes/search routing unchanged for the existing cases

Updated existing tests, each named in its commit message: `test_router_rules_decide_the_memory` (`d` → `history`), `ReplayTests`, `test_rules_answer_what_the_schema_covers…`.

Also: the old bench tests run through a scratchpad runner (BINARY patch) because `.venv/bin/framex` has no `.exe`; `tests/test_dreamrag.py` stays unrunnable here.

---

## 5. Before / after commands

Phase 2 (before, current code, offline replay, no `--live`), output to `evaluation/dreamrag/runs/before/stream2/`:
```
for S in M L; do
  $PY evaluation/dreamrag/bench.py run --dataset $S --strategy hybrid --model openai/gpt-6-luna --binary $B [--max-matches N for L] --out evaluation/dreamrag/runs/before/stream2
  $PY evaluation/dreamrag/bench.py run --dataset $S --strategy hybrid --model openai/gpt-6-luna --binary $B --dream rules [--max-matches N] --out evaluation/dreamrag/runs/before/stream2
  $PY evaluation/dreamrag/bench.py run --dataset $S --strategy rules  --model openai/gpt-6-luna --binary $B [--max-matches N] --out evaluation/dreamrag/runs/before/stream2   # separate table
done
```
The before files should equal the bundled `M_hybrid_*`, `L_hybrid_*` and their `_dream-rules` variants (same grades); I will diff them to prove it. Phase 4 repeats the same commands into `runs/after/stream2/`.

Regression gate (requested): **current, list, never, procedure, gift and free must have identical per-question grades on M and L for hybrid.** `rules`-strategy changes are reported in a separate table. Everything else that changed must be explained.

---

## 6. Risks

- **Engine**: 0.4.4 vs the pinned commit. The S replay matching exactly (13/3/4, identical answers and cost) is my evidence; it does not prove every rule behaves the same for L. Gate again in Phase 2 by diffing the before runs against the bundled runs.
- **Windows encoding trap** (`PYTHONUTF8=1`): without it replay silently misses recordings. Documented; not fixed (out of scope).
- **Stream 1 interplay**: after Stream 1, memories are re-ranked by authority. `_count` and `_history` read raw memories and filter by `by == person` first, so rumours do not enter; the `_is_evidence` hook and a skipped test mark where authority rules plug in. Search-route labels will change under Stream 1; not my routes.
- **Dreaming / archive**: history reads live ∪ archived-outdated; archived `conflicted` frames and the agent's forget-resets-archive path (`memory.py:425`) are tested on synthetic cases only. `tests/test_dreamrag.py` (SQLite agent path) cannot run here.
- **Counting semantics**: "said they like" = own statements, 0 = unknown rather than "0". These are my decisions, matching the gold and the open-world rules, not data-backed for real users.
- **Weaker extractors** under-count (a dropped row is a missed statement); count is only as good as extraction recall. Not measured here.
- **Misrouted open questions** in real use get "unknown, rephrase" (strict) or search (contextual); recordings show 0 such cases.
- **Test churn**: three existing tests change on purpose; a reviewer should check that nothing unrelated was loosened.
- **Cost claims**: removal of the answer call should lower cost per count/previous question; the exact figure will come from `bench.py report`, not from this plan.

## 7. Assumptions I could not verify

1. The pinned engine commit behaves like 0.4.4 for every rule used by L (only S was replayed so far; M/L are checked in Phase 2).
2. `--max-matches` needed for L plain (README 50,000,000 vs a Part A claim that 2,000,000 works): undetermined until run.
3. `memory.explain(f"{id}:dr#Memory")` returns a usable proof for a Proposal id (the pattern is not used elsewhere in the code; `_exact` explains `person[slot -> value]`). If not, fall back to explaining `{id}[dr#value -> …]` or `{id}[dr#of -> uN]`. Checked in Phase 3.
4. Behaviour in the agent (SQLite, real profiles with `lives_in` / `likes`, speaker `me`) matches the benchmark; the routes use only generic frame attributes, but I can only test them through the benchmark memory. `me` vs a named person is follow-up RO-4.
5. A `dr#Archived` frame whose source was forgotten in the benchmark path: `forget=` rebuilds the journal without that utterance, so the `?U[dr#active -> true]` join is a belt-and-braces check; the agent path (archive reset) is not exercised.
6. The grader is lenient (free-text fallback, `grade.py:46-50`); deltas will be reported with the original grader, as agreed.
7. `contextual` fallback for "nothing found" is my addition (mirrors exact); drop it if you prefer pure unknown.
8. Whether more than one `Memory` can share an `(uid, slot, value)`; with one row per message per slot/value this should not happen, and I deduplicate by `uid` anyway.

---

## 8. Phases after approval

2. **Before runs** into `runs/before/stream2/` (commands in section 5), commit and push.
3. **Implement** (small commits; tests first for the router change; push when green), update the three tests with explicit commit messages.
4. **After runs** into `runs/after/stream2/`; `bench.py report` per type (correct / abstained / wrong) for M and L, plain and `--dream rules`, plus totals, USD per question and model calls; report anything that got worse; README "Part B: Stream 2 (...)" with files changed, table, regressions, coding agent (Claude Code, Sonnet 5.5) and the grader caveat; `audit_reports/stream2-handoff.md`.
5. **Follow-ups** one commit each with an M re-run: steps gate on `missingStep`; conflict answer with value, speaker, date; "No, <value> (uN)" on functional slots; distinct unknown texts; readable slot names; map I/my/me to `me` before routing.

---

## 9. Revision 2: changes after the Gemini audit ("approve with changes")

These supersede sections 3.1, 3.2, 4 and 6 where they differ. Phase 2 (before runs) uses the unchanged code; Phase 3 implements this revision.

1. **Routing gate (blocker).** `dr#primary -> "count"` / `"history"` only when the interpreted person is a known `dr#Person` **and** the slot is a known `dr#ViewSlot`, the same gate as the exact route. Otherwise nothing changes: search in hybrid, `none` in rules (today's behaviour). `incomplete` -> unknown is kept only for a known person + slot with a missing value (count) or a derived slot (e.g. `giftIdea`, which is a `ViewSlot` but not a stored `dr#Slot`). Re-verified in Phase 3 by replaying the 22 count/previous questions of S, M and L through the real router: every one must take `count` / `history`.
   ```
   ?Q[dr#primary -> "count"]   <- ?Q:dr#Question[dr#kind -> "count";   dr#personText -> ?N; dr#slotText -> ?SN] AND ?X:dr#Person[dr#name -> ?N] AND ?V:dr#ViewSlot[dr#name -> ?SN].
   ?Q[dr#primary -> "history"] <- ?Q:dr#Question[dr#kind -> "history"; dr#personText -> ?N; dr#slotText -> ?SN] AND ?X:dr#Person[dr#name -> ?N] AND ?V:dr#ViewSlot[dr#name -> ?SN].
   ```
2. **Sensitive slots (blocker).** `_count` / `_history` must not return rows of a sensitive slot for a person who is not in focus; same outcome as the exact route (status `unknown`, "The memory does not say.", no hint that rows exist). The view's `dr#inFocus` is read from the memory session (`person[dr#inFocus -> true]`). The sensitive slot *list* lives only in the stored schema; the memory session has no fact for it. I do not edit `dreamrag.py`. `answer_question` gets an optional keyword `sensitive=()` (mine), and `answer()` passes `sensitive=set(stored.get("sensitive", []))` (a one-argument change at the `answer_question(...)` call, `dreamrag_pipeline.py` ~448, inside Stream 4's `answer()`; flagged in the commit message). Benchmark datasets have no sensitive slots, so nothing changes there. Unit test with a sensitive slot and an out-of-focus person (and an in-focus control).
3. **Same-day ties in `_history`.** Rows are grouped by their date string (`validFrom`) after the self-said filter. A group with more than one distinct folded value is a tie. If the target group (the latest group that contains the named value) or the predecessor group is a tie, the outcome is `conflict` (`recallStatus "conflict"`, outcome rule `conflict`), never an ordering by uid. Runs are formed only from consecutive single-value groups. Test added.
4. **Templates parameterised by slot.** The history answer names only the predecessor value: "Before that, Alice lived in Biel (u476)."; cites still include both uids. Both templates take their wording from a small phrase table keyed by slot name (data, not logic) with a generic fallback built from the slot name ("worksAt" -> "works at"), so no slot gets "likes" or "lived in" by accident. Tests: `worksAt` history ("Before that, Bob worked at Migros"), an unlisted slot (generic wording).
5. **No contextual fallback for count/history.** `recallStatus "none"` -> `unknown` in every mode. The `fallback` outcome rule from section 3.1 is dropped. Outcome rules: found -> answered; incomplete -> unknown; none -> unknown; conflict -> conflict.
6. **Slot validation.** `NAME.fullmatch(slot)` and a declared non-derived `dr#Slot` (`?S:dr#Slot[dr#name -> "<slot>"]` in the memory session). No profile-specific slot names in the code. Caveat to document: for `livesIn` the *view* filters values through `dr#Place` (`dataset-profile.fx:22`), the raw `dr#Memory` rows I read do not, so a junk place value from a noisy extractor can appear as "the previous city". Not fixed (no profile-specific code); noted in the README section and the handoff.
7. **Prefer self-said and rumours.** `_history` using only the person's own statements whenever at least one exists already keeps rumours out as long as the person has at least one own statement for that (person, slot). Filtering `dr#outranked` on *archived* rows would need Stream 1/4 to persist that flag in `archive_source` / `dream.py`; documented here and in the handoff. The `_is_evidence` hook stays.
8. **ReplayTests and missing tests.** `full-history`, `last-k`, `summary`, `similarity` bundled S runs keep exact grade **and** `cost_usd` equality. For `hybrid` / `rules`: exact grades on the 8 unchanged question types, `cost_usd <=` recorded, and the new expectations for count / previous. Early in Phase 3, before fixing the proof format: check that `memory.explain("<id>:dr#Memory")` returns a non-empty proof. New tests: derived slot (`giftIdea`) -> unknown (incomplete), `worksAt`, same-day tie, sensitive slot, routing gate (unknown person / unknown slot falls through).
9. **Reports and counting scope.** `bench.py report` is always called with explicit file paths. `_count` counts **only the person's own statements** (`by == person`), including for single-user profiles where the owner speaks as `me` and facts are `about` another name (those are not counted as "said by" that person): stated here and in the handoff; a question like "how many times did I say..." depends on follow-up RO-4 (map I/my/me to `me`).

10. **Rev 3 (after implementation, user decision).** History is routed only for functional slots (`dr#FunctionalSlot` facts in the router vocabulary); a multi-valued slot falls through to search/none as before. Supersedes the Python-side refusal added during Phase 3.

Every bench run: `PYTHONUTF8=1` and the absolute `--binary c:/_Programming/_GitHub/fx-agents/.venv/bin/framex.exe`. If L needs `--max-matches`, the smallest value that works is used and written down; the same value for before and after.
