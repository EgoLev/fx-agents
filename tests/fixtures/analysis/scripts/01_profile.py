"""Profile data/churn.csv: size, churn rate with a 95 % Wilson interval, churn by contract and tenure.

Run by the run-analysis command: python -I scripts/01_profile.py --mode explore
Writes results/01_profile.json and figures/churn_by_tenure.png with its .txt description.
"""
import argparse

import framex_results as fr  # before matplotlib: sets MPLBACKEND=Agg

import matplotlib.pyplot as plt
import pandas as pd
from statsmodels.stats.proportion import proportion_confint

parser = argparse.ArgumentParser()
parser.add_argument("--mode", choices=["explore", "confirm"], required=True)
parser.parse_args()

DATA = "data/churn.csv"
data = pd.read_csv(DATA)
fr.inputs(DATA)

churned, rows = int(data["churn"].sum()), len(data)
low, high = proportion_confint(churned, rows, alpha=0.05, method="wilson")
fr.record("rows", rows, unit="count")
fr.record("churn_rate", churned / rows, unit="proportion", ci=[low, high], ci_level=0.95, n=rows)
fr.record("mean_tenure_months", data["tenure_months"].mean(), unit="months", n=rows)

by_contract = data.groupby("contract")["churn"].agg(["mean", "size"])
for contract, row in by_contract.iterrows():
    fr.record("churn_rate_" + contract.replace("-", "_"), row["mean"], unit="proportion", n=int(row["size"]))
fr.record("highest_churn_contract", str(by_contract["mean"].idxmax()))

bands = pd.cut(data["tenure_months"], bins=[0, 12, 24, 48, 72], labels=["0-12", "13-24", "25-48", "49-72"])
by_tenure = data.groupby(bands, observed=False)["churn"].mean()
figure, axis = plt.subplots(figsize=(6, 3.5))
axis.bar(by_tenure.index.astype(str), by_tenure.values, color="#4C72B0")
axis.set_xlabel("Tenure (months)")
axis.set_ylabel("Churn rate")
axis.set_title("Churn rate by tenure band")
figure.tight_layout()
text = ("Bar chart of the churn rate per tenure band (0-12, 13-24, 25-48, 49-72 months) in data/churn.csv: "
        + ", ".join(f"{band}: {rate:.2f}" for band, rate in by_tenure.items()) + ".")
fr.save_figure(figure, "churn_by_tenure", text)

print("wrote", fr.write())
