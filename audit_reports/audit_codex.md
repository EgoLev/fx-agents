# Hackathon 3 Part A — Agentic Memory System Audit

**Auditor:** Codex. **Date:** 1 December 2026, Europe/Bratislava.  
**Repository:** `C:\_Programming\_GitHub\fx-agents`.  
**Required and observed branch:** `egor-memory-analysis`.  
**Observed HEAD:** `ec0168a1a8d7dc77436e5d453a87b7c1afbeb274`.  
**Scope:** investigation only; no fixes, dependency installation, network requests, live model calls, commits, or benchmark output writes.

## A. Executive summary

The system is a useful research prototype with a real symbolic decision layer, explicit provenance, reproducible recordings, and an unusually inspectable memory lifecycle. FrameX genuinely decides acceptance, supersession, conflicts, routing, and archive eligibility. However, these guarantees cover the formal representation supplied to it. They do not establish that an extraction means what its quote says, that a retrieved answer follows from its citations, or that forgetting removes information from every context and store.

The most important user-facing risks are:

1. **Sensitive memory can reach the answer model without the person being named.** An offline probe reproduced this with two conflicting health facts. Filtering relies on the current symbolic view and misses conflicted and unstructured sensitive material.
2. **Forgetting is withdrawal, with continuing exposure paths.** Original text, vectors, historical snapshots, task records, and conversation turns remain. Conversation projection records a withdrawal flag but still includes the old words. Archived facts also become inaccessible to the agent's value-based forget operation.
3. **Supported-looking facts can be wrong.** A later rumour defeats a first-person statement; an exact substring of a negated statement can support an incorrect positive proposal. Neither source authority nor semantic entailment is enforced by the memory acceptance rules.
4. **Citation rejection is decorative in control flow.** A rejected answer is returned unchanged, and source IDs mentioned inside passage text can be mistaken for sources actually shown.
5. **Historical and aggregate questions use incomplete retrieval.** Counts from eight selected passages are presented as totals. The bundled M hybrid run gets all five counting questions wrong.

Architectural strengths include append-only provenance, explicit unknown/conflict states, deterministic exact answers without a second answer-model call, a shared application/benchmark answer core, a checked archive operation, explicit profile permissions, constrained user-approved rule extensions, and a memory panel that exposes decisions.

Architectural weaknesses include conflating message time and fact validity, treating multi-valued memory as permanent accumulation, placing important decisions in Python and prompts outside the proof, rebuilding projections repeatedly, retaining full journals despite active-memory bounds, incomplete typed validation, and benchmark metrics that do not represent full application cost or privacy correctness.

The best individual hackathon improvements are a conservative sensitive-source filter, source-authority rules, enforceable citation membership checks, procedure completeness checks, and strict answer JSON validation. These have small, visible before/after demonstrations. Full secure deletion and general semantic verification need broader design work.

**Inventory:** 36 distinct findings: 9 Memory quality, 6 Trust & explainability, 5 Performance & cost, 7 Robustness, 5 Privacy & control, and 4 UX / UI. Three findings describe strengths; 33 describe bugs, weaknesses, limitations, or opportunities. Severity for strengths indicates low residual risk, not a defect.

### Method and evidence boundaries

- Read the architecture, memory, development, configuration-related code, CLI and service paths, memory policies, profile vocabulary and derivations, all six DreamRAG prompts, benchmark construction and grading, dataset generators, selected dataset records, extraction recordings, bundled results, and relevant tests.
- Used the existing `.venv/Scripts/python.exe` (Python 3.12.14) and `.venv/bin/framex.exe`. That engine identifies as **0.4.4, commit `development-unqualified`**. The dependency declares FrameX core commit `5e737dc0a8cb252741f5fd6c648df5df909d72a0`; this audit does **not** certify that the installed executable matches that pin. The unrelated engine on PATH identifies as 0.4.3 and was not used for the successful tests/probes.
- Ran nine existing read-only benchmark tests, one S hybrid replay, and isolated FrameX/in-memory SQLite/Python probes. No full M/L benchmark was rerun. M/L measurements below are existing repository evidence.
- Existing tests that create files were not run. Importing `tests/test_dreamrag.py` fails on this Windows setup because `runtime.py` imports `fcntl`. No compatibility shim or dependency was installed. Test constants were overridden **only in process memory** to select the existing `.exe`.
- Probes supplied controlled extraction proposals or answer responses. A probe accepting an incorrect proposal demonstrates the validator's behavior; it does **not** establish how often a particular live model would make that proposal.
- **CONFIRMED:** executed reproduction or direct implementation evidence. **HIGH CONFIDENCE:** control-flow evidence whose full application scenario was not executed. **HYPOTHESIS:** plausible behavior requiring additional execution. No live attack or model-quality claims are implied by static analysis.
- The course overview PDF referenced in documentation is absent from this repository. Architecture was verified against local implementation, not against an unavailable external document.

## B. Architecture and lifecycle map

```text
CLI / service / assistant request
    |
    +-- ordinary agent: model proposes remember / remember_step
    |       recall can also store the whole request when writing is enabled
    |
    +-- message import: extraction LLM -> up to 8 structured rows
    +-- text ingest: extraction LLM -> up to 64 graph facts
            |
    Python shape/bound checks + exact quote occurrence
            |
    SQLite sources / proposals / changes / vectors
            |
    Python constructs policy + profile + journal (+ archive) program
            |
    FrameX: acceptance -> supersession/conflict -> current/derived view
            |
    +-- recall -> stored view/evidence -> ordinary agent context
    |
    +-- ask -> interpretation LLM -> separate FrameX router
                +-- exact: native query + Python rendering
                +-- steps: native query + Python ordering/rendering
                +-- episodes: native candidates + LLM selects message IDs
                +-- search: vectors -> top 20 -> MMR 8 -> reorder
                           -> native labels -> answer LLM
                -> citation-membership verdict -> returned answer/trace
                   (verdict does not gate delivery)

forget source -> SQLite active=0 + archive reset -> recomputed view
                (original records/vectors/history remain)

dream trigger / explicit force -> native archive eligibility + episode inputs
    -> optional episode LLM -> native episode acceptance
    -> archive + compare current snapshot -> commit or rollback
```

| Component | Responsibility and I/O | Decision owner and execution | Relevant files / trust boundary |
|---|---|---|---|
| Agent adapter | Request and proposed tool arguments -> admitted memory call | Agent LLM proposes; assistant policy grants; Python dispatches | `assistant.py:817–877`; `policies/assistant.fx:109–131`; `policies/dreamrag-actions-6.fx:7–33`. A grant permits an operation, not the truth of its content. |
| Message extraction | Speaker/text -> statement or step rows | LLM proposes; Python limits rows and coerces fields | `dreamrag_pipeline.py:362–410`; `prompts/dreamrag/extract-1.txt:1–8`. Model semantics cross into symbolic claims here. |
| Graph-text ingest | Text/schema -> graph facts with basis | LLM proposes; host validates strings; policy decides facts | `dreamrag.py:872–905`; `service.py:617–649`. This differs from message extraction in row limit, prompt, and schema context. |
| Journal and quote check | Source text and quote -> proposal with `quote_found` | Python checks substring and writes SQLite | `memory.py:241–252,303–400`; `dreamrag.py:363–423`. A verbatim substring is trusted evidence of occurrence only. |
| Schema/profile | People, slots, relations, derived rules -> program | Python generates rules; owner-approved extensions add derivations | `dreamrag.py:122–237`; `memory_rules.py:97–156,220–251`; `profiles/dreamrag/`. Open profiles name arbitrary things as `dr#Person`; relation domains/ranges derive additional types. |
| Acceptance and update | Journal/profile -> accepted, rejected, current, superseded, conflict | FrameX decides; Python queries and renders | `policies/dreamrag.fx:34–84`; `dreamrag.py:461–587`. Speaker and basis are recorded but do not rank ordinary facts. |
| Exact interpretation/router | Question -> kind/person/slot -> route/outcome | Interpretation LLM determines fields; FrameX maps those fields to routes | `dreamrag_pipeline.py:132–196`; `policies/dreamrag-route.fx:16–49`. A proof of a route does not validate the interpretation. |
| Exact answers | Current slot query -> values, sources, answer | FrameX derives facts; Python formats and scans proof for IDs | `dreamrag_pipeline.py:206–237`. No answer LLM, but an interpretation LLM is still used. |
| Procedures | Known procedure -> current version/steps | FrameX accepts and versions; Python orders steps | `policies/dreamrag.fx:64–84`; `dreamrag_pipeline.py:240–256`. Missing-step evidence is currently ignored during answering. |
| Retrieval | Question + eligible messages -> ranked passages | Python cosine, top-k, MMR, ordering; FrameX supplies labels | `dreamrag_retrieval.py:29–135`; `dreamrag_pipeline.py:284–319,425–440`. Default hash vectors are lexical, not semantic. |
| Citation/answer delivery | Answer JSON + shown/cited IDs -> verdict/trace | LLM supplies answer; FrameX checks membership; Python returns regardless | `dreamrag_pipeline.py:322–345`; `policies/dreamrag-route.fx:51–57`; `assistant.py:838–846`. No entailment check or rejection gate. |
| Forget | Source ID or requested value -> inactive source/recomputed memory | Python resolves sources and updates SQLite; FrameX recomputes consequences | `memory.py:403–459`; `memory_actions.py:85–122`. Logical exclusion, not physical deletion. |
| Consolidation | Pending messages/quiet time -> archive and episodes | FrameX decides due/input/archive/acceptance; LLM proposes episodes; Python compares snapshots and commits | `dreamrag.py:781–869`; `policies/dreamrag.fx:86–123`; benchmark `dream.py:61–151`. Application snapshot guard is stronger than benchmark consolidation. |
| Human inspection | Profiles, utterances, decisions, trace -> panel and readable exports | Python exports; browser renders and sends explicit controls | `dreamrag.py:733–758`; `static/memory.js:24–57,99–160,185–244`; `service.py:547–612`. Exports and traces are additional copies of private material. |
| Evaluation | Generated conversations/questions + extraction source + recordings -> grades/cost/timing | Generator defines gold; Python keyword/structured grader scores; recorded model calls replay | `evaluation/dreamrag/{dataset,datamemory,pipeline,llm,grade,bench,dream}.py`. Shared rules/core do not make benchmark loading equivalent to incremental application ingestion. |

### Lifecycle details and documented/implemented differences

**REMEMBER:** `remember_message()` calls extraction before committing the source, commits the message, then commits proposals independently. Quote occurrence is checked against full original text. Ordinary agent requests are recorded by recall with `me` as speaker when writing is allowed; separate `remember` actions add claims. `store_message()` stores hash embeddings immediately; provider vectors can be generated lazily. The native journal truncates raw message text to 2,000 characters when it has proposals, otherwise 500; stored quote checks were performed against the full original. Thus the executable mirror contains the host's quote-check assertion and quote, but not always enough original text to independently repeat the check.

**UPDATE:** functional slots use message-date strings as `validFrom`; later dates supersede, equal-date differing values conflict. Explicit day-only input and automatic microsecond UTC timestamps have different conflict behavior. Out-of-order messages can be ordered by supplied dates, but event time, validity intervals, source authority, confidence, and retraction operations are absent from the acceptance model. Multi-valued slots accumulate distinct values. Derived graph/age facts are profile rules; derived slots are not ordinary writable stored slots. Absence remains unknown rather than false.

**ANSWER:** model interpretation is mandatory in normal answering. Exact queries cover a known person's stored or declared derived slot. History/count/multi-hop/open questions without a matching current-slot representation go to search, or to unknown in rules-only mode. The episode selector picks message IDs, which can select multiple episodes belonging to the same message. Search retrieves at most eight passages from twenty candidates and adds only current/superseded/conflicted labels, not a complete authority/rejection model. An answer's proof certifies formal derivation/routing, with incomplete route-specific detail; citations certify at most membership in a Python-supplied shown set.

**FORGET:** source withdrawal recomputes ordinary and derived facts, excludes inactive sources from application search, and clears the archive so earlier live evidence can become current again. It withdraws the entire utterance, potentially removing unrelated claims and episodes too. It does not erase SQLite payloads, vectors, model contexts, old views, readable journals, or conversation messages. Existing task observations and history can still carry the old text. There is no persistent application answer-cache invalidation mechanism to audit because no dedicated answer cache was found in this path; stored tool replies/results and view snapshots are the relevant retained copies. Summary memory is a benchmark baseline, not a separate application memory store. Benchmark summaries and dream caches have no end-to-end user forgetting workflow.

**DREAM:** automatic recall invokes rules-only dreaming; explicit panel/CLI dreaming can request an episode model. Rules require 50 new messages and 60 quiet minutes. Archives preserve provenance and move obsolete/rejected proposals out of `dr#Memory`; raw utterances and vectors remain. Application snapshot equality checks current people, clarification, procedures, episodes, and withheld metadata before/after archiving. This does not prove historical-answer or retrieval-label equivalence for every future query. Mixed semantic/story messages are not episode inputs. A successful rules-only dream advances the pending boundary even though it generated no episodes.

### Existing benchmark evidence, not newly measured performance

The following values are read from `evaluation/dreamrag/runs/{S,M,L}_<strategy>_openai--gpt-6-luna.json`. Costs use the repository's price table; these are recorded/modelled costs, not money spent during this audit. Latency is the stored sum of model-call latency per question, then median; FrameX time comes from that historical run.

| Size | Strategy | Correct / abstained / wrong | USD / question | Recorded model latency median, ms | FrameX median, ms | Memory context median, estimated tokens |
|---|---|---:|---:|---:|---:|---:|
| S: 65 messages, 20 questions | full-history | 15 / 1 / 4 | 0.000226 | 2207.4 | 1.01 | 944 |
| S | summary | 15 / 2 / 3 | 0.000259 | 2471.5 | 0.99 | 1322 |
| S | similarity | 12 / 2 / 6 | 0.000081 | 1857.3 | 0.88 | 122.5 |
| S | rules | 10 / 8 / 2 | 0.000056 | 1801.6 | 3.05 | — |
| S | hybrid | 13 / 3 / 4 | 0.000081 | 2020.8 | 4.09 | 168.5 |
| M: 605 messages, 50 questions | full-history | 36 / 2 / 12 | 0.001302 | 2512.1 | 2.91 | 8345 |
| M | summary | 39 / 0 / 11 | 0.001077 | 2467.3 | 2.48 | 7762 |
| M | similarity | 20 / 10 / 20 | 0.000089 | 1971.8 | 0.89 | 101 |
| M | rules | 25 / 20 / 5 | 0.000057 | 1818.5 | 3.49 | — |
| M | hybrid | 31 / 8 / 11 | 0.000085 | 1940.3 | 4.63 | 134 |
| L: 6005 messages, 50 questions | full-history | 27 / 0 / 23 | 0.012083 | 3362.9 | 24.10 | 77341 |
| L | summary | 28 / 0 / 22 | 0.008061 | 3108.7 | 17.48 | 60093 |
| L | similarity | 18 / 10 / 22 | 0.000088 | 1790.5 | 1.17 | 98 |
| L | rules | 25 / 20 / 5 | 0.000056 | 1579.5 | 4.07 | — |
| L | hybrid | 29 / 10 / 11 | 0.000084 | 1747.5 | 6.71 | 146 |

Last-k results are S 3/10/7, M 5/35/10, L 5/36/9: cheap truncation loses coverage. Hybrid query cost stays small, but L hybrid journal loading took a recorded 3472.8 ms and used a raised **50,000,000-match** budget. S/M use the default budget. Comparing only query medians hides this setup difference.

Model/extraction sensitivity is measurable in existing M runs: hybrid gold extraction gives 31/8/11; seeded noisy extraction gives 23/10/17; recorded llama extraction with the same answer model also gives 23/10/17. Using llama as answer/interpreter with gold extraction gives 27/11/12. These are different interventions and must not be conflated. Model dreaming on M adds ten build calls and recorded USD 0.003519, yet the bundled aggregate remains 31/8/11, the same as no dreaming; this does not prove episodes are useless on other questions.

## C. Comprehensive findings inventory

### Category 1 — Memory quality

#### MQ-01 — Later rumours override first-person facts

**Type:** bug. **Severity:** High. **Status:** CONFIRMED, native probe and existing results. **Effort:** Small for a conservative self-report policy.

**Description/root cause/evidence:** `policies/dreamrag.fx:38–42,51–57` records `saidBy` but supersedes solely by person, slot, and time. Basis and speaker authority are not acceptance or precedence conditions. `evaluation/dreamrag/dataset.py:296–300` deliberately creates later wrong third-party claims.

**Example/actual:** a proposal from Alice's “I do not live in Bern” was followed by Bob's “Alice may live in Basel”; the native current value became Basel. Independently, M hybrid `q6` answers George lives in Fribourg from `u605`, while gold says Davos; all five rumour questions are wrong.

**Expected/impact:** preserve the subject's own authoritative statement, or expose an attributed unresolved report. Users receive confident false current facts with valid formal proofs.

**Fix:** define source-authority precedence, initially for personal mutable slots; rank self-reports over later third-party reports and expose rejected/secondary evidence. **Before/after test:** Alice self-report, later Bob rumour, then later Alice correction; only self-reports should control the current slot. **Regression risks:** legitimate authorised third-party updates, children/dependants, and delegated professional assessments need explicit exceptions rather than a universal speaker-equals-subject rule.

#### MQ-02 — Message time is treated as fact validity

**Type:** architectural limitation. **Severity:** High. **Status:** CONFIRMED by implementation. **Effort:** Medium.

**Description/root cause/evidence:** `policies/dreamrag.fx:38–42,51–57` copies utterance `saidAt` to `validFrom`. `dreamrag.py:295–298,403–405` stores date strings; `dreamrag_pipeline.py:371–372` allows mixed timestamp forms without UTC normalisation. No event date, valid-until, modality, or historical interval reaches these rules.

**Scenario/predicted behavior:** an extractor proposing `lives_in=Paris` for “In 2019 I lived in Paris” overwrites today's Bern when the message is newer. A future plan can do the same if proposed. Two day-only messages conflict, while two ordinary same-day requests usually supersede because microseconds differ. Offset-equivalent timestamps are compared as strings rather than instants.

**Expected/impact:** distinguish statement time, event time, and intention; current residence should not change from a historical recollection or future plan. Ordering and “same-day” behavior currently depend on input channel/format.

**Fix:** add assertion modality and normalised validity time, or conservatively reject historical/future proposals for current slots. **Before/after test:** current Bern, later historical Paris, future Basel, out-of-order updates and equivalent timezone timestamps. **Regression risks:** schema migration and old recordings; avoid silently reinterpreting all old timestamps.

#### MQ-03 — Multi-valued slots cannot retract individual values

**Type:** limitation. **Severity:** High. **Status:** CONFIRMED by rules and probe. **Effort:** Medium.

**Description/root cause/evidence:** supersession/conflict require `functional=true` in `policies/dreamrag.fx:51–59`. There is no negative or retract-value proposal. `profiles/dreamrag/dreamrag.json:1–35` makes likes, work affiliations, roles and response style multi-valued; dislikes is independent of likes.

**Example/actual:** “I like tea” followed by a noisy positive proposal from “I no longer like tea” leaves tea current. Even a correct extractor returning no positive row cannot remove the old preference. Adding tea to dislikes also has no exclusion rule.

**Expected/impact:** a correction should remove an obsolete preference while preserving other preferences. Stale tastes, jobs and response styles accumulate indefinitely.

**Fix:** add explicit, quote-backed retraction of a subject/slot/value, separate from deleting the whole source. **Before/after test:** likes tea and jazz, later stops liking tea; current list should contain jazz, with tea retained only as history. **Regression risks:** negation versus temporary dislike, multiple authorities, and retraction provenance.

#### MQ-04 — Retrieval cannot justify exhaustive counts, histories or lists

**Type:** limitation. **Severity:** High. **Status:** CONFIRMED by source and bundled failures. **Effort:** Medium.

**Description/root cause/evidence:** `policies/dreamrag-route.fx:18–29` has exact fact/list and procedure routes, but no symbolic history/count route. `dreamrag_retrieval.py:23,96–123` selects at most eight passages; `dreamrag_pipeline.py:299–319` asks the model to answer from them. Exact list queries return the accepted set, but cannot certify extraction completeness. Multi-hop questions work only if a profile already derives a queryable slot; arbitrary joins are not interpreted into symbolic queries.

**Example/actual:** M hybrid `q31` says Carol mentioned baking twice from `u40,u503`; gold is five. All five M count questions are wrong. `q26` returns Winterthur rather than Biel as Alice's previous residence. Rules-only honestly abstains on count/history/free questions.

**Expected/impact:** count the full eligible journal and order all relevant historical facts, or explicitly report partial evidence. A bounded sample currently becomes an authoritative total.

**Fix:** implement narrow native count and prior-value routes, with archive handling and clear completeness metadata; keep unsupported multi-hop questions unknown. **Before/after test:** more than eight repeats plus distractors, three moves, and a graph join with/without a derived slot. **Regression risks:** counting messages versus extracted rows, duplicate sources, speaker authority and withdrawn evidence.

#### MQ-05 — Incomplete and internally inconsistent procedures are delivered

**Type:** bug. **Severity:** High. **Status:** CONFIRMED by native/core probe. **Effort:** Small.

**Description/root cause/evidence:** `policies/dreamrag.fx:83–84` derives missing numbers, but `dreamrag_pipeline.py:243–255` checks only whether steps exist and whether different messages conflict. `policies/dreamrag-route.fx:42–44` has no missing-step gate. Conflicting texts at the same position within one message also do not trigger `procedureUnclear`, which checks distinct utterances at `dreamrag.fx:80–81`.

**Example/actual:** steps 1 “log in” and 3 “print” derive missing step 2, yet core returns `status=answered`, “To renew: log in, then print.” Its proof explains routing and the host's `stepsFound` assertion, not each step's acceptance.

**Expected/impact:** incomplete or contradictory instructions should ask for the missing/correct step. Skipping payment, verification or submission can make a procedure fail.

**Fix:** block the steps answer for gaps and multiple distinct texts at one current position; distinguish partial update from full version replacement. **Before/after test:** positions 1/3, duplicate position 1 with different texts, complete 1/2/3, and a later partial update. **Regression risks:** deliberately sparse numbering, repeated identical steps, and legitimate partial amendments.

#### MQ-06 — Benchmark birthday reasoning stops recurring after 2026

**Type:** bug in benchmark profile. **Severity:** Medium. **Status:** CONFIRMED by native probe. **Effort:** Small.

**Description/root cause/evidence:** `evaluation/dreamrag/dataset-profile.fx:30–31` compares today's full date to the stored birthday; `dataset.py:156–163,301–303` and `prompts/dreamrag/extract-1.txt:4` encode birthday as `2026-MM-DD`. The application's standard profile instead documents `MM-DD` and uses age rules. These are different contracts.

**Example/actual:** birthday `2026-12-10`, likes tea, today `2027-12-01` produces no gift idea in the dataset profile. The bundled fixed `2026-11-16` date never exercises this.

**Expected/impact:** annual birthdays remain relevant across years, with an explicit upcoming window. Fixed-date success overstates time-dependent correctness.

**Fix:** use month/day and derive the next occurrence; define leap-day and reminder-window policy. **Before/after test:** dates before/after birthday in two years, year-end rollover and February 29. **Regression risks:** changing extraction prompt/recording keys and confusing birth dates with annual birthdays.

#### MQ-07 — Independent age evidence produces multiple exact ages

**Type:** bug/consistency gap. **Severity:** Medium. **Status:** CONFIRMED by native probe. **Effort:** Medium.

**Description/root cause/evidence:** `profiles/dreamrag/age.fx:9–30` independently derives birth year from `born` and from `age_said` plus birthday. Slot-level conflicts in `policies/dreamrag.fx:55–61` do not detect contradictions across different inputs. Numeric ranges are not enforced in `memory.py:303–319`.

**Example/actual:** born=1990, stated age=20 on 2026-11-20, birthday=11-01, today 2026-12-01 yields `born_year=[1990,2006]` and `age_now=[20,36]`. An exact derived-slot answer can render both without a clarification conflict.

**Expected/impact:** inconsistent evidence should produce a conflict with its sources, rather than two values advertised as exact. Invalid ages/years also need domain validation.

**Fix:** derive an age-evidence conflict, gate exact derived values, and validate plausible numeric/date domains. **Before/after test:** consistent inputs, contradictory birth year/age, impossible negative age, leap-day policy. **Regression risks:** uncertain ages and inclusive age ranges should remain representable rather than falsely rejected.

#### MQ-08 — One accepted fact prevents episode extraction from the rest of a message

**Type:** limitation. **Severity:** Medium. **Status:** CONFIRMED by implementation. **Effort:** Medium.

**Description/root cause/evidence:** `policies/dreamrag.fx:103–106` excludes an entire utterance from `dreamInput` if it holds any accepted memory, step or episode. `dreamrag.py:787–799` sends only those eligible messages to the dream model.

**Scenario/actual policy:** “I live in Bern, and last summer I climbed Mount Fuji with my sister” gets a residence fact; its trip story is ineligible for episodes. The original message survives and search may retrieve it, so this is loss of structured episodic coverage, not physical loss of the story.

**Expected/impact:** unused narrative spans should remain eligible. Mixed messages receive poorer episodic recall than story-only messages.

**Fix:** initially allow episode extraction from mixed messages and deduplicate overlaps; eventually track covered spans. **Before/after test:** identical trip story alone and combined with a residence fact. **Regression risks:** redundant episodes, extra model cost and quota use, sensitive spans entering dream prompts.

#### MQ-09 — Rules-only dreams consume the pending episode window

**Type:** lifecycle bug. **Severity:** Medium. **Status:** HIGH CONFIDENCE from control flow. **Effort:** Small.

**Description/root cause/evidence:** `dreamrag.py:827–843` calculates new sources from the last change of kind `dream`, regardless of whether an episode model was used. `dreamrag.py:859–860` records that boundary after a rules-only dream too. Automatic recall uses rules-only dreaming at `memory.py:279–281`.

**Scenario/predicted behavior:** archive-only dream processes a story-only message; later “Dream now” with episodes gets no old pending input. Force bypasses the due threshold, not the new-message boundary. Stories remain in raw retrieval but never get that episode pass.

**Expected/impact:** archiving should not mark unprocessed episode work complete. Enabling episodes later should have an explicit backlog policy.

**Fix:** separate archive and episode checkpoints, advancing the latter only after a successful episode attempt. **Before/after test:** rules-only dream, then model dream with a scripted response; assert the earlier story is offered exactly once. **Regression risks:** duplicate episodes, failed model attempts, and whether empty extraction counts as processed.

### Category 2 — Trust & explainability

#### TE-01 — A quote's occurrence does not support the proposed meaning

**Type:** weakness. **Severity:** High. **Status:** CONFIRMED by native probe and implementation. **Effort:** Medium for conservative validation; Large for general entailment.

**Description/root cause/evidence:** `memory.py:330–331` computes `bool(quote) and quote in goal`; `policies/dreamrag.fx:38–42` accepts a known slot/subject with that flag. No relationship between value, subject and quoted meaning is checked. `memory.py:350–351` correctly states that this is not semantic entailment, but answer text can still say “from the rules.”

**Example/actual:** `lives_in=Bern`, quote “live in Bern”, source “I do not live in Bern” becomes current Bern. The same acceptance conditions permit an unrelated value with a genuine quote, or a wrong known subject. Procedures check quote occurrence but not whether the proposed step is entailed. Episode `detailInQuote` is lexical and does not establish that the selected quote answers the question.

**Expected/impact:** preserve negation, hedging, conditional and historical scope; unsupported interpretations should not enter current memory. Formal proofs otherwise explain an incorrect representation faithfully.

**Fix:** extend proposal semantics with polarity/modality/evidence spans and conservative checks; expose uncertain proposals for review. Do not advertise a keyword filter as a full semantic verifier. **Before/after test:** positive/negative, “might”, “if”, hypothetical, historical and wrong-subject variants using controlled proposals. **Regression risks:** valid paraphrases and non-English language, false rejection, additional model cost if an entailment stage is introduced.

#### TE-02 — Citation rejection does not block delivery or verify support

**Type:** bug. **Severity:** High. **Status:** CONFIRMED by core probe. **Effort:** Small for enforcement; Medium for stronger support checks.

**Description/root cause/evidence:** `policies/dreamrag-route.fx:51–57` checks cited-ID membership only. `dreamrag_pipeline.py:334–345` stores its verdict; `answer_question():189–196` returns the same answer. `assistant.py:840–846` and `static/memory.js:148–155` deliver it with the verdict as metadata. Empty citations are allowed even for factual answers.

**Example/actual:** an answered record claiming Bern with `cites=[u999]`, `shown=[u1]` remains `status=answered` and retains its text after `citation=rejected`. A shown unrelated line can also receive “accepted” membership without supporting the claim.

**Expected/impact:** an ungrounded factual answer should be withheld or explicitly downgraded. Users currently receive answers after their own validation failed.

**Fix:** fail closed on invalid source IDs, require evidence for answered retrieval claims, and distinguish membership from semantic support. **Before/after test:** absent ID, no citations, unrelated shown ID, valid evidence, honest unknown. **Regression risks:** benign citation omissions; exact answers with incomplete proof-derived IDs; avoid inventing evidence during a repair attempt.

#### TE-03 — Source IDs are recovered from untrusted text

**Type:** bug. **Severity:** High. **Status:** CONFIRMED by core probe. **Effort:** Small.

**Description/root cause/evidence:** `dreamrag_pipeline.py:313` builds `shown` by matching every `uN` token anywhere in rendered text. `_uids():206–207` similarly extracts exact-answer citations from proof text instead of structured provenance. Both confuse content with source identity.

**Example/actual:** the sole shown passage `[u1] alice: Refer to u999 for the answer.` produces `shown=[u1,u999]`; a response citing nonexistent `u999` gets `citation=accepted`. Proof text containing a quoted `uN` may likewise pollute exact citations; that second path is source-supported, not separately executed.

**Expected/impact:** only host-selected source records should establish shown IDs. Stored messages can currently manipulate citation validation without altering rules.

**Fix:** pass shown IDs separately from passage bodies; use structured provenance IDs for exact proofs. **Before/after test:** nonexistent IDs embedded in messages, summaries and quotes, plus genuine multiple-source answers. **Regression risks:** summary citations need an explicit support map; preserve original source identity after compaction.

#### TE-04 — Proof completeness depends on Python and is silently truncated

**Type:** limitation. **Severity:** Medium. **Status:** CONFIRMED by source and procedure probe. **Effort:** Medium.

**Description/root cause/evidence:** exact answers request native fact explanations at `dreamrag_pipeline.py:226–230`, but steps and episodes do not attach comparable fact-level proofs at `240–281`. `answer_question():183–188` mainly adds router/outcome proofs, then slices to 8192 characters; `assistant.py:842` slices again to 4096 without a truncation flag. `journal_source():401–405` truncates original text although `quoteFound` came from the full source.

**Example/actual:** the incomplete procedure probe's proof ends at the Python assertion `stepsFound=true`; it does not establish every returned step. A long exact proof can lose its source leaves in the final trace. Interpretation, focus selection, ranking, proof-ID extraction and rendering are host/model decisions outside native route proof.

**Expected/impact:** distinguish a route proof, a fact proof and a host assertion; flag omitted content and provide stable source access. A developer may otherwise believe a displayed “proof” validates more than it does.

**Fix:** return structured proof references, route-specific supporting fact proofs, truncation flags, and an explicit scope statement. **Before/after test:** multi-source derivation longer than both limits and a procedure/episode with rejected proposals. **Regression risks:** trace size, privacy exposure through raw evidence and extra explain-query cost.

#### TE-05 — Symbolic provenance and unknown/conflict states are real strengths

**Type:** strength. **Severity:** Low. **Status:** CONFIRMED by source, tests and replay. **Effort:** Small to preserve.

**Description/root cause/evidence:** `policies/dreamrag.fx:44–61` derives rejection reasons and clarification; missing facts remain unknown in the open-world program. `dreamrag_pipeline.py:210–237` uses native values and explanations for exact answers rather than generating them with an answer model. `memory_actions.py:132–174` supports explain/why-not with scope text. This is more than a decorative natural-language rationale.

**Example/actual:** current Bern cites its source; same-time contradictions produce clarification; never-stated preferences return unknown. Nine selected existing tests and the S replay exercise these mechanisms.

**Expected/impact:** preserve derivation and distinguish absent evidence from falsehood. This reduces unsupported negative answers and helps reviewers locate the precise acceptance rule.

**Fix/opportunity:** retain this design while adding the checks in other findings; label acceptance as policy acceptance rather than verified truth. **Before/after test:** unknown, explicit conflict, later correction and derived proof must keep their distinctions. **Regression risks:** closing predicates or changing authority can accidentally turn unknown into false or hide provenance.

#### TE-06 — The grader rewards unsupported and semantically wrong answers

**Type:** evaluation bug. **Severity:** High. **Status:** CONFIRMED by isolated Python probes. **Effort:** Small for strict structured grading; Medium for richer gold contracts.

**Description/root cause/evidence:** `evaluation/dreamrag/grade.py:34–74` accepts keywords or supplied values without evaluating negation or citations. Current text fallback at line 50 accepts a matching location anywhere. List fallback at 58 only looks for wanted items and ignores extras. Gift/free/procedure checks accept ordered or unordered keyword occurrence. Conflict questions use hidden-world gold residence (`dataset.py:333–335`) although contradictory visible evidence can warrant abstention.

**Example/actual:** all received “correct”: “Alice does not live in Bern” for Bern; values Bern with rejected citation; “Tea and cyanide” for a tea-only list; “Never give tea”; “No trip to Paris is planned”; “Do not pay; never submit” for pay/submit. These are controlled grader results, not claims that bundled answers contain these exact errors.

**Expected/impact:** separate answer correctness, supportedness, citation membership and appropriate conflict abstention. Current scores can be gamed and can under-credit safe conflict behavior.

**Fix:** require typed structured values for deterministic categories, reject extra/contradictory content conservatively, and report grounding and conflict-policy metrics independently. **Before/after test:** each six adversarial records above, valid paraphrases, correct values paired with opposite answer text, and true conflict abstention. **Regression risks:** old scores cease to be comparable; retain versioned grading and rescore old runs into new reports without overwriting them.

### Category 3 — Performance & cost

#### PC-01 — Pairwise update rules and repeated full projections dominate growth

**Type:** scalability weakness. **Severity:** High. **Status:** CONFIRMED source structure and historical results; complexity is an estimate. **Effort:** Medium.

**Description/root cause/evidence:** `policies/dreamrag.fx:51–57,76–81` joins memories/steps pairwise; worst-case candidate work grows quadratically within relevant groups (engine indexing can reduce actual work). `dreamrag.py:497–545` opens a session, loads all program text, queries each person/slot and explains current claims. `memory.py:335,349,386,398` projects then exports; `export():739–740` projects again. `answer():420,444–445` projects, then opens and loads another session.

**Example/actual:** historical L hybrid load is 3472.8 ms with 50,000,000 matches versus M 93.6 ms with default matches. `datamemory.py:36–48` explicitly documents the default-budget failure on L. No new L timing was measured.

**Expected/impact:** reuse stable native state and avoid recomputing the same view/proofs for every row/export. Default resource limits can stop large sessions; small benchmark query medians conceal ingestion cost.

**Fix:** first reuse a computed view/evidence for export, batch ingestion transactions/projections, and request proofs on demand; only then optimise rules or maintain an incremental session. **Before/after test:** fixed offline batches of repeated updates, asserting identical values/conflicts/provenance and fewer session loads. **Regression risks:** stale state after withdrawal, time changes and approved rules; changing match budgets is not itself an algorithmic fix.

#### PC-02 — Retrieval scans and decodes the full vector store

**Type:** scalability limitation. **Severity:** Medium. **Status:** CONFIRMED by implementation; no fresh scale timing. **Effort:** Small/Medium.

**Description/root cause/evidence:** `dreamrag.py:326–337` loads every profile vector, including vectors for inactive sources before selecting requested ones. `dreamrag_retrieval.py:96–108` computes all dot products and sorts all passing scores: approximately O(Nd + N log N), with O(Nd) resident vector data. Naive MMR at `111–123` is O(C P² d); C=20 and P=8 bound it here. Hashing at `29–50` is lexical ASCII token/trigram matching and has collisions, not semantic similarity.

**Scenario/predicted behavior:** withdrawing most of a large profile still decodes retained vectors. Repeated search questions rescan them. Paraphrases without overlapping words can be missed; languages outside the tokenizer are poorly represented. These recall limits are expected properties, not measured multilingual accuracy claims.

**Expected/impact:** fetch only eligible vectors and label the default retrieval capability honestly. Memory, latency and recall suffer as the journal grows.

**Fix:** SQL-filter requested active sources, use a bounded top-k heap, cache validated vectors by revision/embedder and benchmark lexical recall before adding a new embedding dependency. **Before/after test:** many inactive sources with identical selected hits; synonym/diacritic probes reported separately from speed. **Regression risks:** changed tie/order can invalidate recorded answer keys and alter quality.

#### PC-03 — Nested memory model calls bypass the main usage accounting path

**Type:** cost-control weakness. **Severity:** High. **Status:** HIGH CONFIDENCE from adapters and rule inputs. **Effort:** Medium.

**Description/root cause/evidence:** `assistant.py:838–846` invokes a separate interpretation/answer pipeline inside one tool execution. `dreamrag_pipeline.provider_caller():80–85` returns call tokens in trace receipts; it does not reserve or charge the task ledger. Cumulative usage at `assistant.py:1118–1130` includes only planning/delegation receipts; main budget rules read `_praxis_plan` usage in `policies/assistant.fx:29–37`. `dreamrag_retrieval.embed():84` discards provider embedding usage. Direct service memory routes at `service.py:651–693` have no task-level token/cost limit.

**Scenario/predicted behavior:** a budgeted agent step calls `ask_memory`, spending interpretation plus search-answer calls and possibly embeddings beyond its planning receipt. An exact question still needs one interpretation call; repeated identical questions have no interpretation cache. No paid scenario was executed.

**Expected/impact:** all nested calls should share the task's spend limits and receipts. Users cannot infer total memory cost from the main agent count.

**Fix:** charge/reserve nested usage centrally, preserve embedding receipts and expose per-operation totals; optionally add deterministic parsing for narrow questions. **Before/after test:** scripted nested usage with a tiny budget, missing usage, and exact versus search routes. **Regression risks:** double counting, different models/prices, unknown usage must not become zero.

#### PC-04 — Benchmark costs and timing omit substantial work

**Type:** evaluation weakness. **Severity:** Medium. **Status:** CONFIRMED by source and stored outputs. **Effort:** Small/Medium.

**Description/root cause/evidence:** `bench.py:102–134` totals graded question calls and a separate build-call list, not extraction costs or all embedding costs. Missing costs contribute zero to per-question mean at line 110, though `cost_missing` is separately reported. `pipeline.py:233–236` times index search before MMR/reordering; `answer_question():159` starts after interpretation, so some native setup is excluded. `llm.py:130–135` replays historical model latency; replay wall time is not live latency. Summary baseline stacks all 50-message summaries (`pipeline.py:178–188`) rather than enforcing a fixed-size memory.

**Example/actual:** M recorded LLM extraction run reports build cost zero although an extractor produced 605 message records; M model-dream cost is a separate build cost. L summary median context is 60,093 estimated tokens. Low hybrid query cost does not include incremental application ingestion/projection cost.

**Expected/impact:** report ingestion, extraction, embeddings, build, query and amortised totals separately; distinguish replay CPU time from recorded latency and estimated prices. Metrics currently invite unfair scaling/cost comparisons.

**Fix:** include all receipts and stage timers, preserve unknown totals, and display amortisation assumptions and context limits. **Before/after test:** synthetic receipts with extraction/embedding/unknown cost plus a deterministic timed MMR wrapper. **Regression risks:** dashboard/schema compatibility and erroneous double-counting of reused recordings.

#### PC-05 — Cache identities omit inputs that can change results

**Type:** reproducibility bug. **Severity:** Medium. **Status:** CONFIRMED by key construction; stale-output scenario HIGH CONFIDENCE. **Effort:** Small.

**Description/root cause/evidence:** benchmark `Embedder.vectors()` at `pipeline.py:70–88` caches by message/query ID, not text hash. Query identity is `q:<folder>:<qid>` at line 233. `dream.inputs_hash():154–161` covers journal, selected code/rules/model, but not vocabulary, meta today, engine fingerprint or all episode parsing code. `load_or_build():171–174` trusts that key's cached result.

**Scenario/predicted behavior:** change the text of an existing question ID and reuse the wrong neural query vector; change a dataset vocabulary/engine while a dream cache remains accepted. Fixed bundled datasets reduce exposure but custom before/after experiments are precisely where inputs change.

**Expected/impact:** cache hits should imply identical relevant inputs. Otherwise quality differences can be artefacts of stale caches.

**Fix:** include text and dataset/schema/engine/prompt/code fingerprints as appropriate, and validate cached manifests. **Before/after test:** same ID with changed text, changed person vocabulary and changed engine identity. **Regression risks:** invalidating existing caches causes offline misses; report them without silently making live calls.

### Category 4 — Robustness

#### RO-01 — Structurally invalid model objects can become successful answers

**Type:** bug. **Severity:** High. **Status:** CONFIRMED by Python probe. **Effort:** Small.

**Description/root cause/evidence:** `take_answer():322–331` treats any dictionary as an answer, defaults unknown/missing status to `answered`, stringifies arbitrary values and silently truncates fields/lists. `interpret():135–142` stringifies fields but does not enforce `KINDS`; malformed interpretations fall through routes. `remember_message():378–403` filters row objects but coerces their fields to strings. No required output schema is supplied by `provider_caller()`.

**Example/actual:** `{}` produces `status=answered`, `outcome=answered`, empty answer. A null value can become literal text `None`; excessive answers/lists can be silently cut. Non-dictionary output is correctly marked error, so malformed object handling is the gap.

**Expected/impact:** missing, mistyped, contradictory or oversized fields should cause a typed validation error, with no unsupported success or destructive update. Weak extractors can corrupt good state through one accepted wrong row.

**Fix:** validate required fields, enum, list/string element types and bounds before storing/delivering; return recoverable validation errors. **Before/after test:** `{}`, invalid enum, null/dict field, mismatched answer/values, oversized list and valid unknown. **Regression risks:** stricter validation will expose previously tolerated recordings; preserve explicit repair/failure semantics.

#### RO-02 — Date syntax validation admits impossible dates

**Type:** bug. **Severity:** Medium. **Status:** CONFIRMED regex/search probes; full ingest failure chain HIGH CONFIDENCE. **Effort:** Small.

**Description/root cause/evidence:** `dreamrag_pipeline.py:371–372` checks regex shape only; `dreamrag_retrieval.py:92–104` later uses `date.fromisoformat`. Some time strings allowed by the regex are not valid ISO timestamps. `age.fx` date built-ins can also receive invalid birthday data.

**Example/actual:** `2026-99-99` passes the ingestion regex; retrieval with a forgetting strength raises `ValueError: month must be in 1..12`. Impossible dates and mixed offsets can affect ordering before that exception.

**Expected/impact:** reject invalid input before extraction/storage, with a field-specific error. A stored bad date should not take down an unrelated question.

**Fix:** parse calendar/timestamp values, normalise timezone-aware instants, distinguish day-only input, validate birthday domains. **Before/after test:** invalid month/day/leap date, valid leap day, UTC/offset variants and a profile with forgetting enabled. **Regression risks:** older permissive date forms and the intended same-day conflict semantics.

#### RO-03 — Initialisation and rule edits silently drop profile settings

**Type:** bug. **Severity:** High. **Status:** CONFIRMED in-memory probes. **Effort:** Small.

**Description/root cause/evidence:** `memory._initialize_dreamrag():77–80` calls `dreamrag.schema()` without fallback/embedder/forgetting settings. `memory_rules.with_block():135–141` and `without_block():144–156` additionally omit procedures. The schema constructor supports all these fields at `dreamrag.py:168–189`.

**Example/actual:** initialising a schema with contextual fallback, `test/model` embedder, and 30-day forgetting drops all three. Adding a rule to a stored schema also drops its explicit procedure allow-list. Settings revert to strict/hash/no forgetting/open procedures.

**Expected/impact:** adding a rule should preserve unrelated configuration and admission restrictions. Silent changes alter retrieval behavior and which procedures can be proposed.

**Fix:** preserve all known schema fields on reconstruction; use one explicit round-trip path with tests. **Before/after test:** initialise, apply and remove a rule with every optional setting present; assert equality except intended extension/derived fields. **Regression risks:** migration of existing profiles and accidentally accepting unknown unvalidated fields.

#### RO-04 — The main application and test imports are incompatible with Windows

**Type:** platform limitation. **Severity:** Medium. **Status:** CONFIRMED execution failure. **Effort:** Medium/Large for full portability; Small for honest diagnostics.

**Description/root cause/evidence:** `src/framex_agents/runtime.py:4` unconditionally imports Unix `fcntl`; process handling also uses `pass_fds` and `os.killpg` at `517,553`. `tests/test_dreamrag.py:18` imports runtime, so collection fails before its tests. Tests also name `.venv/bin/framex` without `.exe`; setup scripts require POSIX shell.

**Example/actual:** importing the agent test module with existing Windows Python raises `ModuleNotFoundError: No module named 'fcntl'`. The benchmark and direct memory/rule modules can run with the existing `.exe`, which allowed the read-only checks here.

**Expected/impact:** either support Windows with tested primitives or state a supported execution environment and fail clearly. This machine cannot execute the full application suite as supplied.

**Fix:** document platform support first; if Windows is required, isolate locking/process differences and supply Windows engine discovery. **Before/after test:** import/CLI smoke and lock/process tests on supported OSes. **Regression risks:** weakening locking or subprocess isolation; this audit did not attempt a workaround.

#### RO-05 — Stored-message prompt injection remains a model-level hypothesis

**Type:** weakness. **Severity:** Medium. **Status:** HYPOTHESIS for induced model behavior; source exposure CONFIRMED. **Effort:** Medium.

**Description/root cause/evidence:** `dreamrag_pipeline.py:314–317` embeds raw message text with question and memory into a prompt; `dreamrag.py:798–799` sends raw stories for dreaming. `prompts/dreamrag/answer-1.txt` gives behavioral constraints but message text has no separately enforced semantic boundary. Symbolic grants prevent stored text from directly becoming a new tool/rule, which limits impact.

**Scenario/predicted behavior:** a stored passage instructing the answerer to ignore the question, fabricate values or quote unrelated material may influence an answer/dream model. No live model was asked to obey such text. TE-03 demonstrates a separate deterministic source-ID manipulation without relying on model compliance.

**Expected/impact:** retrieved messages should be evidence, never instructions; generated text must remain checked. Answers, episode choices and factual extractions could be manipulated.

**Fix:** separate source data structurally, reinforce evidence-only contracts, validate results, and add offline adversarial recordings when authorised. **Before/after test:** scripted injected passages test host boundaries; a future controlled model evaluation measures susceptibility separately. **Regression risks:** prompt changes invalidate recordings; delimiters alone do not prove resistance.

#### RO-06 — Message ingestion lacks idempotency and batch atomicity

**Type:** robustness weakness. **Severity:** Medium. **Status:** CONFIRMED control flow; crash scenario HIGH CONFIDENCE. **Effort:** Medium.

**Description/root cause/evidence:** `remember_message():380–388` creates a fresh UUID and commits a new source; `393–407` then commits each row via `remember()`/`remember_step()`. Refused rows are reported, but an unexpected exception leaves prior rows committed and prevents a normal full result. Source uniqueness is `(profile,task)` in `memory.py:32–39`; each message invocation gets a new task ID.

**Scenario/predicted behavior:** retrying the same panel/CLI import after a lost response creates a second source. A failure on row three leaves the source and earlier rows stored. Repeated statements distort counts and same-date procedures can become unclear despite identical content.

**Expected/impact:** retries should recover a stable receipt, and partial admission should be explicit. Ordinary task tool-intent replay is stronger and should not be confused with direct message-import idempotence.

**Fix:** accept an operation ID, journal row results, and use a deliberate batch transaction or resumable batch receipt. **Before/after test:** same operation twice, failure after first row, lost response after commit, distinct genuinely repeated utterances. **Regression risks:** intentional repeats must not be deduplicated merely by identical text; do not roll back an already dispatched paid call as if it never happened.

#### RO-07 — Active limits do not provide bounded lifetime storage or recovery

**Type:** limitation. **Severity:** Medium. **Status:** CONFIRMED by implementation. **Effort:** Medium.

**Description/root cause/evidence:** `dreamrag.py:35–48` sets claim/step/episode/request bounds. Claim admission counts forgotten proposals, excluding archives (`memory.py:320–326`); episode room counts all proposed episodes (`dreamrag.py:794–802`). `memory.py:268–269` stops automatic request recording after 512 sources, while `_source()` and direct message ingestion can continue. `dreamrag.project():475,585–586` still reads all utterances and rejects a view over 64 KiB.

**Scenario/actual policy:** after many withdrawals, claim quota can remain exhausted. A rules-only dream does not free forgotten rejected proposals because archive eligibility requires active source. After 512 requests, automatic episodic capture silently stops while other operations can keep growing storage. A rich but valid view can make recall fail until the user changes scope.

**Expected/impact:** clear capacity feedback, consistent limits and a recovery/retention policy. Bounded active claims do not imply bounded SQLite, exported journal or vector memory.

**Fix:** separate active quotas from retained audit quotas, communicate recording suspension, and provide explicit maintenance controls. **Before/after test:** quotas after forget/reset, 512th/513th request, rejected episode saturation and a 64-KiB view. **Regression risks:** deleting audit evidence, reactivating archived claims above limits, and silently omitting necessary facts to fit a view.

### Category 5 — Privacy & control

#### PR-01 — Forgetting retains original text, vectors and snapshots

**Type:** privacy limitation. **Severity:** High. **Status:** CONFIRMED in-memory SQLite probe and code. **Effort:** Large for complete erasure; Small for precise labelling.

**Description/root cause/evidence:** `memory.forget():422–433` changes `active` and clears archive metadata but does not delete source/claim/vector/view payloads. `dreamrag.export():742–753` retains original journal material and explicit forgotten-source records. `memory_views` stores full view/evidence at `memory.py:288–289`; `service.message():518–528` continues exposing stored results.

**Example/actual:** after forgetting a health source, `active=0` but the exact original text and its vector row remain. Recomputed symbolic inference and application search exclusion are useful, but this is not physical removal. Prior model-provider copies are also outside the local withdrawal operation.

**Expected/impact:** give users an accurate distinction between “withdraw from inference” and “erase retained data,” with an inventory of retained copies. Private facts remain recoverable by someone with local state/export access.

**Fix:** retain withdrawal as an auditable operation; design a separate explicit purge with source lineage covering DB tables, snapshots, exports, task/history data, WAL/backups and provider-retention limits. **Before/after test:** unique secret marker across all local stores before and after withdrawal versus purge. **Regression risks:** loss of audit/replay guarantees, backups and shared-source facts; do not claim forensic erasure based on a single SQL DELETE.

#### PR-02 — Withdrawn information is still supplied through conversation history

**Type:** bug relative to user-level forgetting expectations. **Severity:** High. **Status:** CONFIRMED inclusion control flow; re-learning outcome HIGH CONFIDENCE.

**Description/root cause/evidence:** `conversation_context.build():55–72` records `memory_source_withdrawn` in a manifest but still appends the old request and answer, in full or excerpt. `model_view():89–95` exposes the flag but does not redact text. `context.py:158–160` retains original turns and non-memory observations; `_praxis_ask_memory` results are not among the two excluded historical memory tools at `context.py:101–108`. DreamRAG deliberately permits continuing after external revision changes at `memory.py:159–163`.

**Scenario/predicted behavior:** a user forgets a fact then continues the same conversation; the old utterance or a prior memory answer remains model-visible. A model can repeat it or propose it again from later user wording. Fresh application retrieval correctly excludes inactive sources; that does not remove this alternate path.

**Expected/impact:** an inference-withdrawal promise should specify whether old conversation text is still used, and a privacy-oriented forget should remove/redact its context paths. A flag is insufficient enforcement.

**Fix (Medium):** link withdrawals to conversation/task spans and cached observations, then redact or fence continuing tasks; keep audit-only records outside model context. **Before/after test:** forget, continue conversation, inspect exact prepared prompt for a unique marker; also test a suspended task and previous `ask_memory` reply. **Regression risks:** losing unfinished obligations, over-redacting unrelated text from the same source, and stale pinned contexts.

#### PR-03 — Sensitive-slot filtering is bypassed by conflicted or unstructured text

**Type:** bug. **Severity:** High. **Status:** CONFIRMED core + in-memory SQLite probe. **Effort:** Small for conservative source filtering; Medium for complete classification.

**Description/root cause/evidence:** `dreamrag.project():548–558` marks a sensitive pair withheld only if a claim is **current** and absent from the visible view. `dreamrag_pipeline.answer():424–427` removes candidate sources only through that withheld set. Conflicted claims are not current. Raw sensitive messages with no recognised sensitive claim, and episode material, have no equivalent comprehensive classification. `mentioned():265–275` is a name heuristic, not access control; shared first-name prefixes can focus multiple entities.

**Example/actual:** in a permitted custom profile with a single-valued sensitive health slot, Alice's conflicting same-date diagnoses alpha and beta yield `withheld=[]`. Asking “Any health news?” without naming Alice puts both diagnoses in the scripted answer model's input. The bundled default profile uses multi-valued health; the reproduced conflict case uses the custom single-valued setting. Unextracted sensitive text is an additional source-filter gap independent of cardinality. No live provider was used.

**Expected/impact:** sensitive material should be filtered before any outbound model prompt regardless of current/conflict/superseded state. This is a direct privacy exposure path, not only a UI display problem.

**Fix:** conservatively classify/filter sources from all sensitive proposals independent of verdict, cover episodes and unstructured text, and centralise the decision for retrieval/dreaming/proofs. Treat focus as a presentation policy unless actual user authorisation is defined. **Before/after test:** current, superseded, conflicted, rejected and unextracted sensitive text; mixed sources; two people with the same first name; no provider call may receive a blocked marker. **Regression risks:** false positives suppress useful non-sensitive text in mixed messages; explicit naming currently authorises display by design and is not strong consent.

#### PR-04 — Agent forgetting cannot target an archived value

**Type:** bug. **Severity:** High. **Status:** CONFIRMED source-selection logic; full agent execution unavailable. **Effort:** Small/Medium.

**Description/root cause/evidence:** `memory_actions.forget():92–95` restricts source selection to IDs in `evidence['accepted']`. Archived claims are omitted from live claims before deriving acceptance at `dreamrag.project():470–473,501`. They remain in rows, original messages and vector retrieval. The owner can still use the source-level panel; the agent value-based action cannot find them.

**Scenario/actual logic:** Alice moves from Zurich to Bern, dreams archive Zurich, then asks “Forget that I lived in Zurich.” The agent action finds no accepted Zurich claim and refuses, even though the retained historical utterance is retrievable. Forgetting latest Bern also clears the archive and may reactivate older live Zurich evidence.

**Expected/impact:** users should be able to withdraw historical as well as current evidence and understand what older value returns. Consolidation changes delete capability unexpectedly.

**Fix:** resolve historical matching sources from live, rejected and archived provenance with explicit confirmation of scope; withdraw the source, not just archive metadata. **Before/after test:** move/dream/forget-old, forgotten latest value with an older source, and a source containing two facts. **Regression risks:** broad source deletion removes unrelated claims/episodes; historical matches may require clarification.

#### PR-05 — Explicit profile/grant boundaries and recomputation are useful controls

**Type:** strength. **Severity:** Low. **Status:** CONFIRMED by code and selected native checks. **Effort:** Small to preserve.

**Description/root cause/evidence:** `assistant.py:833–855,869–872` checks selected DreamRAG profile and operation grants. `service.py:657–660,672–673,683–687` checks principal profile access and write ceilings for ingestion/dreaming. Queries and vectors are keyed to a profile. `memory.py:422–425` withdrawal disables evidence and resets derived archive state; acceptance rules require active sources. `memory_rules.py:118–128` forbids imports/external operations and requires new derived-slot heads; owner decides application at `service.py:577–590`.

**Example/actual:** a fresh exact query does not derive a forgotten source's claim; fresh application search filters inactive utterances. A model cannot make a new executable tool merely by placing text in memory. These controls are meaningful despite the alternate exposure paths above.

**Expected/impact:** preserve opt-in memory and separation of memory permissions from file/tool grants. This limits unintended writes and supports inspection/correction. It is not multi-user authentication: `service_http.py:1–4,30–37` explicitly serves one local owner on loopback without sign-in; do not deploy as a shared network service on the assumption that profile IDs establish identity. Subjects' consent to third-party storage is not represented by the schema.

**Fix/opportunity:** keep grants and recomputation tests; document local-owner scope and add subject/consent policy only if required. **Before/after test:** inaccessible profile, no write grant, cross-profile vector query, withdrawn support removing a derived fact, and rule proposal pending owner application. **Regression risks:** accidental broadening during convenience features, or wrongly treating speaker/name strings as authenticated users.

### Category 6 — UX / UI

#### UX-01 — An unrelated memory conflict blocks the whole agent task

**Type:** UX/availability weakness. **Severity:** Medium. **Status:** CONFIRMED rules and existing test coverage. **Effort:** Medium.

**Description/root cause/evidence:** `memory.recall():296–300` aggregates every selected-profile conflict into one flag. `policies/assistant.fx:111–131` then permits only clarification/blocked and, if writable, remember; unrelated work is unavailable. `tests/test_dreamrag.py:196–206` intentionally tests asking before any other work.

**Scenario/actual policy:** Alice has a disputed residence; a request to explain a receipt or ask Bob's independent preference gets diverted to resolving Alice. An unrelated third-party statement can therefore obstruct normal work.

**Expected/impact:** block only decisions depending on the conflicting slot, while exposing the conflict for relevant questions. Global clarification creates avoidable friction and a denial-of-service-like failure mode within the profile.

**Fix:** scope conflict gates to requested entities/slots or allow explicitly independent work; keep strict behavior for actions that depend on disputed data. **Before/after test:** unrelated request proceeds, residence question clarifies, correction resolves conflict. **Regression risks:** hidden dependencies through derived rules and unsafe actions based on stale conflicting facts.

#### UX-02 — The trace exposes internals without enough actionable interpretation

**Type:** improvement opportunity. **Severity:** Low. **Status:** CONFIRMED UI/source inspection. **Effort:** Small.

**Description/root cause/evidence:** `static/memory.js:148–155` shows raw route/outcome, bare `uN` sources, interpretation key/value pairs, citation verdict and a raw proof. `dreamrag_pipeline.py:229,235,237,255` uses raw slot IDs and generic unknown/conflict messages. This panel does not resolve its source IDs into supporting quotes next to the answer. `static/memory.js:9–12` also maps an older quote-error wording while current rules say “quote not found in the message.”

**Scenario/actual display:** “Dana lives_in: Bern (from the rules)” plus `accepted` can sound truth-verified; “The memory does not say” offers no distinction between absent extraction, unknown entity, withheld data and a schema gap. Procedures with a detected gap can look complete (MQ-05).

**Expected/impact:** users should know what the verdict certifies, inspect actual evidence, and receive a next action. Raw proof details are valuable for developers but hard to interpret for users.

**Fix:** friendly slot labels, source quote cards, explicit “membership only” citation text, machine-readable reason codes and contextual correction/clarification controls. **Before/after test:** render unknown, conflict, withheld, rejected citation and tool error with different next steps. **Regression risks:** hiding uncertainty behind a friendly paraphrase; translation coverage and privacy in expanded source cards.

#### UX-03 — The memory panel and offline explorer support real inspection

**Type:** strength. **Severity:** Low. **Status:** CONFIRMED code inspection; UI not launched. **Effort:** Small to preserve.

**Description/root cause/evidence:** `static/memory.js:24–57,99–160,206–244` shows utterances/proposals, supports source withdrawal, reveals traces and explains retained records before reset. `dreamrag.export():733–758` produces readable executable mirrors and decisions. `evaluation/dreamrag/explore.py:21–63` provides a read-only result comparison interface. The deterministic recordings support developer reproducibility.

**Example/actual capability:** the owner can inspect a rejected memory, withdraw a whole utterance and see a new view; compare benchmark answers and citations. The UI explicitly says reset is not secure deletion. No browser accessibility/layout test was executed here.

**Expected/impact:** preserve this transparency and explicit destructive-operation feedback. It makes the architecture reviewable and avoids silently hiding rejection decisions.

**Fix/opportunity:** add safe evidence links, copyable reproduction metadata and the clearer verdict semantics in UX-02. **Before/after test:** rejected proposal and withdrawal remain visible with accurate state; reset wording continues to disclose retention. **Regression risks:** accidentally exposing sensitive excerpts or removing audit context during UI simplification.

#### UX-04 — Recording the new request defeats the automatic quiet-time trigger

**Type:** bug. **Severity:** Medium. **Status:** CONFIRMED in-memory SQLite/native probe. **Effort:** Small.

**Description/root cause/evidence:** `memory.recall():269–281` records the arriving request before calling dream. `dreamrag.dream():829–833` computes quiet time from the latest source creation, now that new request. Ordinary writable tasks with source count below 512 reset quiet time to zero at the only automatic check. Read-only tasks or a full recording quota can behave differently; force/manual dreaming still works.

**Example/actual:** fifty messages created two hours earlier give `dream_due=true` when queried before arrival. After normal writable recall stores request 51, no dream change is recorded. The policy threshold is correct; the host call order makes it ineffective in this path.

**Expected/impact:** an idle-period consolidation should run before processing the first new message, or on a separate idle event. Users are told memory dreams automatically, yet the common path can starve it.

**Fix:** assess due state before adding the arriving utterance, preserving a consistent transaction boundary. **Before/after test:** 50 old messages + 120 quiet minutes + new writable task; expect one dream, then normal recording; also test 49 messages and 30 quiet minutes. **Regression risks:** race conditions with simultaneous tasks, processing the new request twice, and latency on first request after idle.

## D. Prioritised findings table

Ranking weighs privacy, user-visible correctness, reliability, and feasible fixes. “C” means CONFIRMED; “HC” HIGH CONFIDENCE; “H” HYPOTHESIS. Some confirmed entries are direct implementation evidence rather than end-to-end execution, as specified above.

| ID | Category | Finding | Severity | Confidence | Effort | Proposed fix |
|---|---|---|---|---|---|---|
| PR-03 | Privacy & control | Sensitive facts bypass filter | High | C | Small/Medium | Filter source sensitivity before every model prompt |
| PR-02 | Privacy & control | Forgotten words stay in history | High | C / HC re-learning | Medium | Redact/fence history and old observations |
| TE-02 | Trust & explainability | Citation failure does not stop answer | High | C | Small | Gate delivery and label membership scope |
| MQ-01 | Memory quality | Rumours overwrite self-reports | High | C | Small | Explicit authority precedence |
| TE-01 | Trust & explainability | Verbatim quote is not entailment | High | C | Medium/Large | Polarity/modality and conservative semantic checks |
| TE-03 | Trust & explainability | Content invents shown source IDs | High | C | Small | Carry IDs as trusted metadata |
| PR-04 | Privacy & control | Archived value cannot be forgotten by agent | High | C source | Small/Medium | Resolve sources across archive/history |
| MQ-05 | Memory quality | Missing procedure steps delivered | High | C | Small | Completeness and same-position conflict gates |
| RO-01 | Robustness | Invalid JSON object becomes answered | High | C | Small | Typed required-field validation |
| RO-03 | Robustness | Configuration dropped on reconstruction | High | C | Small | Preserve validated optional schema fields |
| TE-06 | Trust & explainability | Grader accepts negated/unsupported answers | High | C | Small/Medium | Structured grading + grounding metric |
| MQ-03 | Memory quality | Preferences cannot be retracted | High | C | Medium | Value-level retractions with provenance |
| MQ-04 | Memory quality | Partial retrieval presented as exhaustive | High | C | Medium | Native aggregate/history routes or partial labels |
| MQ-02 | Memory quality | Message time equals validity time | High | C source | Medium | Separate/normalise temporal semantics |
| PR-01 | Privacy & control | Forget retains private copies | High | C | Large | Explicit purge design + honest scope |
| PC-03 | Performance & cost | Nested calls escape main accounting | High | HC | Medium | Shared ledger and embedding receipts |
| PC-01 | Performance & cost | Pairwise work and repeated projections | High | C | Medium | Reuse projections, batch work, then optimise joins |
| UX-04 | UX / UI | Automatic dream starved by new request | Medium | C | Small | Check idle state before recording request |
| RO-02 | Robustness | Impossible dates enter system | Medium | C | Small | Parse calendar/time values before storage |
| MQ-09 | Memory quality | Archive dream consumes episode backlog | Medium | HC | Small | Separate archive/episode checkpoints |
| MQ-07 | Memory quality | Derived ages contradict | Medium | C | Medium | Cross-slot consistency and conflict gating |
| MQ-06 | Memory quality | Birthday recurrence fixed to 2026 | Medium | C | Small | Next annual occurrence and rollover tests |
| MQ-08 | Memory quality | Mixed stories excluded from episodes | Medium | C source | Medium | Extract uncovered narratives, deduplicate |
| RO-06 | Robustness | Non-idempotent, partially committed imports | Medium | C / HC crash | Medium | Operation IDs and resumable/atomic batches |
| RO-07 | Robustness | Quotas do not bound lifetime storage | Medium | C source | Medium | Separate quotas and visible maintenance |
| UX-01 | UX / UI | Unrelated conflict blocks work | Medium | C source | Medium | Dependency-scoped clarification |
| TE-04 | Trust & explainability | Incomplete/truncated proof coverage | Medium | C | Medium | Structured proof references and scope flags |
| PC-04 | Performance & cost | Incomplete cost/timing comparisons | Medium | C source | Small/Medium | Full stage accounting and unknown totals |
| PC-05 | Performance & cost | Incomplete cache keys | Medium | C / HC stale | Small | Fingerprint all relevant inputs |
| PC-02 | Performance & cost | Full vector scan and lexical recall | Medium | C source | Small/Medium | Filter vectors, bounded top-k, measured recall |
| RO-04 | Robustness | Application unavailable on Windows | Medium | C | Medium/Large | Declare platform / implement tested adapters |
| RO-05 | Robustness | Stored-message prompt injection | Medium | H | Medium | Data boundaries and adversarial model evaluation |
| UX-02 | UX / UI | Internals without actionable explanation | Low | C source | Small | Quote cards and reason-specific next actions |
| TE-05 | Trust & explainability | Real provenance and unknown/conflict | Low, strength | C | Small | Preserve scoped formal explanations |
| PR-05 | Privacy & control | Grants, profiles, active-source recomputation | Low, strength | C | Small | Preserve explicit controls and local scope |
| UX-03 | UX / UI | Inspectable panel, exports, explorer | Low, strength | C source | Small | Preserve transparency and retention wording |

## E. Sticky notes for Hackathon Part A

### MQ-01

[Memory quality] — Rumours beat the person concerned

Problem: A later third-party report replaces a first-person personal fact, even when hedged or wrong.

Evidence: `policies/dreamrag.fx:51–57`; M hybrid q6–q10 all wrong; native probe.

Fix idea: Add explicit speaker-authority precedence for personal slots.

### MQ-02

[Memory quality] — Statement time becomes event time

Problem: Current-state rules cannot distinguish historical recollection or future intention from a current fact, and timestamp formats change conflict behavior.

Evidence: `policies/dreamrag.fx:38–42`; `dreamrag.py:295–298`.

Fix idea: Separate modality and normalised validity time from message time.

### MQ-03

[Memory quality] — Preferences only accumulate

Problem: Multi-valued slots have no value-level retraction, so a later “I no longer like tea” cannot reliably remove tea.

Evidence: `policies/dreamrag.fx:51–59`; likes retraction probe.

Fix idea: Add quote-backed retract-value proposals with history.

### MQ-04

[Memory quality] — Eight passages cannot prove a total

Problem: Counts and historical answers are generated from partial retrieval without a completeness guarantee.

Evidence: M hybrid q31 gives 2 instead of 5; `dreamrag_retrieval.py:23`.

Fix idea: Route counts and previous values to full eligible symbolic evidence.

### MQ-05

[Memory quality] — A known missing step is still delivered

Problem: The rules detect a procedure gap, but the answer skips it and reports success.

Evidence: `dreamrag.fx:83–84`; `dreamrag_pipeline.py:243–255`; steps 1/3 probe.

Fix idea: Gate procedure answers on completeness and consistent positions.

### MQ-06

[Memory quality] — Birthdays stop recurring after 2026

Problem: The benchmark compares a fixed 2026 birthday against today's full date, losing future annual reminders.

Evidence: `evaluation/dreamrag/dataset-profile.fx:30–31`; 2027 probe.

Fix idea: Derive the next annual birthday from month/day.

### MQ-07

[Memory quality] — One person can have two exact ages

Problem: Birth year and stated age independently derive contradictory ages without a cross-slot conflict.

Evidence: `profiles/dreamrag/age.fx:9–30`; probe returns ages 20 and 36.

Fix idea: Detect contradictory age evidence before publishing an exact age.

### MQ-08

[Memory quality] — One fact hides the rest of a story from dreaming

Problem: An utterance with any accepted fact is excluded from episode extraction, even if it contains an important unrelated experience.

Evidence: `policies/dreamrag.fx:103–106`.

Fix idea: Extract uncovered narrative content from mixed messages and deduplicate it.

### MQ-09

[Memory quality] — Archive-only dreams consume episode work

Problem: A rules-only dream advances the same checkpoint later used to select episode inputs.

Evidence: `dreamrag.py:827–843,859–860`; control-flow finding.

Fix idea: Track archiving and episode processing independently.

### TE-01

[Trust & explainability] — Exact words can support the opposite meaning

Problem: “live in Bern” inside “I do not live in Bern” is enough to accept Bern as a positive fact.

Evidence: `memory.py:330–331`; `dreamrag.fx:38–42`; native probe.

Fix idea: Preserve polarity and modality and conservatively reject unsupported proposals.

### TE-02

[Trust & explainability] — Rejected citations do not stop an answer

Problem: The system returns the original factual answer after its citation check rejects it; membership is also weaker than support.

Evidence: `dreamrag_pipeline.py:334–345,189–196`; rejected-u999 probe.

Fix idea: Enforce citation failure and clearly label the scope of validation.

### TE-03

[Trust & explainability] — Message text can invent citation sources

Problem: IDs mentioned inside a passage are counted as shown sources, allowing nonexistent citations to pass.

Evidence: `dreamrag_pipeline.py:313`; only u1 shown, u999 accepted in probe.

Fix idea: Carry source IDs in trusted metadata, separate from text.

### TE-04

[Trust & explainability] — A route proof is not a complete answer proof

Problem: Procedure/episode traces omit supporting fact proofs, and proof text is silently truncated.

Evidence: `dreamrag_pipeline.py:183–188,240–281`; `assistant.py:842`.

Fix idea: Return scoped structured proof references and truncation indicators.

### TE-05

[Trust & explainability] — Formal provenance is a real strength

Problem: Preserve this strength: accepted facts, rejection reasons, unknowns and conflicts have genuine rule-level traces.

Evidence: `dreamrag.fx:44–61`; exact-answer tests and S replay.

Fix idea: Keep the formal layer while stating that acceptance is not semantic truth.

### TE-06

[Trust & explainability] — Keyword grading rewards wrong meanings

Problem: Negated location, gift and procedure answers can be graded correct, and rejected citations do not affect correctness.

Evidence: `evaluation/dreamrag/grade.py:46–74`; six adversarial grader probes.

Fix idea: Require structured answers and score grounding/conflict policy separately.

### PC-01

[Performance & cost] — Full projections repeat pairwise work

Problem: Updates, exports and answers repeatedly load and derive the memory; pairwise supersession grows expensive.

Evidence: `dreamrag.py:497–545,739–740`; L uses 50 million matches and about 3.5 seconds to load hybrid memory.

Fix idea: Reuse projection results and batch ingestion before changing the reasoning model.

### PC-02

[Performance & cost] — Retrieval scans retained vectors every time

Problem: Search loads all profile vectors, including inactive ones, then scans/sorts candidates; default retrieval is lexical.

Evidence: `dreamrag.py:326–337`; `dreamrag_retrieval.py:29–50,96–108`.

Fix idea: Filter vector reads and use bounded top-k while measuring recall separately.

### PC-03

[Performance & cost] — Nested memory calls need one shared budget

Problem: Interpretation, answer and embedding calls inside a memory operation are not charged through the main planning-usage path.

Evidence: `assistant.py:838–846`; `provider_caller():80–85`; embedding usage discarded at retrieval line 84.

Fix idea: Put all nested usage and limits in a shared ledger.

### PC-04

[Performance & cost] — Reported query cost is not full system cost

Problem: Extraction, some embeddings, build work and ranking time are missing from headline costs/timers; replay latency is historical.

Evidence: `bench.py:102–134`; `pipeline.py:233–236`; `llm.py:130–135`.

Fix idea: Report stage costs, unknown usage, amortisation and recorded versus measured time explicitly.

### PC-05

[Performance & cost] — Cache keys do not describe all inputs

Problem: Same-ID changed text can reuse old neural vectors; dream caches omit some vocabulary/time/engine inputs.

Evidence: `pipeline.py:70–88,233`; `dream.py:154–174`.

Fix idea: Fingerprint text and all relevant execution inputs in cache manifests.

### RO-01

[Robustness] — Empty JSON becomes a successful answer

Problem: Any dictionary is accepted and missing status defaults to answered, even for an empty object.

Evidence: `take_answer():322–331`; `{}` probe returns answered with empty text.

Fix idea: Validate required fields, enums, types and bounds before accepting outputs.

### RO-02

[Robustness] — Impossible dates pass validation

Problem: Date regexes accept invalid calendar values that later crash date-dependent retrieval.

Evidence: `dreamrag_pipeline.py:371–372`; `2026-99-99` probe raises during forgetting-curve search.

Fix idea: Parse dates and timestamps before storage and normalise instants.

### RO-03

[Robustness] — Rule editing silently changes memory configuration

Problem: Schema reconstruction drops retrieval settings and, during rule edits, the procedure allow-list.

Evidence: `memory.py:77–80`; `memory_rules.py:135–156`; round-trip probes.

Fix idea: Preserve every validated optional schema field through all updates.

### RO-04

[Robustness] — Windows cannot import the main runtime

Problem: Unix-only imports prevent the agent tests and application runtime from starting on this Windows setup.

Evidence: `runtime.py:4`; `ModuleNotFoundError: fcntl` while importing agent tests.

Fix idea: Declare supported platforms or implement tested OS-specific locking/process adapters.

### RO-05

[Robustness] — Stored prompt injection needs adversarial evaluation

Problem: Raw stored messages enter model prompts; induced instruction-following remains an untested hypothesis here.

Evidence: `dreamrag_pipeline.py:314–317`; `dreamrag.py:798–799`.

Fix idea: Keep evidence separate and validate outputs, then measure attacks with authorised offline recordings.

### RO-06

[Robustness] — Retried imports can duplicate partially stored memory

Problem: Message calls use fresh UUIDs and commit rows separately, so retry/failure can duplicate sources or leave partial state.

Evidence: `remember_message():380–407`.

Fix idea: Add operation IDs and explicit atomic or resumable batch receipts.

### RO-07

[Robustness] — Active-memory limits do not bound retained storage

Problem: Forgotten claims consume quota, automatic capture stops after 512 sources, and retained journals/vectors continue growing.

Evidence: `memory.py:268–269,320–326`; `dreamrag.py:794–802,585–586`.

Fix idea: Separate active/audit quotas and give clear capacity and maintenance feedback.

### PR-01

[Privacy & control] — Forget is withdrawal, not erasure

Problem: Original source text, vectors, snapshots and audit copies remain after forgetting.

Evidence: `memory.py:422–433`; probe retains original text and vector with active=0.

Fix idea: Keep withdrawal clearly labelled and design a separate lineage-aware purge.

### PR-02

[Privacy & control] — Forgotten words remain in conversation prompts

Problem: History marks a source withdrawn but still includes the old request and answer.

Evidence: `conversation_context.py:55–72`; `context.py:101–108,158–160`.

Fix idea: Redact or fence affected history and previous memory-answer observations.

### PR-03

[Privacy & control] — Conflicted health facts bypass privacy filtering

Problem: Sensitive withholding is calculated only for current facts, leaving conflicted and unstructured sensitive text eligible for retrieval.

Evidence: `dreamrag.py:548–558`; `dreamrag_pipeline.py:424–427`; health alpha/beta prompt probe.

Fix idea: Filter sensitive sources independently of acceptance/current status before outbound prompts.

### PR-04

[Privacy & control] — Dreaming makes old values harder to forget

Problem: Agent forgetting searches accepted live claims, so archived historical values cannot be selected even while their text remains retrievable.

Evidence: `memory_actions.py:92–99`; `dreamrag.py:470–473,501`.

Fix idea: Resolve forget targets through complete source provenance, including archives.

### PR-05

[Privacy & control] — Explicit grants and source withdrawal are strengths

Problem: Preserve this strength: memory is profile-scoped, write permissions are explicit, and withdrawn support stops fresh symbolic inference.

Evidence: `assistant.py:833–855`; `memory.py:422–425`; `dreamrag.fx:37–42`.

Fix idea: Retain these controls and document that the service is for one local owner.

### UX-01

[UX / UI] — Unrelated conflicts stop useful work

Problem: Any selected-memory conflict forces clarification before an unrelated task can proceed.

Evidence: `memory.py:296–300`; `assistant.fx:111–131`.

Fix idea: Gate only answers/actions that depend on the disputed facts.

### UX-02

[UX / UI] — Users need evidence and next steps, not only raw traces

Problem: Bare source IDs, raw slot names and generic unknown/conflict text do not explain what to correct or what a verdict certifies.

Evidence: `static/memory.js:148–155`; `dreamrag_pipeline.py:229–255`.

Fix idea: Show source quote cards, reason-specific actions and honest validation labels.

### UX-03

[UX / UI] — Inspectable memory is a strength

Problem: Preserve this strength: the panel, readable exports and offline explorer expose proposals, decisions and retention behavior.

Evidence: `static/memory.js:99–160,228–244`; `dreamrag.py:733–758`; `explore.py:21–63`.

Fix idea: Keep inspection visible while adding safe links and clearer verdict semantics.

### UX-04

[UX / UI] — The first new request prevents an idle dream

Problem: Recall records the arriving request before measuring quiet time, resetting the idle timer at the automatic check.

Evidence: `memory.py:269–281`; `dreamrag.py:829–833`; 50-old-messages probe.

Fix idea: Evaluate consolidation eligibility before adding the new utterance.

## F. Five recommended Part B improvements

These are independent student-sized changes, not implementations made during this audit. Keep each experiment's report separate from bundled results. Use scripted providers and native policies; no new paid calls are necessary to demonstrate host/rule improvements.

### 1. Conservative sensitive-source enforcement — PR-03

- **Problem:** conflicted health evidence reaches an answer provider even when its person is not in focus.
- **Root cause/files:** current-only withheld computation in `dreamrag.py:548–558`; source exclusion in `dreamrag_pipeline.py:424–427`.
- **Minimal approach:** compute blocked sources from every sensitive proposal for people outside the explicit focus, regardless of current/rejected/conflicted/archive state; filter before rendering any retrieval prompt. Keep a clearly documented conservative scope. Do not claim this solves classification of all unstructured sensitive text; add a deny-by-default flag for unclassified imports if needed.
- **Benefit:** stops a demonstrated privacy leak with a small change and no new model dependency.
- **Demonstration:** current audit fixture sends alpha and beta to a scripted answer caller; after the change neither marker appears and the caller sees no blocked source IDs.
- **Regression tests:** current/superseded/conflicted/rejected sensitive proposals, mixed sources, explicitly focused person, multiple people, episode candidates, inactive sources.
- **Risks:** suppressing an entire mixed message hides useful non-sensitive content; data classification and consenting to external transmission remain separate concerns.
- **Complexity:** Small/Medium, roughly one focused data-flow change plus tests.

### 2. Enforceable citations with trusted IDs — TE-02 / TE-03

- **Problem:** rejection does not stop delivery, and arbitrary `uN` text can manufacture a valid source ID.
- **Root cause/files:** `dreamrag_pipeline.py:313,334–345,189–196`; `dreamrag-route.fx:51–57`; `assistant.py:840–846`.
- **Minimal approach:** pass the selected source-ID list explicitly into answer rendering; validate cited IDs against it; if an answered retrieval response has missing/invalid citations, return a groundedness error or unknown instead of its factual assertion. Preserve both raw response and failure reason in audit-only evidence. Continue to label a valid verdict as membership, not entailment.
- **Benefit:** makes an existing check affect behavior and closes a deterministic citation spoof.
- **Demonstration:** `[u1] ... u999 ...` plus answer citing u999 currently passes; after change u999 is rejected and answer delivery is withheld. Genuine cited u1 still succeeds.
- **Regression tests:** malicious source-body IDs, no citations, unknown responses, multiple valid sources, summary support mapping, exact/steps answers, fallback route.
- **Risks:** incomplete proof-derived citation lists may cause new abstentions; do not introduce an automatic live repair call.
- **Complexity:** Small for retrieval-source metadata and delivery gate; structured exact-proof provenance can be a later change.

### 3. Explicit personal-fact authority — MQ-01

- **Problem:** all bundled rumour questions fail because later third-party claims override the subject.
- **Root cause/files:** `policies/dreamrag.fx:38–57`; dataset endgame at `dataset.py:296–300`; source/speaker metadata already exists.
- **Minimal approach:** define an authority-qualified candidate view for selected personal slots and supersede within that view; retain lower-authority reports with an attributed status. Start with livesIn/lives_in rather than changing every relationship and procedure. Specify whether a same-day third-party contradiction still asks or remains secondary.
- **Benefit:** directly improves a known repeated correctness failure using symbolic metadata already present.
- **Demonstration:** rerun a small offline rule fixture and existing S/M rumour questions with gold interpretation; require correct self-report retention without worsening clean-current cases. A changed rule may change retrieval prompt keys, so use rules-only or scripted answers for the first demonstration.
- **Regression tests:** self-report followed by rumour, rumour followed by self-report, same-day two self-reports, authorised delegate exception, no self-report available, forgetting the authoritative source.
- **Risks:** first-person text is not authenticated identity; a rigid rule can suppress legitimate delegated knowledge. New expected results are needed for tests that deliberately encode the old authority bug.
- **Complexity:** Small/Medium, mainly policy changes and a clear authority contract.

### 4. Procedure completeness as an answer precondition — MQ-05

- **Problem:** the engine already knows step 2 is missing but the answer presents steps 1 and 3 as complete.
- **Root cause/files:** `dreamrag.fx:80–84`; `_steps()` at `dreamrag_pipeline.py:243–255`; router outcomes at `dreamrag-route.fx:42–44`.
- **Minimal approach:** derive or query an incomplete-procedure flag; gate `answered` and return an explicit missing-step clarification. Add detection of distinct current texts at one position in the same message. Keep broader partial-version amendment semantics out of the first fix.
- **Benefit:** prevents misleading procedural guidance with no extra LLM call.
- **Demonstration:** existing gap fixture currently answers “log in, then print”; after change it asks for step 2. Complete procedure answers remain identical.
- **Regression tests:** complete 1/2/3, only step 2, 1/3 gap, same-position conflicting text, identical duplicate text, later full version, same-time competing versions.
- **Risks:** intentionally non-contiguous labels require an explicit policy; changing outcome labels can affect the panel and grader.
- **Complexity:** Small, narrow host/router/policy change.

### 5. Typed model-output validation — RO-01

- **Problem:** `{}` becomes successful delivery and coercion can turn malformed extraction fields into stored text.
- **Root cause/files:** `dreamrag_pipeline.py:132–142,322–331,378–403`; reusable style in `dreamrag.extract():897–905`.
- **Minimal approach:** add simple standard-library validators for answer, interpretation and statement/step shapes. Require valid status/kind, required strings, typed arrays, identifiers and bounds. Keep validation errors distinct from unknown memory; do not silently slice meaningful values or default to answered.
- **Benefit:** clear measurable robustness to weaker/noisy models and better error observability.
- **Demonstration:** `{}`, invalid status, wrong field types and oversized arrays currently pass or degrade silently; after change they produce explicit validation failures with no accepted memory update or unsupported answer.
- **Regression tests:** valid answered/unknown/conflict records, missing required fields, null/list/dict strings, invalid kinds, one malformed extraction row among good rows, byte limits and Unicode strings.
- **Risks:** stricter contracts can reject bundled weak-model recordings. Decide explicitly whether an import rejects the whole batch or reports per-row failure; this does not automatically solve RO-06 atomicity.
- **Complexity:** Small, a few focused validation functions with no new dependency.

## G. Verification ledger, coverage and remaining uncertainty

### Executed checks

Nine existing tests passed (1.566 seconds in the observed run), using `test_dreamrag_bench` with the engine constant/default changed only in process memory:

1. `DatasetTests.test_gold_rows_quote_their_utterance_and_every_type_is_asked`
2. `DatasetTests.test_the_prompts_are_the_recorded_ones`
3. `RulesTests.test_rules_answer_what_the_schema_covers_and_abstain_elsewhere`
4. `RulesTests.test_router_rules_decide_the_memory`
5. `RulesTests.test_grading`
6. `DreamTests.test_a_rule_decides_when_to_dream`
7. `DreamTests.test_dreaming_changes_no_answer_of_the_memory`
8. `DreamTests.test_episode_proposals_need_a_quote_a_detail_in_it_and_the_speaker`
9. `DreamTests.test_a_contradiction_stays_active_until_it_is_settled`

S hybrid replay: **20/20 per-question grades match the bundled run**, totals **13 correct / 3 abstained / 4 wrong**, all model-call receipts `mode=replay`, model client's actual spend counter **USD 0**. Used `pipeline.System` directly, so no output run file or dream cache was written. Replay success validates reproducibility of this configuration on the available local engine, not all recorded runs or the pinned engine build.

| Probe | Observed result | Finding |
|---|---|---|
| Negated residence, positive controlled proposal | Bern becomes current | TE-01 |
| Later hedged report by Bob | Basel supersedes prior Alice claim | MQ-01 |
| Preference retraction wording | Tea remains current | MQ-03 |
| Procedure positions 1 and 3 | missing=2 but answered skips it | MQ-05 |
| Citation u999 not shown | rejected, original answered record unchanged | TE-02 |
| u999 mentioned inside sole u1 passage | shown includes u999; citation accepted | TE-03 |
| Empty answer dictionary | answered with empty answer | RO-01 |
| Conflicted sensitive health sources | both markers in answer-model input; no live call | PR-03 |
| Forget one source | active=0, original text and vector still stored | PR-01 |
| Fifty old messages, quiet 120 minutes, new recall | due before arrival; zero dreams after recall | UX-04 |
| Invalid date regex / curve search | accepted shape, then ValueError | RO-02 |
| Initialisation/rule schema round trip | three/four optional settings lost | RO-03 |
| Contradictory birth year and stated age | born years 1990/2006; ages 20/36 | MQ-07 |
| 2026 birthday with today in 2027 | no giftIdea binding | MQ-06 |
| Six adversarial grader records | all incorrectly classified correct | TE-06 |

An initial diagnostic command printed `DREAM_DUE_BEFORE` by calling the mutating `dream()` function, which itself ran a dream in its disposable in-memory database. That result was not used as the starvation reproduction. The corrected probe queried `dream_due` through `project(..., night=...)` without mutation, then called recall and counted zero dream changes. Likewise, an initial minimal engine smoke program omitted the mandatory world declaration and was rejected; subsequent probes used actual policies including `world open.`. These diagnostic failures are not reported as system bugs.

### Coverage and missing tests

| Area investigated | Existing coverage/evidence | Important missing before/after coverage |
|---|---|---|
| Correct/current/supersession/conflict | Native policy and `test_dreamrag.py`, dataset rumour/conflict traps | Authority ranking, event dates, same-day channel equivalence, offsets |
| Multi-valued preferences / schema | Accumulation, declared-slot and relation tests | Retraction, likes/dislikes consistency, stale jobs and roles |
| Historical/count/list/multi-hop | Ten generated question types, recorded failures | Exhaustive evidence contracts, archive-aware prior facts, arbitrary graph joins and extra list items |
| Derived ages/birthdays | Age tests, graph rules, native probes | Contradictory cross-slot input, rollover, invalid dates and recurrence |
| Quote/citation/proof | Quote rejection, route/citation tests | Negative entailment, forged source IDs, rejected delivery, support versus occurrence, proof truncation |
| Weak/noisy extraction | Seeded noise, two recorded extractors, model comparison results | Null/wrong JSON types, bad single row isolation, hedging/conditionals, ambiguous known subjects and pronouns |
| Empty/invalid/unknown input | Message/question bounds and identifier guards | Semantically invalid dates, unsupported known-slot meanings, explicit error taxonomy |
| Duplicate/out-of-order/recovery | Durable ordinary-agent intent/replay tests; timestamp-based ordering | Direct-import operation IDs, partial batches, replay after lost import response |
| Failure modes | Offline `NotRecorded` throws; benchmark marks missing question calls | Failures during build/summary, embedding count/dimension mismatch, exact typed errors after resource exhaustion |
| Privacy/forgetting | Source withdrawal, scoped profiles, current-source search exclusion | History/pinned-context redaction, archived-value targeting, sensitive conflicts and unstructured sensitive text, whole-store purge |
| Consolidation | Due thresholds, archive view guard, episode speaker/detail/quote rules | Real writable arrival ordering, separate episode checkpoint, mixed-message narratives, future/historical answer preservation |
| Cost/performance | Bundled S/M/L results and explicit engine match budgets | End-to-end incremental ingestion, nested usage, embedding costs, unknown totals, retained-store memory use |
| UI/DX | Memory panel and read-only explorer source | Browser/accessibility execution, source quote navigation, reason-specific next actions, supported Windows runtime |

**Additional limits inspected without inventing findings:** provider embedding decoding normalises returned vectors but does not independently check every count/dimension/non-finite value (`dreamrag_retrieval.py:67–75,87–89`); malformed embedding envelopes can therefore fail or truncate dot products, but no such provider envelope was executed. Missing recorded answer calls are handled as `missing` in `bench.py:72–75`; missing build/dream calls or missing embedding recordings can escape that per-question handler. There is no evidence that a missing recording caused a live fallback in replay mode—`llm.py:122–124` explicitly refuses it. Model/API exception behavior differs between benchmark `_live()` (records errors) and application provider calls (exceptions propagate to their caller). These boundaries warrant tests but are not claimed as measured production failures.

**Reproducibility boundaries:** S/M/L datasets have different seeds and people counts (8/24/115), not simply the same conversation repeated at increasing size. Gold extraction bypasses extraction noise and cost. The benchmark bulk-loads more messages/people than the default application's bounded profile permits, so its M/L timings do not establish application capacity at those sizes. Summary and full-history prompts grow with N and have no dedicated benchmark token-window admission limit; an L recording fitting one provider does not prove another model would accept it. No peak RAM, fresh live latency, real-money cost, browser behavior, multi-user deployment, general prompt-injection success rate, or full purge efficacy was measured.

### Final repository verification

Final read-only checks compared Git state and original file hashes after this report was created. A final test rerun again passed all nine selected existing tests (1.590 seconds).

- Initial branch: `egor-memory-analysis`; HEAD as recorded above; tracked working tree clean.
- Pre-existing untracked files preserved: `evaluation/dreamrag/runs/before/S_full-history_openai--gpt-6-luna.json` and `evaluation/dreamrag/runs/before/S_last-k_openai--gpt-6-luna.json`.
- Final branch remains `egor-memory-analysis`; HEAD remains `ec0168a1a8d7dc77436e5d453a87b7c1afbeb274`.
- Both staged and unstaged tracked diffs are empty. Original source code, prompts, rules, configuration, datasets, tests and tracked benchmark results are unchanged.
- SHA-256 comparison of 381 existing non-environment files against the initial manifest found zero changed or missing files, including both pre-existing untracked benchmark results. Environment files were not reopened for this comparison.
- The only new file is `audit_reports/audit_codex.md`; no other report was overwritten. It is UTF-8 without BOM, with 36 unique finding entries and 36 matching sticky notes.
- No fixes were implemented. Full application tests remain unexecuted because of the confirmed Windows `fcntl` import failure; no dependencies were installed to bypass it. The available local engine is unqualified relative to the repository pin, as disclosed above.
