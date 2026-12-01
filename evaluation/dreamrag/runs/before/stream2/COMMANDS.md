# Stream 2 BEFORE runs (code at commit 32677d6 / starting commit ec0168a), offline replay, no --live

```
export PYTHONUTF8=1
B=c:/_Programming/_GitHub/fx-agents/.venv/bin/framex.exe
O=evaluation/dreamrag/runs/before/stream2
# M (default match budget)
.venv/Scripts/python.exe evaluation/dreamrag/bench.py run --dataset M --strategy hybrid [--dream rules] --model openai/gpt-6-luna --binary $B --out $O
.venv/Scripts/python.exe evaluation/dreamrag/bench.py run --dataset M --strategy rules  [--dream rules] --model openai/gpt-6-luna --binary $B --out $O
# L: default budget (1,000,000) fails ("match limit 1000000 exceeded"), 1,500,000 fails, 2,000,000 works -> used everywhere
.venv/Scripts/python.exe evaluation/dreamrag/bench.py run --dataset L --strategy hybrid [--dream rules] --model openai/gpt-6-luna --binary $B --max-matches 2000000 --out $O
.venv/Scripts/python.exe evaluation/dreamrag/bench.py run --dataset L --strategy rules  [--dream rules] --model openai/gpt-6-luna --binary $B --max-matches 2000000 --out $O
```
All 8 files have grades and cost_usd identical to the bundled runs of the same name in runs/, errors 0, missing 0.
