"""Optional monetary budget: pinned prices and the facts the native policy reasons over.

A task with a cost budget pins one model's prices from an operator-maintained
price table. Python only validates and pins them; the assistant policy computes
the cost from reported input and output tokens and decides when to stop. The
check follows each model response, like the token limit, so one call can exceed
the budget. Cached input is priced as ordinary input, an upper bound. Unknown
usage is never zero: it stops the task as cost_unknown.

With a request-size limit (praxis-cost-2) the budget is also checked before each
call, in policies/cost-bound.fx. The bound of one call is the request limit plus
a fixed reserve, as input tokens, and the provider's pinned output limit, as output
tokens. It rests on two stated assumptions, both checked after every response: a
request of N UTF-8 bytes is at most N plus the reserve input tokens (byte-level
tokenizers produce at most one token per byte; the reserve covers chat-template
tokens), and the provider keeps to its output limit.
"""

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

POLICY = Path(__file__).parent / "policies" / "cost-bound.fx"

VERSION = "praxis-cost-1"
BOUND_VERSION = "praxis-cost-2"
PRICES = "framex-agents-prices-1"
RESERVE_TOKENS = 512  # chat-template and message framing tokens beyond the request bytes
REQUEST_BYTES = (1024, 524288)  # the request limit an operator may choose


def amount(value, what):
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,9}(\.\d{1,9})?", value):
        raise ValueError(f"{what} must be a decimal string such as '0.50'")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{what} must be a decimal string") from None


def validate_prices(table):
    """The price table: currency, date, source and per-model prices per million tokens."""
    if not isinstance(table, dict) or set(table) != {"schema", "currency", "as_of", "source", "models"}:
        raise ValueError("price table needs schema, currency, as_of, source and models")
    if table["schema"] != PRICES:
        raise ValueError(f"price table schema must be {PRICES}")
    if not isinstance(table["currency"], str) or not re.fullmatch(r"[A-Z]{3}", table["currency"]):
        raise ValueError("price currency must be an explicit three-letter code")
    from datetime import date
    if not isinstance(table["as_of"], str) or date.fromisoformat(table["as_of"]).isoformat() != table["as_of"]:
        raise ValueError("price date must be an ISO calendar date")
    if not isinstance(table["source"], str) or not 1 <= len(table["source"]) <= 512:
        raise ValueError("price provenance is required")
    if not isinstance(table["models"], dict) or not 1 <= len(table["models"]) <= 64:
        raise ValueError("price table needs 1..64 models")
    for model, prices in table["models"].items():
        if not isinstance(prices, dict) or set(prices) != {"input_per_million", "output_per_million"}:
            raise ValueError(f"prices of {model!r} need input_per_million and output_per_million")
        for field in prices:
            amount(prices[field], f"{model} {field}")


def bind(limit, table, provider, *, allow_delegation=False, request_bytes=None):
    """The pinned cost binding of a new task, or None without a budget."""
    if limit is None:
        if request_bytes is not None:
            raise ValueError("a request-size bound needs a cost budget")
        return None
    if allow_delegation:
        raise ValueError("a cost budget is not yet available for tasks that delegate reviews: "
                         "review results report only combined tokens, which cannot be priced")
    limit_value = amount(limit, "cost budget")
    if limit_value <= 0:
        raise ValueError("cost budget must be positive")
    validate_prices(table)
    model = provider.get("model")
    if model not in table["models"]:
        raise ValueError(f"the price table has no prices for model {model!r}; no task was created")
    prices = table["models"][model]
    binding = {"version": VERSION, "limit": limit, "currency": table["currency"], "model": model,
               "input_per_million": prices["input_per_million"], "output_per_million": prices["output_per_million"],
               "prices_as_of": table["as_of"], "prices_source": table["source"]}
    if request_bytes is None:
        return binding
    if type(request_bytes) is not int or not REQUEST_BYTES[0] <= request_bytes <= REQUEST_BYTES[1]:
        raise ValueError(f"the request-size bound must be {REQUEST_BYTES[0]}..{REQUEST_BYTES[1]} bytes")
    if type(provider.get("max_output_tokens")) is not int:
        raise ValueError("a pre-dispatch cost bound needs a provider with a pinned output limit; "
                         "this adapter sets none, so no task was created")
    return dict(binding, version=BOUND_VERSION, request_bytes=request_bytes, reserve_tokens=RESERVE_TOKENS,
                max_output_tokens=provider["max_output_tokens"])


def facts(binding):
    """Budget facts for the pinned task source."""
    if binding is None:
        return "budget[costBudgetEnabled -> false; costBoundEnabled -> false].\n"
    text = (f'budget[costBudgetEnabled -> true; costLimit -> {binding["limit"]}; '
            f'priceInPerMillion -> {binding["input_per_million"]}; priceOutPerMillion -> {binding["output_per_million"]}; '
            f'currency -> "{binding["currency"]}"].\n')
    if binding["version"] != BOUND_VERSION:
        return text + "budget[costBoundEnabled -> false].\n"
    return text + (f'budget[costBoundEnabled -> true; boundTokensIn -> {binding["request_bytes"] + binding["reserve_tokens"]}; '
                   f'maxOutputTokens -> {binding["max_output_tokens"]}].\n')


def request_size(prompt, encoded, schema=None, wire=None):
    """UTF-8 bytes of what a model call sends: the exact wire payload, or prompt, context and schema."""
    import json
    if wire is not None:
        return len(json.dumps(wire, ensure_ascii=False).encode())
    return len(prompt.encode()) + len(encoded.encode()) + len(json.dumps(schema, ensure_ascii=False).encode())
