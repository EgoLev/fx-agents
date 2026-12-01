# Part A findings: DreamRAG memory (for Egor)

Source: the benchmark runs bundled in `evaluation/dreamrag/runs/` (`bench.py report` plus a per-type
breakdown), the rule files and the dataset generator. No code was changed and no new runs were made.

## Baseline

Dataset M, strategy `hybrid`, gpt-6-luna: **31 correct, 8 abstained, 11 wrong out of 50.**

| Type | current | rumour | conflict | list | never | previous | count | free | procedure | gift |
|---|---|---|---|---|---|---|---|---|---|---|
| right/abstained/wrong | 5/0/0 | **0/0/5** | **0/5/0** | 5/0/0 | 5/0/0 | **1/3/1** | **0/0/5** | 5/0/0 | 5/0/0 | 5/0/0 |

Nearly every miss falls into four question types (rumour, conflict, count, previous).

---

## Categories, ranked by how much they hurt the user

### 1. Memory quality (wrong answers, said with confidence)
1. **Hearsay beats what the person said themselves.** Bob's later "Alice lives in Basel" overwrites
   Alice's own "Bern". Rumour questions are wrong 5/5 with every strategy and every model. Conflict
   questions are 0/5: they abstain, although the expected answer is the person's own statement.
   Together that's 10 of 50 questions. Cause: the supersede/conflict rules in
   `src/framex_agents/policies/dreamrag.fx:49-61` only compare dates, never the speaker.
   → *Fix:* a fact a person states about themselves can't be overwritten by someone else's later
   report, and on the same day it wins the conflict.
2. **Counting is broken: 5/5 wrong.** Carol said "I love baking." three times in identical words. The
   diversity filter (MMR) keeps only messages that differ from each other, so it throws away exactly
   those repeats. Answer "2", truth 5. The 20-message cap makes it worse.
   → *Fix:* a count route in the rules that counts accepted `likes` proposals in the journal.
3. **"Where did X live before?" is 1 right out of 5.** It goes through search with lexical hash
   embeddings and often says "unknown", although the superseded facts are in memory. MiniLM
   embeddings get 4/5.
   → *Fix:* a history route in the rules: the superseded value with the latest date before the current one.
4. *Strengths:* current, list, never, procedure and gift are 5/5 at S, M and L. With dreaming on, free
   questions on L go from 3/5 to 5/5.

### 2. Trust & explainability
1. **All 11 wrong answers passed their checks.** The citation check (`dreamrag-route.fx`, ⑥) only asks
   "was this line shown to the model?", not "does it support the answer?". For rumour answers the rule
   proof is valid but proves the hearsay. "Proof ✓" makes users trust a wrong answer.
   → *Fix:* the cited line must contain the value; show speaker and date ("Bob said on 14 Sept…").
2. *Strength:* exact answers carry a full FrameX proof back to the message (`uN`); `explain`/`why` work.

### 3. Robustness
1. **Hedges ("might") and fake quotes get through** (our Auditor finding, confirmed). The Llama
   extractor turned 31 of 33 trap messages into facts, e.g. "I might move to Vevey next year." →
   `livesIn: vevey`. It even got `quote: "Maybe one day I"` accepted, which doesn't contain the value.
   The quote check only tests "verbatim substring". The gpt-6-luna extractor made 0/33 of these
   mistakes, so the safeguard depends on the model.
   → *Fix:* rule that the value must appear in the quote (episodes already have `detailInQuote`);
   reject or mark facts whose quote contains a hedge or negation.
2. **Noisy extraction:** 31 → 23 correct; lists, procedures and gift ideas suffer most.
3. *Strength:* a weaker answer model barely matters with hybrid (Llama 27 vs luna 31 on M, 29 vs 29
   on L). Full-history with Llama scores 0/50 on L.

### 4. Privacy & control
1. **Anyone can write facts about anyone.** A known speaker can state facts about any known person;
   nothing decides "about whom". This is also the root of 1.1.
   → *Fix:* record own statement vs hearsay; optionally require the person to confirm.
2. **Forgetting doesn't erase.** `forget uN` withdraws the whole message and what was derived from it,
   but the journal is append-only, so the text stays. A single fact can't be forgotten.
3. *Strength:* sensitive slots are shown to the model only when the request names that person.

### 5. UX / UI
1. **The conflict message doesn't help clarify:** "Statements about carol's livesIn contradict", with
   no values, speakers or dates.
2. **Internal names leak:** "Alice livesIn: lucerne (from the rules)."
3. **Misleading "unknown":** "The memory does not say where Bob lived before…" while the memory holds it.
4. *Strength:* developers get the full trace (route, sources, proof, model calls) and `explore.py`.

### 6. Performance & cost (mostly a strength)
- Hybrid: about $0.00008 per question and ~140 context tokens, flat from S to L. Full-history on L:
  77k tokens, ~$0.012 per question (~150× more) and only 27 correct.
- *Downsides:* L needs `--max-matches 50000000`; ~2 s per question is model latency from two model
  calls (interpretation and answer).

---

## Overall fix order (A2 brainstorm / Part B)

| # | Fix | Category | Expected gain on M |
|---|---|---|---|
| 1 | Own statement beats hearsay (rules) | Quality / Privacy | +10 (rumour, conflict) |
| 2 | Count route over the journal | Quality | +5 |
| 3 | History route for "before" questions | Quality | up to +4 |
| 4 | Value-in-quote rule + hedge/negation filter | Robustness | protects against weak/noisy extraction |
| 5 | Citation must support the answer; show speaker and date | Trust | stops false "✓" on wrong answers |
| 6 | Conflict message lists values, who said them, when | UX | — |

Fixes 1–3 could in principle take M from 31 to about 50/50 (an estimate, not yet measured). Fixes 1–4
are rule-file changes testable offline with `bench.py run --memory`, `--route` or `--rules`, no API
key. Fix 2 adds a route, so it may also need a small change in `dreamrag_pipeline.py`.

## How this maps to our FlightMode notes
- **2.2a "I might move to Geneva"** → Robustness 1, confirmed.
- **2.2b Bob overrides Alice** → Memory quality 1, confirmed and the biggest problem.
- **2.2c / 2.3 Developer: counting** → Memory quality 2, confirmed; the main cause is MMR removing
  identical repeats, more than the 20-message cap. A count route is the right fix.
- **2.3 Domain expert "own statement should beat hearsay"** → exactly Fix 1.
