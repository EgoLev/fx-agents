"""Generate the synthetic churn example deterministically (standard library only).

    python3 tests/fixtures/analysis/make_data.py [TARGET]

writes TARGET/data/churn.csv (160 customers) and TARGET/data/holdout/churn_holdout.csv
(40 customers); TARGET defaults to this folder. The data are invented: churn falls with
tenure, rises with monthly charges and is highest on month-to-month contracts.
"""
import csv
import math
from pathlib import Path
import random
import sys

SEED = 20261009
ROWS, HOLDOUT = 160, 40
FIELDS = ["customer_id", "tenure_months", "contract", "monthly_charges", "support_calls", "churn"]
CONTRACTS = [("month-to-month", 0.55, 0.9), ("one-year", 0.25, -0.4), ("two-year", 0.20, -1.3)]


def customers(count, generator, start):
    rows = []
    for number in range(start, start + count):
        pick, cumulative = generator.random(), 0.0
        for name, share, effect in CONTRACTS:
            cumulative += share
            if pick <= cumulative:
                break
        tenure = generator.randint(1, 72)
        charges = round(generator.uniform(20, 115), 2)
        calls = min(9, int(generator.expovariate(0.6)))
        score = -0.6 + effect - 0.035 * tenure + 0.018 * (charges - 65) + 0.25 * calls
        churn = 1 if generator.random() < 1 / (1 + math.exp(-score)) else 0
        rows.append([f"C{number:04d}", tenure, name, f"{charges:.2f}", calls, churn])
    return rows


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(rows)


def main(target):
    generator = random.Random(SEED)
    write(target / "data" / "churn.csv", customers(ROWS, generator, 1))
    write(target / "data" / "holdout" / "churn_holdout.csv", customers(HOLDOUT, generator, ROWS + 1))


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent)
