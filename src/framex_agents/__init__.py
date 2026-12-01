"""FrameX-Agents: a separate, local agent runtime governed by FrameX."""
import os

__version__ = "0.22.0"

# FRAMEX_AGENTS_* is the public spelling of the runtime's settings. The runtime
# and recorded model profiles keep their internal PRAXIS_* names, so a new name
# is copied to the old one at start; an explicitly set PRAXIS_* value wins.
for _key, _value in list(os.environ.items()):
    if _key.startswith("FRAMEX_AGENTS_"):
        os.environ.setdefault("PRAXIS_" + _key[len("FRAMEX_AGENTS_"):], _value)
