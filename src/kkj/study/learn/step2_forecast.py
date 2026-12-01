"""
Forecast lesson, step 2: forecast one item name's monthly pieces and test which method is best.

    python -m kkj.study.learn.step2_forecast              # uses the saved monthly file if there is one
    python -m kkj.study.learn.step2_forecast --refresh    # re-reads the sales from the database first

Read-only: reads the database, writes only files under data/study/learn/.

  A. DATA     sale lines from Postgres -> one row per piece sold -> one row per month (pieces, amount)
  B. METHODS  7 simple ways to forecast the next months from past months
  C. TEST     pretend it is an earlier month, forecast the next 3, compare with what really sold; repeat for
              every month from Jun 2023 to Jul 2026 (38 tests per method)
  D. PROPHET  the same check on Feb-Jul 2026, next to the Prophet forecast made in March 2026
  E. FORECAST the best method's next 3 months, with a range and the amount in rupees
"""
import argparse
from datetime import date
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ITEM = "D TOPS"
FIRST_MONTH = pd.Period("2021-06", "M")  # Apr-May 2021 were lockdown months: left out
LAST_MONTH = pd.Period("2026-10", "M")   # last COMPLETE month (sales are loaded to 24 Nov 2026)
H = 3                                    # forecast horizon: the next 3 months
FIRST_ORIGIN = pd.Period("2023-06", "M") # first test month: needs 2 years of history before it (seasonal methods)
PRICE_MONTHS = 6                         # average price per piece taken over the last 6 months

OUT = Path("data/study/learn")
LINES_FILE = OUT / "d_tops_units.parquet"


# ── A. DATA ──────────────────────────────────────────────────────────────────
def fetch_units():
    """One row per piece of ITEM sold since Apr 2021, from the database (same rules as the demand study):
      - sales.v_sales_line: every ERP sale line (returns are negative)
      - each sold label's item name / category / diamond weight taken from its stock label (erp.stock_snapshot,
        stock_hist.snapshot), so a piece counts under what it was stocked as
      - order-booked sales left out (custom orders, not shelf demand)
      - a set's labels sold together count as 1 piece (sets.sales_units); a pair of tops = 1 piece
      - tops sold inside a Half Set / Pendant Set count under the set, not here (bt.add_brick)
    """
    from kkj import rules as rules_mod
    from kkj import settings
    from kkj.db import queries as q
    from kkj.metrics import brick_turn as bt
    from kkj.metrics import sets

    with settings.app_engine().connect() as conn:
        rules = rules_mod.load(conn)
        lines = q.brick_sales(conn, date(2021, 4, 1))
    lines = lines[~lines["order_booked"].fillna(False).astype(bool)]
    units = bt.add_brick(sets.sales_units(lines), rules)
    units = units[units["item_name"] == ITEM]
    keep = ["sale_date", "branch", "purity", "category", "weight_band", "dia_wt", "pcs", "value"]
    units = units[keep].assign(sale_date=pd.to_datetime(units["sale_date"]))
    OUT.mkdir(parents=True, exist_ok=True)
    units.to_parquet(LINES_FILE, index=False)
    return units


def monthly(units):
    """Resample to calendar months: pieces and amount (taxable value, before GST) per month.
    A month with no sale gets 0. Only complete months FIRST_MONTH..LAST_MONTH are kept."""
    u = units.assign(month=units["sale_date"].dt.to_period("M"))
    m = u.groupby("month").agg(pcs=("pcs", "sum"), value=("value", "sum"))
    return m.reindex(pd.period_range(FIRST_MONTH, LAST_MONTH, freq="M"), fill_value=0)


# ── B. METHODS ───────────────────────────────────────────────────────────────
# Each method gets the history (a Series of monthly pieces, oldest first, ending at the forecast month) and the
# months to forecast, and returns one number per month to forecast. None of them can see the future.

def naive(s, targets):
    """Next months = last month."""
    return np.repeat(s.iloc[-1], len(targets))


def average(k):
    def f(s, targets):
        return np.repeat(s.iloc[-k:].mean(), len(targets))
    f.__doc__ = f"Next months = average of the last {k} months."
    return f


def wma6(s, targets):
    """Weighted average of the last 6 months, weights 1..6 (last month counts 6 times as much as the oldest)."""
    w = np.arange(1, 7)
    return np.repeat((s.iloc[-6:].values * w).sum() / w.sum(), len(targets))


def ses(s, targets):
    """Exponential smoothing: level = a x this month + (1-a) x old level. The 'a' (how fast it reacts) is
    picked from 0.05..0.5 as the one that best predicted each next month in the history."""
    y = s.values
    best = None
    for a in (0.05, 0.1, 0.2, 0.3, 0.5):
        level, err = y[0], 0.0
        for v in y[1:]:
            err += (v - level) ** 2
            level = a * v + (1 - a) * level
        if best is None or err < best[0]:
            best = (err, level, a)
    return np.repeat(best[1], len(targets))


def seasonal_naive(s, targets):
    """Each month = the same month last year."""
    return np.array([s.get(t - 12, np.nan) for t in targets])


def seasonal_avg12(s, targets):
    """Average of the last 12 months x that calendar month's index. Index = how much that month usually sells
    compared with an average month, measured on the history only (e.g. Oct = 1.5 means Oct sells 50% more)."""
    level = s.iloc[-12:].mean()
    by_month = s.groupby(s.index.month).mean()
    index = by_month / by_month.mean()
    return np.array([level * index[t.month] for t in targets])


METHODS = {
    "Last month": naive,
    "Average 3 months": average(3),
    "Average 12 months": average(12),
    "Weighted 6 months": wma6,
    "Exp. smoothing": ses,
    "Same month last year": seasonal_naive,
    "Average 12 x season": seasonal_avg12,
}


# ── C. TEST ──────────────────────────────────────────────────────────────────
def backtest(pcs):
    """For every origin month: history up to it -> forecast the next H months -> compare with actual."""
    rows = []
    for origin in pd.period_range(FIRST_ORIGIN, LAST_MONTH - H, freq="M"):
        hist = pcs[:origin]
        targets = [origin + h for h in range(1, H + 1)]
        for name, fn in METHODS.items():
            for h, (t, f) in enumerate(zip(targets, fn(hist, targets)), start=1):
                rows.append({"method": name, "origin": origin, "h": h, "month": t,
                             "forecast": max(f, 0.0), "actual": pcs[t]})
    return pd.DataFrame(rows)


def accuracy(f, a):
    """100% - total error / total actual (the 'WMAPE' accuracy: misses count in pieces, big months weigh more)."""
    return 100 * (1 - np.abs(f - a).sum() / a.sum())


def score(bt_):
    out = []
    for name, g in bt_.groupby("method", sort=False):
        tot = g.groupby("origin")[["forecast", "actual"]].sum()          # each test's 3-month total
        recent = tot.iloc[-12:]                                            # last 12 tests only
        out.append({"method": name,
                    "monthly acc %": accuracy(g["forecast"], g["actual"]),
                    "3-month total acc %": accuracy(tot["forecast"], tot["actual"]),
                    "last 12 tests acc %": accuracy(recent["forecast"], recent["actual"]),
                    "bias %": 100 * (g["forecast"].sum() - g["actual"].sum()) / g["actual"].sum()})
    return pd.DataFrame(out).set_index("method").round(1).sort_values("3-month total acc %", ascending=False)


# ── D. PROPHET CHECK ─────────────────────────────────────────────────────────
PROPHET = {"2026-02": 85.64, "2026-03": 85.67, "2026-04": 113.80, "2026-05": 104.72, "2026-06": 77.49,
           "2026-07": 83.82}   # from the D TOPS Power BI / Prophet report (data to 7 Mar 2026)


def prophet_check(pcs):
    targets = [pd.Period(m, "M") for m in PROPHET]
    hist = pcs[:targets[0] - 1]                       # history up to Jan 2026, as Prophet had
    table = pd.DataFrame({"Actual": [pcs[t] for t in targets], "Prophet": list(PROPHET.values())},
                         index=[str(t) for t in targets])
    for name, fn in METHODS.items():
        table[name] = np.maximum(fn(hist, targets), 0)
    acc = {c: accuracy(table[c], table["Actual"]) for c in table.columns[1:]}
    return table, pd.Series(acc).sort_values(ascending=False).round(1)


# ── E. FORECAST ──────────────────────────────────────────────────────────────
def final_forecast(m, bt_, best):
    pcs = m["pcs"]
    targets = [LAST_MONTH + h for h in range(1, H + 1)]
    f = np.maximum(METHODS[best](pcs, targets), 0)
    # range: in past tests, how far was the actual 3-month total from the forecast? (10th and 90th percentile)
    tot = bt_[bt_["method"] == best].groupby("origin")[["forecast", "actual"]].sum()
    ratio = tot["actual"] / tot["forecast"]
    lo, hi = ratio.quantile(0.10), ratio.quantile(0.90)
    last = m.iloc[-PRICE_MONTHS:]
    price = last["value"].sum() / last["pcs"].sum()
    return pd.DataFrame({"pieces": f.round(1)}, index=[str(t) for t in targets]), f.sum(), lo, hi, price


def chart(m, bt_, best, fc):
    fig, ax = plt.subplots(figsize=(12, 4.2))
    x = m.index.to_timestamp()
    ax.bar(x, m["pcs"], width=20, color="#9cc", label="pieces sold")
    one = bt_[(bt_["method"] == best) & (bt_["h"] == 1)].set_index("month")["forecast"]
    ax.plot(one.index.to_timestamp(), one.values, color="#055", lw=2, label=f"{best}: forecast 1 month ahead (test)")
    fx = pd.PeriodIndex(fc.index, freq="M").to_timestamp()
    ax.plot(fx, fc["pieces"], "o-", color="#c50", lw=2, label="forecast next 3 months")
    ax.set_title(f"{ITEM}: pieces sold per month and the forecast", loc="left")
    ax.grid(axis="y", alpha=0.3)
    ax.legend(fontsize=8, loc="upper right")
    fig.tight_layout()
    fig.savefig(OUT / "step2_forecast.png", dpi=110)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="re-read the sales from the database")
    args = ap.parse_args()
    pd.set_option("display.width", 200)

    units = fetch_units() if args.refresh or not LINES_FILE.exists() else pd.read_parquet(LINES_FILE)
    m = monthly(units)
    print(f"A. DATA  {ITEM}: {len(units):,} pieces sold, {len(m)} months ({m.index[0]} to {m.index[-1]})")
    print(f"   per year: {m['pcs'].groupby(m.index.year).sum().astype(int).to_dict()}  (calendar years)")

    bt_ = backtest(m["pcs"])
    print(f"\nC. TEST  {bt_['origin'].nunique()} tests per method ({FIRST_ORIGIN} to {LAST_MONTH - H}), "
          f"each forecasting the next {H} months")
    sc = score(bt_)
    print(sc.to_string())
    best = sc.index[0]

    table, acc = prophet_check(m["pcs"])
    print("\nD. PROPHET CHECK  Feb-Jul 2026, every method using data up to Jan 2026 only")
    print(table.round(0).astype(int).T.assign(Total=lambda d: d.sum(axis=1)).to_string())
    print("   accuracy %:", acc.to_dict())

    fc, total, lo, hi, price = final_forecast(m, bt_, best)
    print(f"\nE. FORECAST  best method: {best}")
    print(fc.T.to_string())
    print(f"   next {H} months: {total:.0f} pcs; 8 in 10 past tests landed between {total * lo:.0f} and "
          f"{total * hi:.0f} pcs")
    print(f"   price per piece (last {PRICE_MONTHS} months): Rs {price:,.0f}  ->  amount ~ Rs "
          f"{total * price / 1e7:.2f} Cr (before GST)")

    chart(m, bt_, best, fc)
    bt_.assign(origin=bt_["origin"].astype(str), month=bt_["month"].astype(str)).to_csv(
        OUT / "step2_backtest.csv", index=False)
    print(f"\nSaved: {OUT / 'step2_forecast.png'}, {OUT / 'step2_backtest.csv'}")


if __name__ == "__main__":
    main()
