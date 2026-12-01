"""Availability and trend page: months each brick group stood on a showroom counter and how it sold; which way each
product's sales are going (kkj.metrics.availability)."""
import numpy as np
import pandas as pd
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from kkj import rules as rules_mod
from kkj.db import queries as q
from kkj.metrics import availability as av
from kkj.metrics import brick_turn as bt
from kkj.metrics import movement as mv
from kkj.web import charts
from kkj.web.common import cached, render

router = APIRouter()
HISTORY_FROM = "2021-04-01"          # the start of the ERP sales history
TOP_LINES = 6                        # products drawn when none is picked
CATEGORY_LINES_FROM = "2024-01-31"   # first point of the category lines (today's category names began in 2023)
SHOW = {"all": "All", "available": "On display all year", "no_sale": "On display all year, no sale"}
# ERP product names that changed: old -> new
RENAMES = {"MANGALSUTRA D": "D MANGALSUTRA"}


def availability_data(conn):
    """Read once and cached: counter labels for 24 months (per product) and 12 months (per brick group), sales as
    labels since FY21 (per product) and for 12 months (per brick group)."""
    rules = rules_mod.load(conn)
    dates = q.stock_dates(conn)["snapshot_date"]
    final = mv.final_sales_day(q.sales_loads(conn), pd.Timestamp.now())
    if final is None or dates.empty:
        return None
    as_of = min(final, dates.max())
    y1, y2 = av.windows(as_of)
    d24 = [d for d in dates if y2 < d <= as_of]
    d12 = [d for d in d24 if d > y1]

    prod_stock = q.counter_products(conn, d24)
    prod_stock["item_name"] = prod_stock["item_name"].replace(RENAMES)
    sales = q.sale_labels(conn, HISTORY_FROM, as_of.date())
    if rules["fc_exclude_orders"]:
        sales = sales[~sales["order_booked"].astype(bool)]
    sales["item_name"] = sales["item_name"].replace(RENAMES)

    lab = bt.add_brick(q.counter_labels(conn, d12), rules)
    brick_stock = lab.groupby(["snapshot_date", "branch", "brick_group", "item_name"]).size().rename("labels").reset_index()
    bs = q.brick_sales(conn, y1.date())
    if rules["fc_exclude_orders"]:
        bs = bs[~bs["order_booked"].astype(bool)]
    bs = bt.add_brick(bs[(bs["sale_date"] > y1) & (bs["sale_date"] <= as_of)], rules)
    bs["labels"] = np.sign(bs["pcs"])
    brick_sales = bs.groupby(["sale_date", "branch", "brick_group", "item_name"])["labels"].sum().reset_index()

    grams = q.gold_grams_per_piece(conn, HISTORY_FROM, sorted(set(sales["item_name"].dropna()) | set(RENAMES)))
    grams["item_name"] = grams["item_name"].replace(RENAMES)
    grams = grams.groupby(["quarter", "item_name"], as_index=False)["grams"].median()

    br = q.branches(conn)
    return {"rules": rules, "as_of": as_of, "prod_stock": prod_stock, "sales": sales, "brick_stock": brick_stock,
            "brick_sales": brick_sales, "readings": len(d12), "grams": grams,
            "showrooms": sorted(br.loc[br["kind"] == "showroom", "erp_branch"])}


def _short(b):
    return str(b).split(" / ")[0] if isinstance(b, str) else "–"


def _change(x):
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "–"
    if np.isinf(x):
        return "new"
    return f"{x:+.0%}".replace("-", "−")


def _label(label, borderline):
    return f"{label} · borderline" if borderline else label


def _trend_table(t, keys, rename, groups=False):
    t = t.reset_index().sort_values("a", ascending=False)
    if "branch" in t:
        t["branch"] = t["branch"].map(_short)
    t["chg"] = t["change"].map(_change)
    t["chg3"] = t["change_3m"].map(_change)
    t["trend"] = [_label(a, b) for a, b in zip(t["label"], t["borderline"])]
    cols = keys + ["a", "b", "chg", "a3", "b3", "chg3", "held_now", "held_before"]
    if groups:
        t["gold_group"] = t["gold_group"].fillna("")
        t["grp"] = [_change(x) if g else "" for x, g in zip(t["group_share_change"], t["gold_group"])]
        cols += ["gold_group", "grp"]
    cols += ["trend"]
    return charts.table(t[cols], {"a": "num", "b": "num", "a3": "num", "b3": "num", "held_now": "num",
                                  "held_before": "num"},
                        {"item_name": "product", "a": "sold 12m", "b": "12m before", "chg": "change",
                         "a3": "sold 3m", "b3": "same 3m last year", "chg3": "change 3m",
                         "held_now": "on display", "held_before": "on display a year ago",
                         "gold_group": "gold group", "grp": "share in group (stock-adjusted)", **rename})


def _shift(a, b):
    return f"{a:.1%} → {b:.1%}" if pd.notna(a) and pd.notna(b) else "–"


def _share_table(t, key, carats=False):
    """Share-of-mix rows: shares before → now, raw and stock-adjusted change, z, label."""
    t = t.reset_index().sort_values("pcs_now", ascending=False)
    out = pd.DataFrame({key: t[key], "pcs": [f"{b:,.0f} → {a:,.0f}" for a, b in zip(t["pcs_now"], t["pcs_before"])],
                        "share": [_shift(b, a) for a, b in zip(t["share_now"], t["share_before"])]})
    if carats:
        out["carat share"] = [_shift(b, a) for a, b in zip(t["ct_share_now"], t["ct_share_before"])]
    out["stock share"] = [_shift(b, a) for a, b in zip(t["stock_share_now"], t["stock_share_before"])]
    out["raw change"] = t["raw_change"].map(_change).to_numpy()
    out["stock-adjusted change"] = t["adj_change"].map(_change).to_numpy()
    if carats:
        out["carat change"] = t["ct_change"].map(_change).to_numpy()
    out["z"] = t["z_adj"].round(1).to_numpy()
    out["trend"] = t["label"].to_numpy()
    return charts.table(out, {"z": "dec"}, {})


@router.get("/availability", response_class=HTMLResponse)
def availability(request: Request, branch: list[str] = Query(default=[]), product: list[str] = Query(default=[]),
                 show: str = "all"):
    branch, product = [b for b in branch if b], [p for p in product if p]
    show = show if show in SHOW else "all"
    f = {"branch": branch, "product": product, "show": show}
    d = cached(availability_data, ttl=3600, stale_ok=True)
    if d is None:
        return render(request, "availability.html", "availability", empty=True, f=f, branches=[], products=[], show_opts=SHOW)
    rules, as_of, showrooms = d["rules"], d["as_of"], d["showrooms"]
    trend_args = dict(z=float(rules["trend_z"]), border=float(rules["trend_border"]),
                      min_pcs=int(rules["trend_min_pcs"]), held_effect=float(rules["fc_held_effect"]))
    sales, pstock = d["sales"], d["prod_stock"]
    y1, _ = av.windows(as_of)
    products = sorted(set(sales.loc[sales["sale_date"] > y1 - pd.DateOffset(months=12), "item_name"].dropna())
                      | set(pstock["item_name"].dropna()))

    def pick(df, branches=None):
        if branch:
            df = df[df["branch"].isin(branch)]
        elif branches is not None:
            df = df[df["branch"].isin(branches)]
        if product:
            df = df[df["item_name"].isin(product)]
        return df

    # ── trend: picked branches together (all branches when none picked); stock shares from the showrooms ──
    s, st = pick(sales), pick(pstock)
    sst = pick(pstock, showrooms)
    floor, z = float(rules["share_floor_pct"]) / 100, float(rules["trend_z"])

    # categories: share of the mix within the main Diamond Jewellery categories (pieces, carats beside)
    cats = list(rules["trend_categories"])
    dj = s[s["item_class_group"] == "Diamond Jewellery"]
    tc = av.share_trend(dj, sst[sst["item_class_group"] == "Diamond Jewellery"], as_of, "category", cats,
                        floor=floor, z=z, min_pcs=int(rules["category_min_pcs"]), carats=True,
                        held_effect=float(rules["fc_held_effect"]))
    t_cat = _share_table(tc, "category", carats=True)
    rs = av.rolling_share(dj, as_of, "category", cats, start=CATEGORY_LINES_FROM)
    fig_cat = charts.rolling_lines(list(rs.columns), {c: rs.loc[c].tolist() for c in rs.index}, percent=True)

    # products: count trend for all; products in a gold group are labelled by their share within the group
    t = av.trend(s, st, as_of, ["item_name"], **trend_args)
    groups = {p: g for g in ("light", "medium", "heavy") for p in rules[f"gold_{g}_products"]}
    tg = av.share_trend(s, sst, as_of, "item_name", [p for p in groups if p in t.index], groups=groups, floor=floor,
                        z=z, min_pcs=int(rules["trend_min_pcs"]), held_effect=float(rules["fc_held_effect"]))
    t["gold_group"] = tg["group"].reindex(t.index)
    t["group_share_change"] = tg["adj_change"].reindex(t.index)
    has = t["gold_group"].notna()
    t.loc[has, "label"] = tg["label"].reindex(t.index)[has]
    t.loc[has, "borderline"] = False
    counts = t["label"].value_counts()
    kpis = [(lab, f"{int(counts.get(lab, 0))}", f"{t.loc[t['label'] == lab, 'a'].sum():,.0f} sold in 12 months")
            for lab in ("Growing", "Declining", "Follows stock", "Stable")]
    t_trend = _trend_table(t, ["item_name"], {}, groups=True)
    tb = av.trend(pick(sales, showrooms), sst, as_of, ["item_name", "branch"], **trend_args)
    tb = tb[tb["label"] != "Too few to tell"]
    t_trend_branch = _trend_table(tb, ["item_name", "branch"], {})

    lines = product or list(t.sort_values("a", ascending=False).index[:TOP_LINES])
    r12 = av.rolling_12m(s[s["item_name"].isin(lines)], as_of, ["item_name"])
    fig = charts.rolling_lines(list(r12.columns), {p: r12.loc[p].tolist() for p in lines if p in r12.index})
    gp = d["grams"][d["grams"]["item_name"].isin(lines)].pivot(index="quarter", columns="item_name", values="grams")
    fig_grams = charts.rolling_lines(list(gp.index), {p: gp[p].round(2).tolist() for p in lines if p in gp},
                                     unit="g", title_x="quarter from") if len(gp) else None

    # ── availability: brick group × showroom ──
    a = av.availability(pick(d["brick_stock"], showrooms), pick(d["brick_sales"], showrooms), as_of,
                        min_months=int(rules["avail_min_months"]))
    a = a.reset_index()
    avail = a[a["available"]]
    no_sale = avail[avail["sold"] <= 0]
    akpis = [("On display all year", f"{len(avail):,}",
              f"brick groups × branch · {int(rules['avail_min_months'])}+ of 12 months"),
             ("No sale in 12 months", f"{len(no_sale):,}", f"{no_sale['held'].sum():,.0f} pieces on display"),
             ("Sold per piece held", f"{avail['sold'].sum() / avail['held'].sum():.2f}" if avail["held"].sum() else "–",
              "on display all year, 12 months")]
    if show == "available":
        a = avail
    elif show == "no_sale":
        a = no_sale
    a = a.sort_values(["months_on", "sold", "held"], ascending=False)
    a["branch"] = a["branch"].map(_short)
    t_avail = charts.table(
        a[["brick_group", "branch", "months_on", "held", "sold", "sold_per_30d", "sold_per_held"]],
        {"months_on": "num", "held": "dec", "sold": "num", "sold_per_30d": "dec", "sold_per_held": "dec"},
        {"brick_group": "brick group", "months_on": "months on display", "held": "pieces on display",
         "sold": "sold 12m", "sold_per_30d": "sold per 30 days on display", "sold_per_held": "sold per piece held"})

    return render(request, "availability.html", "availability", empty=False, f=f, show_opts=SHOW,
                  branches=showrooms, products=products, as_of=as_of, readings=d["readings"],
                  kpis=kpis, akpis=akpis, fig=fig, fig_cat=fig_cat, fig_grams=fig_grams, t_cat=t_cat,
                  t_trend=t_trend, t_trend_branch=t_trend_branch, t_avail=t_avail,
                  z=z, floor=floor, cats=cats, cat_min=int(rules["category_min_pcs"]))
