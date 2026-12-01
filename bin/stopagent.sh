#!/bin/sh
# Stop the FrameX-Agents browser interface started by bin/startagent.sh.
# SIGTERM lets the service finish its shutdown; after 15 seconds it is killed.
set -eu
home=${FRAMEX_AGENTS_HOME:-$HOME/.framex-agents}
pidfile="$home/agent.pid"
if [ ! -f "$pidfile" ] || ! kill -0 "$(cat "$pidfile")" 2>/dev/null; then
  echo "not running"
  rm -f "$pidfile"
  exit 0
fi
pid=$(cat "$pidfile")
kill -TERM "$pid"
tries=0
while kill -0 "$pid" 2>/dev/null; do
  tries=$((tries + 1))
  if [ $tries -ge 75 ]; then
    echo "no clean stop after 15 s; killing pid $pid" >&2
    kill -KILL "$pid" 2>/dev/null || true
    break
  fi
  sleep 0.2
done
rm -f "$pidfile"
echo "FrameX-Agents stopped"
