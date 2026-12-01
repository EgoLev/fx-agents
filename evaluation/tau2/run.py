"""τ²-bench 2.0 with `framex_agent` registered: the `tau2` command line, unchanged otherwise.

    python evaluation/tau2/run.py run --domain airline --agent framex_agent \
        --agent-llm MODEL --user-llm MODEL --task-ids 0 --num-trials 1

The rules arm is `--agent framex_agent`, the prompt arm τ²-bench's own `--agent llm_agent`.
LiteLLM has no prices for new OpenRouter models, and τ²-bench then reports no cost.
For each `openrouter/...` model named on the command line that LiteLLM does not
know, the prices are taken from OpenRouter's public model list at start, written to
prices.json next to the results (`--save-to`) and registered with LiteLLM. Both arms
use the same rule; a model without a listed price stays without cost, never zero.
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

if "--domain" in sys.argv:
    os.environ.setdefault("FRAMEX_TAU2_DOMAIN", sys.argv[sys.argv.index("--domain") + 1])

import agent  # noqa: E402
from tau2.cli import main  # noqa: E402

PRICES = {"prompt": "input_cost_per_token", "completion": "output_cost_per_token",
          "input_cache_read": "cache_read_input_token_cost",
          "input_cache_write": "cache_creation_input_token_cost"}


def option(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None


def register_prices():
    import litellm
    models = {m for m in (option("--agent-llm"), option("--user-llm"), os.environ.get("FRAMEX_TAU2_OBSERVER_LLM"))
              if m and m.startswith("openrouter/")}
    unknown = sorted(m for m in models if m not in litellm.model_cost)
    if not unknown:
        return
    with urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=30) as response:
        listed = {m["id"]: m["pricing"] for m in json.load(response)["data"]}
    entries = {}
    for model in unknown:
        pricing = listed.get(model.removeprefix("openrouter/"))
        if not pricing:
            print(f"no OpenRouter price for {model}; its cost stays unknown", file=sys.stderr)
            continue
        entry = {"litellm_provider": "openrouter", "mode": "chat"}
        entry.update({key: float(pricing[name]) for name, key in PRICES.items() if name in pricing})
        entries[model] = entry
        entries[model.removeprefix("openrouter/")] = entry
        print(f"prices for {model} from OpenRouter: {json.dumps(pricing)}", file=sys.stderr)
    litellm.register_model(entries)
    save = option("--save-to") or option("--output")
    if save and entries:
        Path(save).mkdir(parents=True, exist_ok=True)
        Path(save, "prices.json").write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")


if sys.argv[1:2] == ["run"]:
    register_prices()
agent.register()
sys.exit(main())
