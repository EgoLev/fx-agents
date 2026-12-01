"""Explicit operator profiles; dotenv credentials never enter task configuration."""
import os
from pathlib import Path
import re
import shlex

REFERENCE = {
    "FRAMEX_MODEL_PROVIDER": "openai", "FRAMEX_MODEL": "gpt-6-astra",
    "FRAMEX_MODEL_ENDPOINT": "https://api.openai.com/v1/responses",
    "FRAMEX_MODEL_KEY_ENV": "OPENAI_API_KEY", "FRAMEX_MODEL_EFFORT": "medium",
    "PRAXIS_MODEL_ADAPTER": "praxis-openai-responses-1",
    "PRAXIS_MODEL_TIMEOUT": "120", "PRAXIS_MODEL_OUTPUT_TOKENS": "8192",
}


def load_key(path, name):
    """Read one single-line literal assignment, without executing shell syntax."""
    with Path(path).expanduser().open("rb") as stream:
        raw = stream.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("credential file exceeds 1 MiB")
    values = []
    try:
        for line in raw.decode("utf-8").splitlines():
            match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
            if match and match[1] == name:
                parts = shlex.split(match[2], comments=True, posix=True)
                if len(parts) != 1 or not parts[0] or any(c.isspace() for c in parts[0]) or any(c in parts[0] for c in "$`"):
                    raise ValueError("invalid credential assignment")
                values.append(parts[0])
    except (ValueError, UnicodeError):
        raise ValueError("credential file needs a single-line literal key; shell expansion is not supported") from None
    if len(values) != 1:
        raise ValueError("credential file must contain exactly one " + name + " assignment")
    return values[0]


def activate(profile, env_file=None):
    if profile is None:
        if env_file:
            raise ValueError("--env-file requires --profile")
        return
    if profile != "reference":
        raise ValueError("unknown model profile")
    # An explicit file wins; otherwise an inherited key wins over ~/.env.
    key = (load_key(env_file, "OPENAI_API_KEY") if env_file else
           os.environ.get("OPENAI_API_KEY") or load_key(Path.home() / ".env", "OPENAI_API_KEY"))
    if not key or any(c.isspace() for c in key):
        raise ValueError("invalid provider credential")
    os.environ.update(REFERENCE)
    os.environ["OPENAI_API_KEY"] = key
    for field in ("PRAXIS_MODEL_THINK", "PRAXIS_MODEL_TEMPERATURE"):
        os.environ.pop(field, None)


# Explicit per-process model-call options (--model-timeout, --model-output-tokens). They are applied
# after activate(), so they are the only way past the reference values; pre-set environment variables
# are still overwritten by the profile, which keeps it reproducible.
OVERRIDES = {"timeout_seconds": ("PRAXIS_MODEL_TIMEOUT", "--model-timeout", 30, 600),
             "max_output_tokens": ("PRAXIS_MODEL_OUTPUT_TOKENS", "--model-output-tokens", 1024, 32768)}


def parse_overrides(timeout, tokens):
    """The given options as {field: int}; absent options are left out."""
    result = {}
    for field, raw in (("timeout_seconds", timeout), ("max_output_tokens", tokens)):
        if raw is None:
            continue
        _, flag, low, high = OVERRIDES[field]
        if not re.fullmatch(r"[0-9]+", raw) or not low <= int(raw) <= high:
            raise ValueError(f"{flag} must be an integer {low}..{high}")
        result[field] = int(raw)
    return result


def apply_overrides(overrides):
    for field, value in overrides.items():
        os.environ[OVERRIDES[field][0]] = str(value)
