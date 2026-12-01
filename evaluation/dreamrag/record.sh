#!/bin/sh
# The recorded runs bundled in runs/. The model calls were recorded on 20 and 23 November 2026;
# the run files were made again on 1 December 2026 by replaying them through this benchmark on
# the agent's DreamRAG rules. With --live these commands call OpenRouter (OPENROUTER_API_KEY
# from the environment); without it they replay recorded/calls/ and need no network. One group
# per model, so groups can run side by side without writing to the same call store.
#   sh evaluation/dreamrag/record.sh luna [--live]
#   sh evaluation/dreamrag/record.sh llama [--live]
#   sh evaluation/dreamrag/record.sh sonnet [--live]
#   sh evaluation/dreamrag/record.sh dream [--live]
set -e
cd "$(dirname "$0")"
GROUP=$1; shift
B="uv run python bench.py run $*"
LUNA=openai/gpt-6-luna
LLAMA=meta-llama/llama-3.1-8b-instruct
SONNET=anthropic/claude-sonnet-5.5
MINILM=sentence-transformers/all-minilm-l6-v2
case "$GROUP" in
dream)
  for d in S M L; do for s in rules hybrid; do $B --dataset $d --strategy $s --model $LUNA --dream rules; done; done
  for d in S M L; do for s in hybrid rules; do $B --dataset $d --strategy $s --model $LUNA --dream $LUNA --max-usd 1; done; done
  ;;
luna)
  for d in S M; do $B --dataset $d --strategy all --model $LUNA --max-usd 3; done
  $B --dataset M --strategy rules --model $LUNA --interpret gold
  $B --dataset M --strategy hybrid --model $LUNA --interpret gold
  $B --dataset M --strategy similarity --model $LUNA --embedder $MINILM
  $B --dataset M --strategy hybrid --model $LUNA --embedder $MINILM
  $B --dataset M --strategy hybrid --model $LUNA --fallback contextual
  $B --dataset M --strategy similarity --model $LUNA --forgetting 60
  $B --dataset M --strategy hybrid --model $LUNA --extraction llm --extractor $LUNA
  $B --dataset M --strategy hybrid --model $LUNA --extraction llm --extractor $LLAMA
  $B --dataset M --strategy hybrid --model $LUNA --extraction noisy
  $B --dataset L --strategy all --model $LUNA --max-matches 50000000 --max-usd 3
  ;;
llama)
  for d in S M; do $B --dataset $d --strategy all --model $LLAMA --max-usd 1; done
  $B --dataset L --strategy full-history --model $LLAMA --max-usd 1
  $B --dataset L --strategy hybrid --model $LLAMA --max-matches 50000000 --max-usd 1
  ;;
sonnet)
  for d in S M; do $B --dataset $d --strategy all --model $SONNET --max-usd 6; done
  ;;
*) echo "group: luna, llama, sonnet or dream"; exit 2 ;;
esac
