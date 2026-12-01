"""Exam scores of tutored and control students: group means and a Welch t-test.

Run by the run-analysis command: python -I scripts/analyse.py --mode explore
Writes results/analyse.json.
"""
import argparse

import framex_results as fr

import pandas as pd
from scipy import stats

parser = argparse.ArgumentParser()
parser.add_argument("--mode", choices=["explore", "confirm"], required=True)
parser.parse_args()

DATA = "data/tutoring.csv"
data = pd.read_csv(DATA)
fr.inputs(DATA)

control = data.loc[data["group"] == "control", "score"]
tutored = data.loc[data["group"] == "tutored", "score"]
test = stats.ttest_ind(tutored, control, equal_var=False)
interval = test.confidence_interval(confidence_level=0.95)
fr.record("rows", len(data), unit="count")
fr.record("mean_control", control.mean(), unit="points", n=len(control))
fr.record("mean_tutored", tutored.mean(), unit="points", n=len(tutored))
fr.record("difference", tutored.mean() - control.mean(), unit="points",
          ci=[interval.low, interval.high], ci_level=0.95, n=len(data), p=test.pvalue)
print("wrote", fr.write())
