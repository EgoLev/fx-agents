#!/bin/sh
# Start FrameX-Agents with an empty history: all conversations, runs, recurring agents,
# memory and registrations go. The old database is moved to $FRAMEX_AGENTS_HOME/archive/
# (an audit record is not destroyed silently); delete that folder yourself if it is not needed.
# Configuration, chosen model and the operator's rules stay.
#   sh bin/resetagent.sh            then  sh bin/startagent.sh
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
home=${FRAMEX_AGENTS_HOME:-$HOME/.framex-agents}
sh "$root/bin/stopagent.sh" > /dev/null
if [ ! -f "$home/state.sqlite" ]; then
  echo "no history to reset"
  exit 0
fi
archive="$home/archive/state-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$archive"
for suffix in "" -wal -shm .lock; do
  if [ -e "$home/state.sqlite$suffix" ]; then mv "$home/state.sqlite$suffix" "$archive/"; fi
done
echo "history reset; the previous database is in $archive"
