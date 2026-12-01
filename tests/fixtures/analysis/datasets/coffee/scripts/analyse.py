"""Coffee sales against temperature: least-squares line with a 95 % interval for the slope.

Run by the run-analysis command: python -I scripts/analyse.py --mode explore
Writes results/analyse.json and figures/cups_by_temperature.png with its .txt description.
"""
import argparse

import framex_results as fr  # before matplotlib: sets MPLBACKEND=Agg

import matplotlib.pyplot as plt
import pandas as pd
import statsmodels.api as sm

parser = argparse.ArgumentParser()
parser.add_argument("--mode", choices=["explore", "confirm"], required=True)
parser.parse_args()

DATA = "data/coffee.csv"
data = pd.read_csv(DATA)
fr.inputs(DATA)

model = sm.OLS(data["cups"], sm.add_constant(data["temperature_c"])).fit()
low, high = model.conf_int(alpha=0.05).loc["temperature_c"]
rows = len(data)
fr.record("rows", rows, unit="count")
fr.record("mean_cups", data["cups"].mean(), unit="cups", n=rows)
fr.record("slope", model.params["temperature_c"], unit="cups per degree", ci=[low, high], ci_level=0.95, n=rows,
          p=model.pvalues["temperature_c"])
fr.record("intercept", model.params["const"], unit="cups", n=rows)
fr.record("r_squared", model.rsquared, unit="proportion", n=rows)

figure, axis = plt.subplots(figsize=(6, 3.5))
axis.scatter(data["temperature_c"], data["cups"], s=12, color="#4C72B0")
line = data["temperature_c"].sort_values()
axis.plot(line, model.params["const"] + model.params["temperature_c"] * line, color="#C44E52")
axis.set_xlabel("Temperature (°C)")
axis.set_ylabel("Cups sold")
figure.tight_layout()
fr.save_figure(figure, "cups_by_temperature",
               f"Scatter plot of cups sold per day against temperature for {rows} days, with the fitted line "
               f"(slope {model.params['temperature_c']:.2f} cups per degree).")
print("wrote", fr.write())
