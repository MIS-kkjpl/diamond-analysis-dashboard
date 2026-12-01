"""Forecast pages: pieces each product will sell in the next months, by ct band and category, against stock
(kkj.metrics.item_forecast; saved by kkj.brain.item_forecast at every refresh). Display only."""
from urllib.parse import quote

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from kkj import rules as rules_mod
from kkj.metrics import item_forecast as ifc
from kkj.viz import GRID, SERIES, style
from kkj.web import charts
from kkj.web.common import engine, read, render

router = APIRouter()
BAND_ORDER = ["< 0.1ct", "0.1–0.25ct", "0.25–0.5ct", "0.5–1ct", "1–2ct", "2–5ct", "5ct +", ifc.NO_WEIGHT]
STATUS = {"low": "Low cover", "ok": "About right", "high": "High cover", "none": "No forecast", "few": "Few sales"}


def _latest():
    d = read("SELECT max(as_of) AS a FROM brain.item_forecast")
    return d["a"].iloc[0] if len(d) and pd.notna(d["a"].iloc[0]) else None


def _rules():
    with engine().connect() as conn:
        return rules_mod.load(conn)


def _status(cover, forecast, rules, thin=False):
    if thin:
        return "few"
    if forecast is None or pd.isna(forecast) or forecast <= 0:
        return "none"
    if cover < float(rules["ifc_low_cover_months"]):
        return "low"
    if cover > float(rules["ifc_high_cover_months"]):
        return "high"
    return "ok"


def _st(key):
    return (f"cover-{key}", STATUS[key])


def _month_label(d):
    return pd.Timestamp(d).strftime("%b %Y")


def _cover(stock, forecast, horizon):
    return stock / (forecast / horizon) if forecast and forecast > 0 else np.nan


@router.get("/forecast", response_class=HTMLResponse)
def forecast_list(request: Request):
    as_of = _latest()
    if as_of is None:
        return render(request, "forecast.html", "forecast", empty=True)
    rules = _rules()
    horizon = int(rules["ifc_horizon_months"])
    items = read("SELECT * FROM brain.item_forecast WHERE as_of = :a ORDER BY sold_12m DESC", a=as_of)
    months = read("SELECT item, month, forecast FROM brain.item_forecast_month WHERE as_of = :a AND forecast IS NOT NULL "
                  "ORDER BY month", a=as_of)
    others = read("SELECT * FROM brain.item_forecast_other WHERE as_of = :a AND (sold_12m > 0 OR stock_pcs > 0) "
                  "ORDER BY sold_12m DESC, stock_value DESC", a=as_of)

    month_cols = [_month_label(m) for m in sorted(months["month"].unique())]
    per_month = months.assign(m=months["month"].map(_month_label)).pivot(index="item", columns="m", values="forecast")
    t = pd.DataFrame({"Product": [(i, f"/forecast/{quote(i, safe='')}") for i in items["item"]],
                      "Sold 12 months": items["sold_12m"].astype(float)})
    for c in month_cols:
        t["Forecast · " + c] = per_month.reindex(items["item"])[c].round().to_numpy()
    t["Forecast · Next " + str(horizon) + " months"] = items["forecast"].round().to_numpy()
    t["Forecast · Likely"] = [f"{lo:,.0f}–{hi:,.0f}" for lo, hi in zip(items["low"], items["high"])]
    t["Forecast · Amount"] = items["amount"].to_numpy()
    t["Stock · In stock"] = items["stock_pcs"].astype(float).to_numpy()
    t["Stock · Cover (months)"] = items["cover_months"].round(1).to_numpy()
    t["Stock · Status"] = [_st(_status(c, f, rules)) for c, f in zip(items["cover_months"], items["forecast"])]
    t["Accuracy"] = (items["accuracy"] / 100).to_numpy()
    table = charts.table(t, {"Product": "link", "Forecast · Amount": "money", "Accuracy": "pct",
                             "Stock · Cover (months)": "dec1", "Stock · Status": "status"})

    tot_f, tot_s = items["forecast"].sum(), items["stock_pcs"].astype(float).sum()
    kpis = [("Products forecast", f"{len(items)}", f"{items['sold_12m'].astype(float).sum():,.0f} sold in 12 months"),
            (f"Next {horizon} months", f"{tot_f:,.0f} pcs", f"₹{items['amount'].sum() / 1e7:,.2f} Cr before GST"),
            ("In stock", f"{tot_s:,.0f} pcs", f"{_cover(tot_s, tot_f, horizon):.1f} months of cover"),
            ("Accuracy", f"{np.average(items['accuracy'], weights=items['sold_12m'].astype(float)):.0f}%",
             f"last {int(rules['ifc_pick_tests'])} monthly tests, weighted by sales")]

    o = others[["item_name", "sold_12m", "stock_pcs", "stock_value"]].astype({"sold_12m": float, "stock_pcs": float,
                                                                               "stock_value": float})
    t_other = charts.table(o, {"stock_value": "money"}, {"item_name": "Product", "sold_12m": "Sold 12 months",
                                                         "stock_pcs": "In stock", "stock_value": "Stock value"})
    last_month = pd.Timestamp(items["last_month"].iloc[0])
    return render(request, "forecast.html", "forecast", empty=False, as_of=as_of, t=table, kpis=kpis,
                  t_other=t_other, n_other=len(o), min_pcs=int(rules["ifc_min_pcs_year"]),
                  sales_to=last_month.strftime("%b %Y"))


def _chart(hist, fc, festivals):
    fig = go.Figure()
    fig.add_bar(x=hist["month"], y=hist["actual"], name="Sold", marker_color=SERIES[0],
                hovertemplate="%{x|%b %Y}: %{y:,.0f} pcs<extra></extra>")
    fig.add_scatter(x=fc["month"], y=fc["forecast"], name="Forecast", mode="lines+markers",
                    line=dict(color=SERIES[1], width=2), marker=dict(size=8),
                    error_y=dict(type="data", symmetric=False, array=fc["high"] - fc["forecast"],
                                 arrayminus=fc["forecast"] - fc["low"], color=SERIES[1], thickness=1.2, width=4),
                    customdata=np.stack([fc["low"], fc["high"]], axis=1),
                    hovertemplate="%{x|%b %Y}: %{y:,.0f} pcs (likely %{customdata[0]:,.0f}–%{customdata[1]:,.0f})"
                                  "<extra></extra>")
    lo, hi = hist["month"].min(), fc["month"].max() + pd.offsets.MonthEnd(0)
    for day in festivals:
        if lo <= day <= hi:
            fig.add_vline(x=day, line_color=GRID, line_width=1, line_dash="dot")
    fig.update_xaxes(tickformat="%b\n%Y")
    return style(fig, 320).to_json()


@router.get("/forecast/{item}", response_class=HTMLResponse)
def forecast_item(request: Request, item: str):
    as_of = _latest()
    row = read("SELECT * FROM brain.item_forecast WHERE as_of = :a AND item = :i", a=as_of, i=item) if as_of else None
    if row is None or row.empty:
        return render(request, "forecast_item.html", "forecast", empty=True, item=item)
    r = row.iloc[0]
    rules = _rules()
    horizon = int(rules["ifc_horizon_months"])
    months = read("SELECT * FROM brain.item_forecast_month WHERE as_of = :a AND item = :i ORDER BY month", a=as_of, i=item)
    months["month"] = pd.to_datetime(months["month"])
    split = read("SELECT * FROM brain.item_forecast_split WHERE as_of = :a AND item = :i", a=as_of, i=item)
    tests = read("SELECT method, origin, forecast, actual FROM brain.item_forecast_test WHERE as_of = :a AND item = :i",
                 a=as_of, i=item)
    fest = read("SELECT day FROM config.festival WHERE name = 'Dhanteras'")
    fig = _chart(months[months["actual"].notna()], months[months["forecast"].notna()],
                 pd.to_datetime(fest["day"]).tolist())

    for c in ("sold_mix", "share", "forecast", "amount", "stock_pcs", "stock_value"):
        split[c] = split[c].astype(float)
    order = {b: i for i, b in enumerate(BAND_ORDER)}
    min_cell = int(rules["ifc_min_cell_pcs"])
    split["thin"] = split["thin"].fillna(True).astype(bool)
    band = split.groupby("weight_band").agg(sold=("sold_mix", "sum"), forecast=("forecast", "sum"),
                                            amount=("amount", lambda s: s.sum(min_count=1)),
                                            stock=("stock_pcs", "sum"))
    band = band.sort_index(key=lambda ix: ix.map(lambda b: order.get(b, 99)))
    band["cover"] = [_cover(s, f, horizon) for s, f in zip(band["stock"], band["forecast"])]
    band["status"] = [_st(_status(c, f, rules, s < min_cell))
                      for c, f, s in zip(band["cover"], band["forecast"], band["sold"])]
    t_band = charts.table(band.reset_index(), {"amount": "money", "cover": "dec1", "status": "status"},
                          {"weight_band": "Ct band", "sold": f"Sold {int(rules['ifc_mix_months'])} months",
                           "forecast": f"Forecast {horizon} months", "amount": "Amount", "stock": "In stock",
                           "cover": "Cover (months)", "status": "Status"})

    cells = split.assign(o=split["weight_band"].map(lambda b: order.get(b, 99))).sort_values(
        ["item_name", "o", "forecast"], ascending=[True, True, False])
    cells["cover"] = [_cover(s, f, horizon) for s, f in zip(cells["stock_pcs"], cells["forecast"])]
    cells["status"] = [_st(_status(c, f, rules, t)) for c, f, t in zip(cells["cover"], cells["forecast"], cells["thin"])]
    cols = (["item_name"] if len(r["members"]) > 1 else []) + ["weight_band", "category", "sold_mix", "forecast",
                                                                "amount", "stock_pcs", "cover", "status"]
    cells["category"] = cells["category"].map(lambda c: c if isinstance(c, str) and c.strip() else "–")
    t_cells = charts.table(cells[cols], {"amount": "money", "cover": "dec1", "status": "status"},
                           {"item_name": "Product", "weight_band": "Ct band", "category": "Category",
                            "sold_mix": "Sold", "forecast": "Forecast", "amount": "Amount", "stock_pcs": "In stock",
                            "cover": "Cover (months)", "status": "Status"})
    thin = cells[cells["thin"] & (cells["stock_pcs"] > 0)]

    t_items = None
    if len(r["members"]) > 1:
        it = split.groupby("item_name").agg(share=("share", "sum"), forecast=("forecast", "sum"),
                                            stock=("stock_pcs", "sum")).reset_index()
        t_items = charts.table(it, {"share": "pct"}, {"item_name": "Product", "share": "Share",
                                                      "forecast": f"Forecast {horizon} months", "stock": "In stock"})

    pick = int(r["tests"])
    tests["origin"] = pd.to_datetime(tests["origin"])
    sc = ifc.score(tests.assign(origin=tests["origin"].dt.to_period("M")), pick).reset_index()
    t_methods = charts.table(sc[["method", "accuracy", "bias", "accuracy_all"]].assign(
        accuracy=sc["accuracy"] / 100, bias=sc["bias"] / 100, accuracy_all=sc["accuracy_all"] / 100),
        {"accuracy": "pct", "bias": "pct", "accuracy_all": "pct"},
        {"method": "Method", "accuracy": f"Accuracy, last {pick} tests", "bias": "Bias",
         "accuracy_all": "Accuracy, all tests"})
    last = tests[tests["method"] == r["method"]].sort_values("origin").tail(12)
    last = pd.DataFrame({"Made in": last["origin"].dt.strftime("%b %Y"), "Forecast": last["forecast"].round(),
                         "Sold": last["actual"]})
    t_last = charts.table(last, {}, {})

    stock = float(r["stock_pcs"])
    kpis = [(f"Next {horizon} months", f"{r['forecast']:,.0f} pcs", f"likely {r['low']:,.0f}–{r['high']:,.0f}"),
            ("Amount", f"₹{r['amount'] / 1e7:,.2f} Cr", "before GST"),
            ("In stock", f"{stock:,.0f} pcs", f"{r['cover_months']:.1f} months of cover"),
            ("Accuracy", f"{r['accuracy']:.0f}%", f"last {pick} monthly tests")]
    return render(request, "forecast_item.html", "forecast", empty=False, item=item, r=r, as_of=as_of, fig=fig,
                  kpis=kpis, t_band=t_band, t_cells=t_cells, t_items=t_items, t_methods=t_methods, t_last=t_last,
                  n_thin=len(thin), thin_pcs=float(thin["stock_pcs"].sum()),
                  thin_value=float(thin["stock_value"].sum()), horizon=horizon,
                  min_cell=int(rules["ifc_min_cell_pcs"]), band_acc=r["band_accuracy"],
                  sales_to=pd.Timestamp(r["last_month"]).strftime("%b %Y"))
