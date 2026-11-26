"""Stock movement page: days of stock, holding days, reorder point, sold % and new stock (kkj.metrics.movement)."""
import numpy as np
import pandas as pd
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from kkj import rules as rules_mod
from kkj.db import queries as q
from kkj.metrics import brick_turn as bt
from kkj.metrics import movement as mv
from kkj.metrics import sets
from kkj.viz import money
from kkj.web import charts
from kkj.web.common import cached, render

router = APIRouter()
NEW_PERIODS = (7, 30, 90)            # days the New stock section can look back over
RECENT_DAYS = 45                     # daily stock kept for sold % (30 days + a missing day or two)
# a big piece broken up and its parts labelled to sell one by one: new labels, but from stock already held, so they
# are listed apart from new stock (they still count as stock to sell in sold %)
BROKEN_UP_GROUPS = ("Broken Dia Jew",)


def movement_data(conn):
    """Everything the page needs, read once and cached: stock on the fortnight grid plus recent days, sales for 13
    months, new labels, the ideal stock's reorder inputs. as_of = the latest day with final sales and stock."""
    rules = rules_mod.load(conn)
    dates = q.stock_dates(conn)["snapshot_date"]
    final = mv.final_sales_day(q.sales_loads(conn), pd.Timestamp.now())
    if final is None or dates.empty:
        return None
    as_of = min(final, dates.max())
    grid = [d for _, d in bt.fortnight_grid(as_of, dates) if d is not None]
    recent = [d for d in dates if as_of - pd.Timedelta(days=RECENT_DAYS) <= d <= as_of]
    stock = bt.add_brick(sets.stock_units(q.brick_stock(conn, sorted(set(grid) | set(recent)))), rules)
    sales = q.brick_sales(conn, (as_of - pd.DateOffset(months=15)).date())
    if rules["fc_exclude_orders"]:
        sales = sales[~sales["order_booked"].astype(bool)]
    sales = bt.add_brick(sets.sales_units(sales[sales["sale_date"] <= as_of]), rules)
    since = min(as_of - pd.Timedelta(days=RECENT_DAYS), dates.max() - pd.Timedelta(days=max(NEW_PERIODS)))
    new = q.new_labels(conn, since.date())
    new_units = sets.stock_units(new.assign(snapshot_date=0)) if not new.empty else new
    ideal = q.read(conn, """SELECT * FROM brain.ideal_stock
                            WHERE as_of = (SELECT max(as_of) FROM brain.ideal_stock) AND scope <> 'Company'""")
    br = q.branches(conn)
    return {"rules": rules, "as_of": as_of, "stock_date": max(d for d in dates if d <= as_of), "grid": grid,
            "latest_stock": dates.max(), "stock": stock, "sales": sales, "new": new, "new_units": new_units,
            "ideal": ideal, "showrooms": set(br.loc[br["kind"] == "showroom", "erp_branch"])}


def _short(b):
    return str(b).split(" / ")[0] if isinstance(b, str) else "–"


def _days(x):
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "–"
    return "no sale" if np.isinf(x) else f"{x:,.0f}"


def _trend(pct, label):
    """'+32% growing', '-40% declining', 'new' when nothing sold a year earlier, 'too few' under the minimum."""
    if label == "Too few to tell":
        return "too few"
    if np.isinf(pct):
        return "new · growing"
    return f"{pct:+.0%} {label.lower()}".replace("-", "−")


def _branch_order(names, showrooms):
    return sorted(names, key=lambda b: (b not in showrooms, str(b)))


@router.get("/stock-movement", response_class=HTMLResponse)
def stock_movement(request: Request, branch: list[str] = Query(default=[]), product: list[str] = Query(default=[]),
                   days: int = 30):
    branch, product = [b for b in branch if b], [p for p in product if p]
    days = days if days in NEW_PERIODS else 30
    f = {"branch": branch, "product": product, "days": days}
    d = cached(movement_data, ttl=3600, stale_ok=True)
    if d is None:
        return render(request, "stock_movement.html", "stock_movement", empty=True, f=f, branches=[], products=[],
                      periods=NEW_PERIODS)
    rules, as_of, showrooms = d["rules"], d["as_of"], d["showrooms"]
    stock, sales, new = d["stock"], d["sales"], d["new"]
    now = stock[stock["snapshot_date"] == d["stock_date"]]
    all_branches = _branch_order(set(now["branch"].dropna()) | set(sales["branch"].dropna()), showrooms)
    all_products = sorted(set(now["item_name"].dropna()) | set(sales["item_name"].dropna()))

    def pick(df):
        if branch:
            df = df[df["branch"].isin(branch)]
        if product:
            df = df[df["item_name"].isin(product)]
        return df

    keys = ["branch", "item_name"]
    pnow, psales, pstock = pick(now), pick(sales), pick(stock)
    held = mv.held_average(pstock, d["grid"], keys)
    t = mv.movement_table(pnow, psales, held, mv.product_params(d["ideal"], rules), rules, as_of, keys, showrooms)
    tot = mv.totals(t)

    # ── by branch ──
    b = t.groupby(level="branch").apply(lambda g: pd.Series(mv.totals(g))).reset_index()
    b = b.set_index("branch").reindex(_branch_order(b["branch"], showrooms)).reset_index()
    b["branch"] = b["branch"].map(_short)
    b["days_of_stock"] = b["days_of_stock"].map(_days)
    b["holding_days"] = b["holding_days"].map(_days)
    t_branch = charts.table(
        b[["branch", "pcs", "value", "sold_12m", "wd", "days_of_stock", "holding_days", "at_reorder"]],
        {"pcs": "num", "value": "money", "sold_12m": "num", "wd": "dec", "at_reorder": "num"},
        {"pcs": "pieces", "sold_12m": "sold 12 months", "wd": "weighted demand / month",
         "days_of_stock": "days of stock", "holding_days": "holding days (last 12 months)",
         "at_reorder": "products at reorder point"})

    # ── by product × branch ──
    p = t.reset_index().sort_values(["at_reorder", "pcs"], ascending=[False, False])
    p["branch"] = p["branch"].map(_short)
    p["reorder"] = np.where(p["at_reorder"], "Reorder", "")
    p["trend"] = [_trend(a, b) for a, b in zip(p["trend_pct"], p["trend"])]
    p["days_of_stock"] = p["days_of_stock"].map(_days)
    p["holding_days"] = p["holding_days"].map(_days)
    t_product = charts.table(
        p[["item_name", "branch", "pcs", "sold_3m", "sold_3m_ly", "trend", "sold_6m", "sold_12m", "wd",
           "days_of_stock", "holding_days", "reorder_point", "ideal", "reorder"]],
        {"pcs": "num", "sold_3m": "num", "sold_3m_ly": "num", "sold_6m": "num", "sold_12m": "num", "wd": "dec",
         "reorder_point": "num", "ideal": "num"},
        {"item_name": "product", "pcs": "pieces", "sold_3m": "sold 3m", "sold_3m_ly": "same 3m last year",
         "sold_6m": "sold 6m", "sold_12m": "sold 12m",
         "wd": "weighted demand / month", "days_of_stock": "days of stock", "holding_days": "holding days",
         "reorder_point": "reorder point", "ideal": "ideal stock", "reorder": ""})

    # ── brick groups of the picked products ──
    t_groups = None
    if product:
        gkeys = ["branch", "brick_group"]
        gheld = mv.held_average(pstock, d["grid"], gkeys)
        g = mv.movement_table(pnow, psales, gheld, mv.group_params(d["ideal"]), rules, as_of, gkeys, showrooms)
        g = g.reset_index().sort_values(["at_reorder", "pcs"], ascending=[False, False])
        g["branch"] = g["branch"].map(_short)
        g["reorder"] = np.where(g["at_reorder"], "Reorder", "")
        g["trend"] = [_trend(a, b) for a, b in zip(g["trend_pct"], g["trend"])]
        g["days_of_stock"] = g["days_of_stock"].map(_days)
        g["holding_days"] = g["holding_days"].map(_days)
        t_groups = charts.table(
            g[["brick_group", "branch", "pcs", "sold_3m", "sold_3m_ly", "trend", "sold_6m", "sold_12m", "wd",
               "days_of_stock", "holding_days", "reorder_point", "ideal", "reorder"]],
            {"pcs": "num", "sold_3m": "num", "sold_3m_ly": "num", "sold_6m": "num", "sold_12m": "num", "wd": "dec",
             "reorder_point": "num", "ideal": "num"},
            {"brick_group": "brick group", "pcs": "pieces", "sold_3m": "sold 3m", "sold_3m_ly": "same 3m last year",
             "sold_6m": "sold 6m",
             "sold_12m": "sold 12m", "wd": "weighted demand / month", "days_of_stock": "days of stock",
             "holding_days": "holding days", "reorder_point": "reorder point", "ideal": "ideal stock", "reorder": ""})

    # ── sold % ──
    recent = pstock[pstock["snapshot_date"] >= as_of - pd.Timedelta(days=RECENT_DAYS)]
    nu = pick(d["new_units"]) if len(d["new_units"]) else d["new_units"]
    periods = [("day", as_of, as_of.strftime("%d %b")), ("mtd", as_of.replace(day=1), "month to date"),
               ("30d", as_of - pd.Timedelta(days=29), "last 30 days")]
    sold = {k: mv.sold_share(recent, psales, nu, start, as_of) for k, start, _ in periods}
    sold_kpis = [(f"Sold {label}", f"{s['sold_pct'].iloc[0]:.2%}" if len(s) and pd.notna(s["sold_pct"].iloc[0]) else "–",
                  f"{s['sold_pcs'].iloc[0]:,.0f} of {s['opening_pcs'].iloc[0] + s['new_pcs'].iloc[0]:,.0f} pcs · "
                  f"{s['sold_value_pct'].iloc[0]:.2%} of value" if len(s) else "")
                 for (k, _, label), s in zip(periods, sold.values())]
    by_b = None
    for k, start, label in periods:
        s = mv.sold_share(recent, psales, nu, start, as_of, keys=["branch"])
        s = s[["sold_pcs", "sold_pct", "sold_value_pct"]].add_prefix(f"{k}_")
        by_b = s if by_b is None else by_b.join(s, how="outer")
    by_b = by_b.fillna({c: 0 for c in by_b.columns if c.endswith("_pcs")})
    by_b = by_b.reindex(_branch_order(by_b.index, showrooms)).reset_index().rename(columns={"index": "branch"})
    by_b["branch"] = by_b["branch"].map(_short)
    day_label = as_of.strftime("%d %b")
    t_sold = charts.table(
        by_b, {c: ("pct" if c.endswith("pct") else "num") for c in by_b.columns if c != "branch"},
        {"day_sold_pcs": f"sold {day_label}", "day_sold_pct": "%", "day_sold_value_pct": "% value",
         "mtd_sold_pcs": "sold month to date", "mtd_sold_pct": "%", "mtd_sold_value_pct": "% value",
         "30d_sold_pcs": "sold 30 days", "30d_sold_pct": "%", "30d_sold_value_pct": "% value"})

    # ── new stock ──
    # new stock does not wait for final sales: the period runs back from the latest stock load
    new_to = d["latest_stock"]
    n = pick(new) if not new.empty else new
    n = n[(n["label_date"] > new_to - pd.Timedelta(days=days)) & (n["label_date"] <= new_to)] if not n.empty else n
    new_kpis, t_new_branch, t_new_product, t_new_pieces, t_broken = [], None, None, None, None
    if not n.empty:
        broken = n["item_class_group"].isin(BROKEN_UP_GROUPS)
        if broken.any():
            bu = n[broken].assign(sold_pcs=lambda x: x["pcs"].where(x["sold_on"].notna(), 0)).groupby(
                ["item_name"], dropna=False).agg(labels=("barcode", "size"), pcs=("pcs", "sum"), value=("value", "sum"),
                                                 sold=("sold_pcs", "sum")).reset_index().sort_values("value", ascending=False)
            t_broken = charts.table(bu, {"labels": "num", "pcs": "num", "value": "money", "sold": "num"},
                                    {"item_name": "product", "pcs": "pieces", "sold": "sold since"})
        n = n[~broken]
    if not n.empty:
        sold_n = n["sold_on"].notna()
        units = sets.stock_units(n.assign(snapshot_date=0))
        new_kpis = [("New pieces", f"{len(units):,}", f"{len(n):,} labels · a set counts once"),
                    ("New stock value", money(n["value"].sum()), ""),
                    ("Sold already", f"{n.loc[sold_n, 'pcs'].sum():,.0f}",
                     f"{n.loc[sold_n, 'value'].sum() / n['value'].sum():.1%} of the value" if n["value"].sum() else "")]
        nb = n.assign(sold_pcs=n["pcs"].where(sold_n, 0)).groupby("branch", dropna=False).agg(
            labels=("barcode", "size"), pcs=("pcs", "sum"), value=("value", "sum"), sold=("sold_pcs", "sum"))
        nb = nb.reindex(_branch_order(nb.index, showrooms)).reset_index()
        nb["branch"] = nb["branch"].map(_short)
        t_new_branch = charts.table(nb, {"labels": "num", "pcs": "num", "value": "money", "sold": "num"},
                                    {"branch": "where it is now", "pcs": "pieces", "sold": "sold since"})
        npd = n.assign(sold_pcs=n["pcs"].where(sold_n, 0)).groupby(["item_class_group", "item_name"], dropna=False).agg(
            pcs=("pcs", "sum"), value=("value", "sum"), sold=("sold_pcs", "sum")).reset_index()
        npd = npd.sort_values("value", ascending=False)
        t_new_product = charts.table(npd, {"pcs": "num", "value": "money", "sold": "num"},
                                     {"item_class_group": "item group", "item_name": "product", "pcs": "pieces",
                                      "sold": "sold since"})
        pieces = n.sort_values(["label_date", "barcode"], ascending=[False, True]).assign(
            branch=lambda x: x["branch"].map(_short), labelled_at=lambda x: x["labelled_at"].fillna("–"),
            sold_on=lambda x: x["sold_on"].astype(object).where(x["sold_on"].notna(), None))
        t_new_pieces = charts.table(
            pieces[["barcode", "label_date", "labelled_at", "branch", "item_name", "supplier", "pcs", "value", "sold_on"]],
            {"label_date": "date", "sold_on": "date", "pcs": "num", "value": "money"},
            {"label_date": "labelled", "labelled_at": "labelled at", "branch": "now at", "item_name": "product",
             "pcs": "pieces", "sold_on": "sold"})

    kpis = [("Days of stock", _days(tot["days_of_stock"]), f"{tot['pcs']:,.0f} pcs · {tot['wd']:,.1f} sold a month (weighted)"),
            ("Holding days", _days(tot["holding_days"]),
             f"last 12 months · turn {tot['sold_12m'] / tot['avg_held']:.2f}×" if tot["avg_held"] else "last 12 months"),
            ("At reorder point", f"{tot['at_reorder']:,}", "products at showrooms")]
    return render(request, "stock_movement.html", "stock_movement", empty=False, f=f, periods=NEW_PERIODS,
                  branches=all_branches, products=all_products, as_of=as_of, stock_date=d["stock_date"],
                  latest_stock=d["latest_stock"], new_to=new_to, kpis=kpis, sold_kpis=sold_kpis, new_kpis=new_kpis,
                  t_branch=t_branch, t_product=t_product, t_groups=t_groups, t_sold=t_sold,
                  t_new_branch=t_new_branch, t_new_product=t_new_product, t_new_pieces=t_new_pieces, t_broken=t_broken,
                  weights=mv.wd_weights(rules))
