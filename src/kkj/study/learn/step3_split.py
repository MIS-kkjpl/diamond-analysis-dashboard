"""
Forecast lesson, step 3: split the item forecast by ct band and category, and compare it with stock.

    python -m kkj.study.learn.step3_split              # uses saved files if present
    python -m kkj.study.learn.step3_split --refresh    # re-reads today's stock from the database

Read-only: reads the database, writes only files under data/study/learn/.

  A. DATA     sold pieces (step 2's file) + the latest stock snapshot (erp.stock_snapshot), both 1 row per piece,
              a pair of tops = 1 piece, ct band = the diamond weight band on the label
  B. FORECAST D TOPS total for the next 3 months with the Festival method (step 2b)
  C. SPLIT    share of each ct band x category in the last 12 months' sales -> its share of the forecast
              (top-down). Cells with fewer than MIN_SALES pieces in 12 months get no forecast: too few to judge.
  D. TEST     is splitting the total better than forecasting each ct band on its own (bottom-up)?
              Same 38 tests as step 2, scored on each ct band's 3-month total.
  E. STOCK    pieces in stock per cell / forecast per month = months of cover
"""
import argparse

import numpy as np
import pandas as pd

from kkj.study.learn import step2_forecast as s2
from kkj.study.learn import step2b_festivals as s2b

SHARE_MONTHS = 12          # sales mix measured over the last 12 months
PRICE_MONTHS = 6           # price per piece measured over the last 6 months (per ct band)
MIN_SALES = 3              # a cell needs at least this many pieces sold in 12 months to get a forecast
STOCK_FILE = s2.OUT / "d_tops_stock.parquet"
BAND_ORDER = ["< 0.1ct", "0.1–0.25ct", "0.25–0.5ct", "0.5–1ct", "1–2ct", "2–5ct", "5ct +", "weight not recorded"]


# ── A. DATA ──────────────────────────────────────────────────────────────────
def fetch_stock():
    """D TOPS pieces in stock on the latest ERP snapshot (counting locations only, own goods only)."""
    from kkj import rules as rules_mod
    from kkj import settings
    from kkj.db import queries as q
    from kkj.metrics import brick_turn as bt
    from kkj.metrics import sets

    with settings.app_engine().connect() as conn:
        rules = rules_mod.load(conn)
        dates = q.stock_dates(conn)
        latest = dates.loc[dates["rank"] == 1, "snapshot_date"].max()
        stock = q.brick_stock(conn, [latest])
    units = bt.add_brick(sets.stock_units(stock), rules)
    units = units[units["item_name"] == s2.ITEM]
    units = units[["snapshot_date", "branch", "category", "weight_band", "pcs", "value"]]
    units.to_parquet(STOCK_FILE, index=False)
    return units


def festival_model(daily_units):
    """A FestivalModel (step 2b) on any set of sold pieces, e.g. one ct band."""
    daily = daily_units.groupby(daily_units["sale_date"].dt.normalize())["pcs"].sum()
    daily = daily.reindex(pd.date_range(s2.FIRST_MONTH.start_time, "2027-12-31"), fill_value=0)
    return s2b.FestivalModel(daily, EVENTS)


def monthly_pcs(units):
    return s2.monthly(units)["pcs"] if len(units) else pd.Series(0.0, index=s2.monthly(UNITS)["pcs"].index)


# ── C. SPLIT ─────────────────────────────────────────────────────────────────
def shares(units, end, by):
    """Share of pieces sold per group over the SHARE_MONTHS up to the end of month `end`."""
    start = (end - SHARE_MONTHS + 1).start_time
    recent = units[(units["sale_date"] >= start) & (units["sale_date"] <= end.end_time)]
    sold = recent.groupby(by)["pcs"].sum()
    sold = sold[sold > 0]
    return sold / sold.sum(), sold


# ── D. TEST ──────────────────────────────────────────────────────────────────
def test_split(units, total_model):
    """For each test month: top-down = total forecast x band shares; bottom-up = each band's own forecast.
    Scored on each band's 3-month total."""
    pcs = s2.monthly(units)["pcs"]
    bands = {b: festival_model(units[units["weight_band"] == b]) for b in units["weight_band"].unique()}
    band_pcs = {b: monthly_pcs(units[units["weight_band"] == b]) for b in bands}
    rows = []
    for origin in pd.period_range(s2.FIRST_ORIGIN, s2.LAST_MONTH - s2.H, freq="M"):
        targets = [origin + h for h in range(1, s2.H + 1)]
        total = total_model.forecast(pcs[:origin], targets, with_month_index=False).sum()
        sh, _ = shares(units, origin, "weight_band")
        for b, model in bands.items():
            actual = sum(band_pcs[b].get(t, 0) for t in targets)
            rows.append({"origin": origin, "band": b, "actual": actual,
                         "top-down": total * sh.get(b, 0.0),
                         "bottom-up": max(model.forecast(band_pcs[b][:origin], targets, False).sum(), 0)})
    return pd.DataFrame(rows)


def test_category(units, total_model, first_origin="2025-04"):
    """Same test for ct band x category, from Apr 2025 (12 months after the category rename)."""
    pcs = s2.monthly(units)["pcs"]
    u = units.assign(month=units["sale_date"].dt.to_period("M"))
    rows = []
    for origin in pd.period_range(pd.Period(first_origin, "M"), s2.LAST_MONTH - s2.H, freq="M"):
        targets = [origin + h for h in range(1, s2.H + 1)]
        total = total_model.forecast(pcs[:origin], targets, with_month_index=False).sum()
        sh, _ = shares(units, origin, ["weight_band", "category"])
        actual = u[u["month"].isin(targets)].groupby(["weight_band", "category"])["pcs"].sum()
        cells = sh.index.union(actual.index)
        rows.append(pd.DataFrame({"origin": origin, "forecast": total * sh.reindex(cells, fill_value=0),
                                  "actual": actual.reindex(cells, fill_value=0)}))
    return pd.concat(rows)


def acc(f, a):
    return round(s2.accuracy(np.asarray(f), np.asarray(a)), 1)


def main():
    global UNITS, EVENTS
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="re-read the stock from the database")
    args = ap.parse_args()
    pd.set_option("display.width", 220)
    pd.set_option("display.max_rows", 100)

    # A
    UNITS = pd.read_parquet(s2.LINES_FILE) if s2.LINES_FILE.exists() else s2.fetch_units()
    UNITS["weight_band"] = UNITS["weight_band"].fillna("weight not recorded")
    UNITS["category"] = UNITS["category"].fillna("(none)")
    stock = fetch_stock() if args.refresh or not STOCK_FILE.exists() else pd.read_parquet(STOCK_FILE)
    stock["weight_band"] = stock["weight_band"].fillna("weight not recorded")
    stock["category"] = stock["category"].fillna("(none)")
    EVENTS = s2b.build_events(s2b.festival_dates())
    print(f"A. DATA  {len(UNITS):,} pieces sold (to {UNITS['sale_date'].max():%d %b %Y}); "
          f"{len(stock):,} pieces in stock on {pd.Timestamp(stock['snapshot_date'].iloc[0]):%d %b %Y}")

    # B
    total_model = festival_model(UNITS)
    pcs = s2.monthly(UNITS)["pcs"]
    targets = [s2.LAST_MONTH + h for h in range(1, s2.H + 1)]
    f_months = total_model.forecast(pcs, targets, with_month_index=False)
    total = f_months.sum()
    print(f"\nB. FORECAST  {s2.ITEM}, Festival method: " +
          ", ".join(f"{t}: {v:.0f}" for t, v in zip(targets, f_months)) + f"  -> {total:.0f} pcs in 3 months")

    # C
    sh, sold = shares(UNITS, s2.LAST_MONTH, ["weight_band", "category"])
    cells = pd.DataFrame({"sold 12m": sold, "share %": 100 * sh})
    cells["forecast 3m"] = np.where(cells["sold 12m"] >= MIN_SALES, total * sh, np.nan)
    recent = UNITS[UNITS["sale_date"] >= (s2.LAST_MONTH - PRICE_MONTHS + 1).start_time]
    price = recent.groupby("weight_band")["value"].sum() / recent.groupby("weight_band")["pcs"].sum()
    cells["price/pc"] = cells.index.get_level_values(0).map(price)
    cells["amount 3m (Rs L)"] = cells["forecast 3m"] * cells["price/pc"] / 1e5

    # E
    held = stock.groupby(["weight_band", "category"]).agg(stock_pcs=("pcs", "sum"), stock_value=("value", "sum"))
    cells = cells.join(held, how="outer").fillna({"sold 12m": 0, "share %": 0, "stock_pcs": 0, "stock_value": 0})
    cells["months of cover"] = cells["stock_pcs"] / (cells["forecast 3m"] / s2.H)
    order = {b: i for i, b in enumerate(BAND_ORDER)}
    cells = cells.sort_index(key=lambda ix: ix.map(order) if ix.name == "weight_band" else ix)

    band = cells.groupby(level=0, sort=False)[["sold 12m", "share %", "forecast 3m", "amount 3m (Rs L)",
                                               "stock_pcs"]].sum(min_count=1)
    band["months of cover"] = band["stock_pcs"] / (band["forecast 3m"] / s2.H)
    print("\nC+E. BY CT BAND")
    print(band.round(1).to_string())
    print("\nC+E. BY CT BAND x CATEGORY (no forecast where fewer than "
          f"{MIN_SALES} sold in 12 months)")
    show = cells[(cells["sold 12m"] > 0) | (cells["stock_pcs"] > 0)]
    print(show.drop(columns=["stock_value"]).round(1).to_string())
    no_fc = cells[cells["forecast 3m"].isna()]
    print(f"   cells without a forecast: {len(no_fc)} holding {no_fc['stock_pcs'].sum():.0f} pcs, "
          f"Rs {no_fc['stock_value'].sum() / 1e7:.2f} Cr -> for a person to review")

    # D
    t = test_split(UNITS, total_model)
    print(f"\nD. TEST  ct band 3-month totals, {t['origin'].nunique()} tests")
    print(f"   top-down (total x shares): {acc(t['top-down'], t['actual'])}%   "
          f"bottom-up (each band alone): {acc(t['bottom-up'], t['actual'])}%")
    by = t.groupby("band").apply(lambda g: pd.Series({"actual": g["actual"].sum(),
                                                       "top-down %": acc(g["top-down"], g["actual"]),
                                                       "bottom-up %": acc(g["bottom-up"], g["actual"])}),
                                 include_groups=False)
    print(by.reindex([b for b in BAND_ORDER if b in by.index]).to_string())
    c = test_category(UNITS, total_model)
    print(f"   ct band x category, {c['origin'].nunique()} tests from Apr 2025: top-down "
          f"{acc(c['forecast'], c['actual'])}%")

    cells.to_csv(s2.OUT / "step3_split.csv")
    print(f"\nSaved: {s2.OUT / 'step3_split.csv'}")


if __name__ == "__main__":
    main()
