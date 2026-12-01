#!/bin/sh
# FrameX-Agents, each test file as its own script (offline; live runs stay opt-in).
# Run from anywhere: sh scripts/verify-agents.sh (uses .venv/bin/python when present).
# FRAMEX_AGENTS_SHARD=i and FRAMEX_AGENTS_SHARDS=n run every n-th file from the i-th (1-based).
set -eu
if [ -n "${FRAMEX_VERIFY_TIMES:-}" ]; then PS4='+@step '; set -x; fi
shards=${FRAMEX_AGENTS_SHARDS:-1}
shard=${FRAMEX_AGENTS_SHARD:-1}
position=0
# The project environment (uv sync) holds the pinned FrameX client; PYTHON overrides it.
root=$(cd "$(dirname "$0")/.." && pwd)
if [ -n "${PYTHON:-}" ]; then python=$PYTHON
elif [ -x "$root/.venv/bin/python" ]; then python=$root/.venv/bin/python
else python=python3; fi
cd "$root"
for test in tests/test_*.py; do
  position=$((position + 1))
  [ $(( (position - 1) % shards + 1 )) -eq "$shard" ] || continue
  "$python" "$test"
done
