"""
Forecast lesson, step 1: look at the data before forecasting it.

    python -m kkj.study.learn.step1_data

Takes the 5 best-selling Level 1 (forecast-driven) bricks and shows
  1. pieces sold per financial year
  2. pieces sold per month, last 24 months
  3. a chart: monthly sales + 12-month moving average  -> data/study/learn/step1_sales.png

Read-only. Uses the demand study's files in data/study/.
"""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

STUDY = Path("data/study")
OUT = STUDY / "learn"
N_BRICKS = 5


def top_bricks(n=N_BRICKS):
    """The n Level 1 bricks with the most pieces sold in the last 12 months."""
    levels = pd.read_csv(STUDY / "brick_mgmt_levels.csv")
    level1 = levels[levels["Assigned Level"].str.startswith("Level 1")]
    return level1.sort_values("12M Sales", ascending=False).head(n)["Brick Name"].tolist()


def monthly_sales(bricks):
    """Table: one row per month, one column per brick, value = pieces sold."""
    m = pd.read_parquet(STUDY / "brick_months.parquet")
    m = m[m.brick_group.isin(bricks)]
    table = m.pivot(index="month", columns="brick_group", values="pcs").fillna(0)
    table.index = pd.PeriodIndex(table.index, freq="M")
    return table


def financial_year(period):
    """Apr-Mar year, labelled by the year it starts: Apr 2025-Mar 2026 = FY25-26."""
    start = period.year if period.month >= 4 else period.year - 1
    return f"FY{start % 100:02d}-{(start + 1) % 100:02d}"


def main():
    bricks = top_bricks()
    sales = monthly_sales(bricks)

    pd.set_option("display.width", 250)
    yearly = sales.groupby(sales.index.map(financial_year)).agg(["sum", "count"])
    totals = yearly.xs("sum", axis=1, level=1).astype(int).T
    months = yearly.xs("count", axis=1, level=1).iloc[:, 0]
    print("\n1. Pieces sold per financial year")
    print(totals.to_string())
    print("   months in each year:", dict(months))   # first and last year are partial

    print("\n2. Pieces sold per month, last 24 months")
    print(sales.tail(24).astype(int).T.to_string())

    OUT.mkdir(parents=True, exist_ok=True)
    fig, axes = plt.subplots(len(bricks), 1, figsize=(11, 2.4 * len(bricks)), sharex=True)
    x = sales.index.to_timestamp()
    for ax, brick in zip(axes, bricks):
        ax.bar(x, sales[brick], width=20, color="#9cc", label="pieces sold")
        ax.plot(x, sales[brick].rolling(12).mean(), color="#055", lw=2, label="12-month average")
        ax.set_title(brick, loc="left", fontsize=10)
        ax.grid(axis="y", alpha=0.3)
    axes[0].legend(loc="upper right", fontsize=8)
    fig.tight_layout()
    fig.savefig(OUT / "step1_sales.png", dpi=110)
    print(f"\n3. Chart saved: {OUT / 'step1_sales.png'}")


if __name__ == "__main__":
    main()
