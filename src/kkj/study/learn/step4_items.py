"""
Forecast lesson, step 4: steps 2, 2b and 3 for several item names at once.

    python -m kkj.study.learn.step4_items              # uses saved files if present
    python -m kkj.study.learn.step4_items --refresh    # re-reads sales and today's stock from the database

Read-only: reads the database, writes only files under data/study/learn/.
Same data rules, methods, tests and split as steps 2-3; for every item:
  1. which forecast method wins (38 tests, 3-month total accuracy)
  2. the Festival method's next 3 months
  3. top-down vs bottom-up by ct band, and months of cover per ct band
"""
import argparse
from datetime import date

import numpy as np
import pandas as pd

from kkj.study.learn import step2_forecast as s2
from kkj.study.learn import step2b_festivals as s2b
from kkj.study.learn import step3_split as s3

ITEMS = ["D TOPS", "D RING", "D BRACELET", "Diamond Half Set", "Diamond Pendant Set"]
# item names forecast together, then split by recent share: some Half Sets are now labelled Pendant Set (user, 2026-12-01)
COMBINED = {"Half Set + Pendant Set": ["Diamond Half Set", "Diamond Pendant Set"]}
SALES_FILE = s2.OUT / "items_units.parquet"
STOCK_FILE = s2.OUT / "items_stock.parquet"


def fetch(items):
    """Sold pieces and today's stock for the items, same rules as steps 2 and 3 (a set / pair = 1 piece)."""
    from kkj import rules as rules_mod
    from kkj import settings
    from kkj.db import queries as q
    from kkj.metrics import brick_turn as bt
    from kkj.metrics import sets

    with settings.app_engine().connect() as conn:
        rules = rules_mod.load(conn)
        lines = q.brick_sales(conn, date(2021, 4, 1))
        dates = q.stock_dates(conn)
        stock = q.brick_stock(conn, [dates.loc[dates["rank"] == 1, "snapshot_date"].max()])
    lines = lines[~lines["order_booked"].fillna(False).astype(bool)]
    sold = bt.add_brick(sets.sales_units(lines), rules)
    sold = sold[sold["item_name"].isin(items)]
    sold = sold[["sale_date", "item_name", "category", "weight_band", "pcs", "value"]].assign(
        sale_date=pd.to_datetime(sold["sale_date"]))
    held = bt.add_brick(sets.stock_units(stock), rules)
    held = held[held["item_name"].isin(items)][["snapshot_date", "item_name", "category", "weight_band", "pcs", "value"]]
    sold.to_parquet(SALES_FILE, index=False)
    held.to_parquet(STOCK_FILE, index=False)
    return sold, held


def run_item(item, units, stock, events):
    units = units.assign(weight_band=units["weight_band"].fillna("weight not recorded"))
    stock = stock.assign(weight_band=stock["weight_band"].fillna("weight not recorded"))
    s3.UNITS, s3.EVENTS = units, events
    m = s2.monthly(units)
    fm = s3.festival_model(units)
    s2.METHODS["Festival"] = lambda s, t: fm.forecast(s, t, with_month_index=False)

    sc = s2.score(s2.backtest(m["pcs"]))
    targets = [s2.LAST_MONTH + h for h in range(1, s2.H + 1)]
    f = fm.forecast(m["pcs"], targets, with_month_index=False)
    last12 = m["pcs"].iloc[-12:].sum()

    t = s3.test_split(units, fm)
    sh, _ = s3.shares(units, s2.LAST_MONTH, "weight_band")
    held = stock.groupby("weight_band")["pcs"].sum()
    band = pd.DataFrame({"forecast 3m": f.sum() * sh, "stock": held}).fillna(0)
    band["cover (months)"] = band["stock"] / (band["forecast 3m"] / s2.H)
    band = band.reindex([b for b in s3.BAND_ORDER if b in band.index])

    summary = {
        "item": item,
        "sold 12m": int(last12),
        "best method": sc.index[0],
        "best 3m acc %": sc.iloc[0]["3-month total acc %"],
        "Festival 3m acc %": sc.loc["Festival", "3-month total acc %"],
        "Avg 12m acc %": sc.loc["Average 12 months", "3-month total acc %"],
        "Festival bias %": sc.loc["Festival", "bias %"],
        "next 3m pcs": round(f.sum()),
        "monthly": " / ".join(f"{v:.0f}" for v in f),
        "band top-down %": s3.acc(t["top-down"], t["actual"]),
        "band bottom-up %": s3.acc(t["bottom-up"], t["actual"]),
        "stock pcs": int(stock["pcs"].sum()),
        "cover (months)": round(stock["pcs"].sum() / (f.sum() / s2.H), 1),
    }
    return summary, sc, band


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="re-read sales and stock from the database")
    args = ap.parse_args()
    pd.set_option("display.width", 220)

    if args.refresh or not SALES_FILE.exists():
        sold, held = fetch(ITEMS)
    else:
        sold, held = pd.read_parquet(SALES_FILE), pd.read_parquet(STOCK_FILE)
    events = s2b.build_events(s2b.festival_dates())

    rows = []
    for item in ITEMS:
        summary, sc, band = run_item(item, sold[sold["item_name"] == item], held[held["item_name"] == item], events)
        rows.append(summary)
        print(f"\n=== {item} ===")
        print(sc[["monthly acc %", "3-month total acc %", "last 12 tests acc %", "bias %"]].to_string())
        print(band.round(1).to_string())

    for name, members in COMBINED.items():
        summary, sc, band = run_item(name, sold[sold["item_name"].isin(members)],
                                     held[held["item_name"].isin(members)], events)
        rows.append(summary)
        print(f"\n=== {name} (forecast together) ===")
        print(sc[["monthly acc %", "3-month total acc %", "last 12 tests acc %", "bias %"]].to_string())
        print(band.round(1).to_string())
        # split back to the item names by their share of the last 3 / 6 / 12 months
        both = sold[sold["item_name"].isin(members)]
        for k in (3, 6, 12):
            recent = both[both["sale_date"] >= (s2.LAST_MONTH - k + 1).start_time]
            recent = recent[recent["sale_date"] <= s2.LAST_MONTH.end_time]
            share = recent.groupby("item_name")["pcs"].sum() / recent["pcs"].sum()
            print(f"   share, last {k:>2} months: " + ", ".join(f"{i} {100 * v:.0f}%" for i, v in share.items()))

    out = pd.DataFrame(rows).set_index("item")
    print("\n=== SUMMARY ===")
    print(out.to_string())
    out.to_csv(s2.OUT / "step4_items.csv")
    print(f"\nSaved: {s2.OUT / 'step4_items.csv'}")


if __name__ == "__main__":
    main()
