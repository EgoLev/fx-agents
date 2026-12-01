"""Generate the three synthetic example datasets and their known answers (standard library only).

    python3 tests/fixtures/analysis/datasets/make_data.py [TARGET]

For each dataset NAME it writes TARGET/NAME/data/NAME.csv (120 rows), TARGET/NAME/data/holdout/NAME_holdout.csv
(30 rows) and TARGET/NAME/answers.json; TARGET defaults to this folder. The data are invented, with a fixed seed
per dataset, so every run writes the same bytes.

- coffee:   cups sold per day against the outdoor temperature; cups = 40 + 3 x temperature + noise.
- tutoring: exam scores of tutored and control students; tutoring adds 6 points on average.
- clinic:   appointment no-shows with and without an SMS reminder; 30 % without, 15 % with a reminder.

answers.json holds the generating parameters ("truth") and the exact sample statistics of NAME.csv
("sample"), computed here without pandas: the script in NAME/scripts/analyse.py must reproduce "sample"
(the stability test compares them), and "truth" is what a good analysis should recover approximately.
"""
import csv
import json
import math
from pathlib import Path
import random
import sys

ROWS, HOLDOUT = 120, 30


def coffee(generator, count):
    rows = []
    for _ in range(count):
        temperature = round(generator.uniform(5, 30), 1)
        cups = max(0, round(40 + 3.0 * temperature + generator.gauss(0, 8)))
        rows.append({"temperature_c": temperature, "cups": cups})
    return rows


def tutoring(generator, count):
    rows = []
    for number in range(count):
        tutored = number % 2
        score = min(100.0, max(0.0, round(62 + 6 * tutored + generator.gauss(0, 10), 1)))
        rows.append({"group": "tutored" if tutored else "control", "score": score})
    return rows


def clinic(generator, count):
    rows = []
    for _ in range(count):
        reminder = generator.random() < 0.5
        no_show = 1 if generator.random() < (0.15 if reminder else 0.30) else 0
        rows.append({"reminder": "yes" if reminder else "no", "no_show": no_show})
    return rows


def mean(values):
    return math.fsum(values) / len(values)


def coffee_answers(rows):
    x = [float(r["temperature_c"]) for r in rows]
    y = [float(r["cups"]) for r in rows]
    mx, my = mean(x), mean(y)
    sxy = math.fsum((a - mx) * (b - my) for a, b in zip(x, y))
    sxx = math.fsum((a - mx) ** 2 for a in x)
    syy = math.fsum((b - my) ** 2 for b in y)
    slope = sxy / sxx
    return {"truth": {"intercept": 40.0, "slope": 3.0, "noise_sd": 8.0},
            "sample": {"rows": len(rows), "mean_cups": my, "slope": slope, "intercept": my - slope * mx,
                       "r_squared": sxy * sxy / (sxx * syy)}}


def tutoring_answers(rows):
    control = [r["score"] for r in rows if r["group"] == "control"]
    tutored = [r["score"] for r in rows if r["group"] == "tutored"]
    return {"truth": {"control_mean": 62.0, "effect": 6.0, "noise_sd": 10.0},
            "sample": {"rows": len(rows), "mean_control": mean(control), "mean_tutored": mean(tutored),
                       "difference": mean(tutored) - mean(control)}}


def clinic_answers(rows):
    def rate(group):
        values = [r["no_show"] for r in rows if group is None or r["reminder"] == group]
        return sum(values) / len(values)
    return {"truth": {"no_show_without_reminder": 0.30, "no_show_with_reminder": 0.15},
            "sample": {"rows": len(rows), "no_show_rate": rate(None), "no_show_rate_reminder": rate("yes"),
                       "no_show_rate_no_reminder": rate("no")}}


DATASETS = {"coffee": (20261010, coffee, coffee_answers),
            "tutoring": (20261011, tutoring, tutoring_answers),
            "clinic": (20261012, clinic, clinic_answers)}


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main(target):
    for name, (seed, make, answers) in DATASETS.items():
        generator = random.Random(seed)
        rows, holdout = make(generator, ROWS), make(generator, HOLDOUT)
        write_csv(target / name / "data" / f"{name}.csv", rows)
        write_csv(target / name / "data" / "holdout" / f"{name}_holdout.csv", holdout)
        (target / name / "answers.json").write_text(json.dumps(answers(rows), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent)
