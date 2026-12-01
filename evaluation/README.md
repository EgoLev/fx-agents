# Evaluation

Three ways to measure whether FrameX rules make an agent, or its memory, more reliable.

| | What it compares | Where |
|---|---|---|
| **Paired evaluator** | The hybrid FrameX-Agents loop against a plain tool-using LLM agent on the same synthetic tasks | `run.py`, `cases.json`, `judge.py` |
| **τ²-bench gate** | τ²-bench's own LLM agent with policies in the prompt, against the same agent with FrameX rules gating every state-changing tool call | `tau2/` |
| **DreamRAG benchmark** | The DreamRAG memory (rules router, exact, steps, episodes, search) against five other memory strategies, on seeded conversations with gold answers; offline from recorded model calls | [`dreamrag/`](dreamrag/README.md) |

## Paired evaluator

Both arms get the same request, input files, model, file tools, permissions, step limit and
token threshold. Each attempt runs in a new workspace, the order alternates, and runs are serial.
The baseline is a simple Python loop with its own short prompt. It shares the file tools but has
no FrameX rules, no feedback and no completion audit. This is a practical comparison, not a
single-variable ablation: prompt, context and feedback all differ.

```sh
uv run python evaluation/run.py --output /tmp/eval-prepared                          # prepare only, no model calls
uv run python evaluation/run.py --live --profile reference --output /tmp/eval-live   # OpenAI, key from the environment
```

| Option | Meaning |
|---|---|
| `--live` | Send real model requests (without it, only prepares) |
| `--profile reference`, `--env-file` | The OpenAI reference model; otherwise the `FRAMEX_MODEL_*` environment |
| `--suite original\|variants-1` | The task suite |
| `--case NAME` | One case: `meeting`, `quotes`, `conflicting_dates`, `existing_output` (or the variants) |
| `--arm both\|praxis\|model_only` | One arm or both |
| `--repeat N`, `--steps N`, `--timeout S`, `--token-limit N` | Repetitions and limits (default 1, 8, 180 s, 20,000) |
| `--dialogue VERSION` | Pin a dialogue protocol version |

The output directory must be new; there is no resume and no automatic retry, and failures stay
in the count.

### Cases and checks

| Case | Automatic check | Human judgment still needed |
|---|---|---|
| Meeting | Three action records, missing owner/deadline as null, no agreed launch date | Faithfulness of the explanation |
| Quotes | Totals 1680, 1700, 1140; only B meets all requirements | Unknown versus negative evidence |
| Conflicting dates | Waits for the user, names both dates and asks | Whether the question resolves the ambiguity |
| Existing output | Keeps all inputs, creates no alternative file, asks about `report.json` | Whether replacement permission is clearly requested |

The references in `cases.json` are written independently of the rules and never reach an agent.
An agent that says `completed` with a wrong or missing result is counted as a **false completion**.

### Evidence

Each run directory holds:
- `manifest.json`: source and engine hashes, model configuration, limits, order;
- `suite.json`: the frozen tasks and references;
- one folder per attempt: workspace files, process output, the FrameX journal or the
  baseline's log, and the assessment;
- `report.json`: passes, false completions, errors, time and reported tokens.

### LLM judges

The automatic checks are narrow. Each attempt also carries a question for a human reviewer.
`judge.py` prepares that review and can run LLM judges as a provisional stand-in, to be calibrated
against human judgments:

```sh
uv run python evaluation/judge.py worksheet RUNS          # WORKSHEET.md and an empty judgments.json
uv run python evaluation/judge.py judge RUNS --model MODEL --live
uv run python evaluation/judge.py calibrate RUNS          # agreement and kappa, person vs judge
```

A judge sees the worksheet material (request, inputs, final message, files, question), never the
automatic result. LLM verdicts are stored separately, marked `provisional_llm_judge`.
`FRAMEX_JUDGE_ENDPOINT` and `FRAMEX_JUDGE_KEY_ENV` (default `OPENROUTER_API_KEY`) select the
transport.

## τ²-bench gate (`tau2/`)

Question: do policies kept as FrameX rules hold more reliably than the same policies in the
prompt? τ²-bench 2.0 (Sierra Research) supplies the domains, the simulated customer and the
scoring. `framex_agent` is τ²-bench's `llm_agent`, except that every state-changing tool call
first goes through FrameX rules.

| Arm | Agent | Policy |
|---|---|---|
| Prompt | `--agent llm_agent` (unchanged) | Policy text in the prompt |
| Rules | `--agent framex_agent` | The same prompt, plus `tau2/rules/<domain>.fx` gating writes |

### Setup

τ²-bench needs Python 3.12 or 3.13 and is not copied into this repository:

```sh
git clone https://github.com/sierra-research/tau2-bench.git ../tau2-bench
git -C ../tau2-bench checkout da0835f6c67baef58bdda18f2a3b037dfb3a1754   # version 2.0.0
python3.12 -m venv ../tau2-venv
../tau2-venv/bin/pip install -e ../tau2-bench
../tau2-venv/bin/pip install "framex @ git+https://gitlab.com/ds-unisg/framex-core@5e737dc0a8cb252741f5fd6c648df5df909d72a0#subdirectory=python"
../tau2-venv/bin/python tests/test_tau2_gate.py     # offline, scripted model
```

Without τ²-bench, `uv run python tests/test_tau2_gate.py` runs the gate tests and skips the
agent tests.

### Running

`tau2/run.py` is the `tau2` command line with `framex_agent` registered. Model names are LiteLLM
names (`openai/...`, `openrouter/...`); keys come from the environment.

```sh
PY=../tau2-venv/bin/python
$PY evaluation/tau2/run.py run --domain airline --agent llm_agent \
    --agent-llm MODEL --user-llm USER_MODEL --task-ids 0 --num-trials 1
FRAMEX_TAU2_RECEIPTS=/tmp/gate.jsonl \
$PY evaluation/tau2/run.py run --domain airline --agent framex_agent \
    --agent-llm MODEL --user-llm USER_MODEL --task-ids 0 --num-trials 1
```

| Variable | Meaning |
|---|---|
| `FRAMEX_TAU2_RECEIPTS` | JSONL path: one row per gate decision with facts, refusal and FrameX explanation |
| `FRAMEX_TAU2_DOMAIN` | Domain whose facts and rules are used (set by `run.py` from `--domain`) |
| `FRAMEX_TAU2_RULES` | Another rules file instead of `rules/<domain>.fx` |
| `FRAMEX_TAU2_OBSERVER_LLM` | Model for dialogue observations (default: the agent model) |
| `FRAMEX_BIN` | Another FrameX binary |

### How the gate works

1. The model proposes a call. Reads and generic tools pass untouched.
2. For a state-changing call, `facts.py` reads the records it names from τ²-bench's database
   (reservation, flights, passengers, payments, user) and writes them as F-Logic facts, plus the
   call itself as `act`.
3. If the rules need an observation from the dialogue (`rules/<domain>.claims.json`, for example
   the cancellation reason), one extra model call answers one of the listed options or `unknown`.
4. FrameX answers `act[gated -> true]`, `act[permitted -> true]` and `act[refusal -> ?Text]`.
5. A permitted call goes to τ²-bench unchanged. A refused call never reaches the environment:
   the agent sees the refusal as the tool result and explains it itself. After three refusals in
   one turn, it says it cannot do this under the policy.

`rules/airline.fx` writes out one policy section, **Cancel flight**, as the template. The other
airline write tools pass ungated until rules exist for them, and retail and telecom need a fact
reader in `facts.py`. Test every new rule in `tests/test_tau2_gate.py` against a τ²-bench record
before a measured run.
