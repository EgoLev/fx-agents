"""Appointment no-shows with and without an SMS reminder: rates with 95 % Wilson intervals.

Run by the run-analysis command: python -I scripts/analyse.py --mode explore
Writes results/analyse.json and figures/no_show_by_reminder.png with its .txt description.
"""
import argparse

import framex_results as fr  # before matplotlib: sets MPLBACKEND=Agg

import matplotlib.pyplot as plt
import pandas as pd
from statsmodels.stats.proportion import proportion_confint

parser = argparse.ArgumentParser()
parser.add_argument("--mode", choices=["explore", "confirm"], required=True)
parser.parse_args()

DATA = "data/clinic.csv"
data = pd.read_csv(DATA)
fr.inputs(DATA)


def rate(name, frame):
    missed, size = int(frame["no_show"].sum()), len(frame)
    low, high = proportion_confint(missed, size, alpha=0.05, method="wilson")
    fr.record(name, missed / size, unit="proportion", ci=[low, high], ci_level=0.95, n=size)
    return missed / size


fr.record("rows", len(data), unit="count")
rate("no_show_rate", data)
with_reminder = rate("no_show_rate_reminder", data[data["reminder"] == "yes"])
without = rate("no_show_rate_no_reminder", data[data["reminder"] == "no"])

figure, axis = plt.subplots(figsize=(5, 3.5))
axis.bar(["no reminder", "reminder"], [without, with_reminder], color=["#C44E52", "#4C72B0"])
axis.set_ylabel("No-show rate")
figure.tight_layout()
fr.save_figure(figure, "no_show_by_reminder",
               f"Bar chart of the no-show rate without a reminder ({without:.2f}) and with an SMS reminder "
               f"({with_reminder:.2f}).")
print("wrote", fr.write())
