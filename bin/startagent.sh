#!/bin/sh
# Start the FrameX-Agents browser interface in the background: sh bin/startagent.sh
# Stop it with sh bin/stopagent.sh. Everything private lives outside the repository:
#   FRAMEX_AGENTS_HOME       state, config, log                 (default ~/.framex-agents)
#   FRAMEX_AGENTS_WORKSPACE  the files the agent may read/write (default ~/framex-agents-workspace)
#   FRAMEX_AGENTS_PORT       loopback port                      (default 8795)
#   FRAMEX_AGENTS_NO_OPEN=1  do not open the browser
#   FRAMEX_AGENTS_DREAMRAG=0 no DreamRAG: the profile "dreamrag" is not offered
# Model and keys come from .env in the repository (see .env.example), read automatically;
# a variable already set in the shell wins, so one start can override a value. Without
# .env the model defaults to OpenRouter. As a fallback, the one key variable named by
# FRAMEX_MODEL_KEY_ENV is read from ~/.env; no other variable of ~/.env reaches the agent.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
home=${FRAMEX_AGENTS_HOME:-$HOME/.framex-agents}
workspace=${FRAMEX_AGENTS_WORKSPACE:-$HOME/framex-agents-workspace}
port=${FRAMEX_AGENTS_PORT:-8795}
url="http://127.0.0.1:$port/"

# .env in the repository: KEY=value lines (comments, quotes and "export" allowed). It is parsed,
# never executed as shell code; variables already set in the shell are kept.
if [ -f "$root/.env" ]; then
  eval "$(python3 - "$root/.env" <<'EOF'
import os, re, shlex, sys
for raw in open(sys.argv[1], encoding="utf-8"):
    line = raw.strip()
    if line.startswith("export "):
        line = line[7:].lstrip()
    key, sep, value = line.partition("=")
    key, value = key.strip(), value.strip()
    if not sep or line.startswith("#") or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in os.environ:
        continue
    if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
        value = value[1:value.find(value[0], 1)]
    else:
        value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
    print(f"export {key}={shlex.quote(value)}")
EOF
)"
fi

mkdir -p "$home" "$workspace"
chmod 700 "$home"
if [ -f "$home/agent.pid" ] && kill -0 "$(cat "$home/agent.pid")" 2>/dev/null; then
  echo "already running (pid $(cat "$home/agent.pid")): $url"
  exit 0
fi
# A service without its pid file (for example after two overlapping starts) still answers on the port.
if curl -fs -o /dev/null "$url" 2>/dev/null; then
  echo "already running: $url  (no pid file; stop it with: kill \$(lsof -t -iTCP:$port -sTCP:LISTEN))"
  exit 0
fi

if [ ! -x "$root/.venv/bin/framex" ]; then
  echo "installing the FrameX client and engine from framex-core (once)..."
  (cd "$root" && uv sync -q && sh scripts/install-engine.sh)
fi

# The key lives in the variable FRAMEX_MODEL_KEY_ENV names (default OPENROUTER_API_KEY; OPENAI_API_KEY
# for the OpenAI API, see .env.example). Only that one variable is read from ~/.env.
key_env=${FRAMEX_MODEL_KEY_ENV:-OPENROUTER_API_KEY}
case $key_env in
  ""|[0-9]*|*[!A-Za-z0-9_]*) echo "FRAMEX_MODEL_KEY_ENV must name an environment variable" >&2; exit 1 ;;
esac
eval "key=\${$key_env:-}"
if [ -z "$key" ] && [ -f "$HOME/.env" ]; then
  key=$(KEY_ENV=$key_env sh -c '. "$HOME/.env" >/dev/null 2>&1; eval "printf %s \"\${$KEY_ENV:-}\""')
fi
if [ -z "$key" ]; then
  echo "$key_env is not set (shell or ~/.env); the agent cannot call a model." >&2
  exit 1
fi
export "$key_env=$key"
# Web search (Brave) is registered only when its key is available, read the same way.
if [ -z "${BRAVE_SEARCH_API_KEY:-}" ] && [ -f "$HOME/.env" ]; then
  BRAVE_SEARCH_API_KEY=$(sh -c '. "$HOME/.env" >/dev/null 2>&1; printf %s "${BRAVE_SEARCH_API_KEY:-}"')
fi
search_state=off
if [ -n "${BRAVE_SEARCH_API_KEY:-}" ]; then export BRAVE_SEARCH_API_KEY; search_state=on; fi
export FRAMEX_MODEL_PROVIDER=${FRAMEX_MODEL_PROVIDER:-openai}
export FRAMEX_MODEL_ENDPOINT=${FRAMEX_MODEL_ENDPOINT:-https://openrouter.ai/api/v1/chat/completions}
export FRAMEX_MODEL_KEY_ENV=${FRAMEX_MODEL_KEY_ENV:-OPENROUTER_API_KEY}
# The model chosen with /model in framex-chat is kept in $home/model.selected.
if [ -z "${FRAMEX_MODEL:-}" ] && [ -s "$home/model.selected" ]; then FRAMEX_MODEL=$(cat "$home/model.selected"); fi
export FRAMEX_MODEL=${FRAMEX_MODEL:-openai/gpt-6-sol}
export PRAXIS_MODEL_ADAPTER=${PRAXIS_MODEL_ADAPTER:-praxis-openrouter-tools-1}
export PRAXIS_MODEL_TIMEOUT=${PRAXIS_MODEL_TIMEOUT:-90}
export PRAXIS_MODEL_OUTPUT_TOKENS=${PRAXIS_MODEL_OUTPUT_TOKENS:-4096}

# One local user "me" and no sign-in: the service listens on 127.0.0.1 only (docs/service.md).
if [ ! -f "$home/service.json" ]; then
  python3 - "$home/service.json" "$(cd "$workspace" && pwd -P)" <<'EOF'
import json, sys
config = {"me": {"workspace": sys.argv[2], "allow_write": True,
                 "allow_memory_write": True, "memories": ["personal"], "skills": []}}
open(sys.argv[1], "w").write(json.dumps(config, indent=2) + "\n")
EOF
fi
# Explicit memory: one profile "personal", created once while the service is stopped.
# The model proposes a value with an exact quote; FrameX decides what is remembered.
if ! "$root/bin/framex-agents" --db "$home/state.sqlite" memory show personal >/dev/null 2>&1; then
  "$root/bin/framex-agents" --db "$home/state.sqlite" memory init personal \
    --key language=single --key response_style=single --key name=single --key preferences=many >/dev/null
fi
# DreamRAG (switchable, FRAMEX_AGENTS_DREAMRAG=0 turns it off): "dreamrag" is the owner's
# memory, preselected with permission to remember. Open people, general slots; the agent proposes
# lasting facts from every request, the rules decide (files in memory/dreamrag/).
rag=""
rag_state=off
if [ "${FRAMEX_AGENTS_DREAMRAG:-1}" != "0" ]; then
  rag=yes
  if ! "$root/bin/framex-agents" --db "$home/state.sqlite" memory show dreamrag >/dev/null 2>&1; then
    # Things and links: the vocabulary is src/framex_agents/profiles/dreamrag/dreamrag.json,
    # the rules derive ages (age.fx) and links nobody stated (graph.fx).
    "$root/bin/framex-agents" --db "$home/state.sqlite" memory init dreamrag --kind dreamrag \
      --profile-json "$root/src/framex_agents/profiles/dreamrag/dreamrag.json" \
      --rules "$root/src/framex_agents/profiles/dreamrag/age.fx" --rules "$root/src/framex_agents/profiles/dreamrag/graph.fx" >/dev/null
  fi
  rag_state="on (profile dreamrag, files in $home/memory/dreamrag)"
fi
mkdir -p "$home/apps" "$home/agents"
python3 - "$home/service.json" "${BRAVE_SEARCH_API_KEY:+yes}" "$(cd "$home/apps" && pwd -P)" "$(cd "$home/agents" && pwd -P)" "$rag" <<'EOF'
import json, sys
config = json.load(open(sys.argv[1]))
scope = config["me"]
before = json.dumps(config, sort_keys=True)
for key in ("token_env", "invite_env"):  # sign-in was removed; older configurations still name a token
    scope.pop(key, None)
memories = set(scope["memories"]) | {"personal"}
memories = (memories | {"dreamrag"} if sys.argv[5] else memories - {"dreamrag"}) - {"lehre"}  # DreamRAG switch; drops a former demo profile from older configurations
scope["memories"] = sorted(memories)
if sys.argv[5]:
    scope["memory_default"] = "dreamrag"
else:
    scope.pop("memory_default", None)
scope["allow_memory_write"] = True
scope["rules"] = sys.argv[3]   # operator rule files (framex-chat /rules, browser Rules panel)
scope["agents"] = sys.argv[4]  # operator agent specifications (browser Agents panel)
scope.setdefault("models", ["openai/gpt-6-sol", "openai/gpt-6-luna", "openai/gpt-5-mini",
                            "google/gemini-3.8-flash", "deepseek/deepseek-v4-flash",
                            "chatgpt/gpt-6-luna", "chatgpt/gpt-6-sol"])  # selectable per run; chatgpt/ = ChatGPT plan
if sys.argv[2]:
    scope["search_provider"] = {"endpoint": "https://api.search.brave.com/res/v1/web/search",
                                "key_env": "BRAVE_SEARCH_API_KEY"}
else:
    scope.pop("search_provider", None)
if json.dumps(config, sort_keys=True) != before:
    open(sys.argv[1], "w").write(json.dumps(config, indent=2) + "\n")
EOF

nohup "$root/bin/framex-agents" --db "$home/state.sqlite" serve \
  --config "$home/service.json" --port "$port" --web-ui >> "$home/agent.log" 2>&1 &
echo $! > "$home/agent.pid"
echo "$FRAMEX_MODEL" > "$home/model"
echo "$FRAMEX_MODEL_ENDPOINT" > "$home/endpoint"

tries=0
until curl -fs -o /dev/null "$url"; do
  tries=$((tries + 1))
  if ! kill -0 "$(cat "$home/agent.pid")" 2>/dev/null || [ $tries -ge 50 ]; then
    echo "start failed; last lines of $home/agent.log:" >&2
    tail -n 15 "$home/agent.log" >&2
    kill "$(cat "$home/agent.pid")" 2>/dev/null || true
    rm -f "$home/agent.pid"
    exit 1
  fi
  sleep 0.2
done

echo "FrameX-Agents running: $url  (model $FRAMEX_MODEL, workspace $workspace, web search $search_state)"
echo "DreamRAG memory: $rag_state"
if [ -z "${FRAMEX_AGENTS_NO_OPEN:-}" ] && command -v open >/dev/null 2>&1; then open "$url"; fi
