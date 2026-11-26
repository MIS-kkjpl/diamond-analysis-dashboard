"""
Stock movement: how long stock lasts, when to reorder, how much of it sells, and what came in new.

Units: a set counts as one piece (kkj.metrics.sets), as in the forecast and the ideal stock. Customer-order sales
are left out of demand when the rule fc_exclude_orders is on (they are custom work, not stock demand).

Weighted demand, pieces a month (weights are rules wd_w3 / wd_w6 / wd_w12, scaled to add up to 1):

    WD = w3 × sold in the last 3 months / 3 + w6 × sold in 6 months / 6 + w12 × sold in 12 months / 12

    The 3 months also sit inside the 6 and 12, so with 0.5 / 0.3 / 0.2 each of the last 3 months weighs about 23%
    (70% together), months 4-6 about 7% each and months 7-12 under 2% each. Right after Diwali it runs high.

Days of stock (looking ahead)   = pieces on hand / (WD / 30.44)
Holding days (looking back)     = 365 / stock turn = 365 × average pieces held over 12 months / sold in 12 months
Reorder point                   = demand over the cover at the service level:
                                  mean = WD / 30.44 × cover days (replacement time + review interval), spread and
                                  service level from the ideal stock (kkj.metrics.ideal_stock.count_quantile)
Sold %                          = sold / (stock at the start + new pieces labelled in the period)
Demand trend                    = sold in the last 3 months / sold in the same 3 months a year earlier − 1
                                  (same months, so Diwali and other festivals cancel out). Growing / declining when the
                                  change is at least the rule trend_pct; too few to tell under trend_min_pcs pieces in
                                  the two periods together.
"""
import numpy as np
import pandas as pd

from kkj.metrics.ideal_stock import count_quantile

DAYS_PER_MONTH = 30.4375
MONTHS = (3, 6, 12)


def wd_weights(rules):
    """(w3, w6, w12) from the rules, scaled to add up to 1."""
    w = np.array([float(rules["wd_w3"]), float(rules["wd_w6"]), float(rules["wd_w12"])])
    if w.sum() <= 0:
        raise ValueError("weighted demand weights add up to 0")
    return tuple(w / w.sum())


def window_sold(sales, as_of, keys):
    """Net pieces sold per keys in the 3, 6 and 12 months ending on as_of (columns sold_3m, sold_6m, sold_12m)."""
    as_of = pd.Timestamp(as_of)
    s = sales[sales["sale_date"] <= as_of]
    out = []
    for m in MONTHS:
        start = as_of - pd.DateOffset(months=m)
        out.append(s[s["sale_date"] > start].groupby(list(keys))["pcs"].sum().rename(f"sold_{m}m"))
    ly_end = as_of - pd.DateOffset(months=12)
    ly = s[(s["sale_date"] > ly_end - pd.DateOffset(months=3)) & (s["sale_date"] <= ly_end)]
    out.append(ly.groupby(list(keys))["pcs"].sum().rename("sold_3m_ly"))
    return pd.concat(out, axis=1).fillna(0.0)


def demand_trend(sold_3m, sold_3m_ly, change, min_pcs):
    """(change, label) per row: change = sold_3m / sold_3m_ly - 1 (inf when nothing sold a year earlier, nan when
    too few to tell); label Growing / Declining when |change| >= change (a fraction, e.g. 0.25), else Stable;
    'Too few to tell' when the two periods together sold fewer than min_pcs pieces."""
    now, ly = np.clip(np.asarray(sold_3m, float), 0, None), np.clip(np.asarray(sold_3m_ly, float), 0, None)
    few = now + ly < min_pcs
    with np.errstate(divide="ignore", invalid="ignore"):
        pct = np.where(ly > 0, now / ly - 1, np.inf)
    pct = np.where(few, np.nan, pct)
    label = np.select([few, pct >= change, pct <= -change], ["Too few to tell", "Growing", "Declining"], "Stable")
    return pct, label


def weighted_demand(sold_3m, sold_6m, sold_12m, weights):
    """Pieces a month; never below 0 (returns can outweigh sales in a thin window)."""
    w3, w6, w12 = weights
    wd = w3 * np.asarray(sold_3m, float) / 3 + w6 * np.asarray(sold_6m, float) / 6 + w12 * np.asarray(sold_12m, float) / 12
    return np.clip(wd, 0, None)


def days_of_stock(pcs, wd):
    """Days the pieces last at WD a month: inf when there is stock but no demand, nan with neither."""
    pcs, per_day = np.asarray(pcs, float), np.asarray(wd, float) / DAYS_PER_MONTH
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(per_day > 0, pcs / per_day, np.where(pcs > 0, np.inf, np.nan))


def holding_days(avg_held, sold_12m):
    """365 / turn over 12 months: inf when held but nothing sold, nan with neither."""
    held, sold = np.asarray(avg_held, float), np.asarray(sold_12m, float)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(sold > 0, 365.0 * held / sold, np.where(held > 0, np.inf, np.nan))


def held_average(stock, grid_dates, keys):
    """Average pieces held per keys over the grid's snapshot dates, zeros included (a date where a key holds nothing
    counts as 0)."""
    dates = pd.to_datetime(pd.Series(list(grid_dates))).drop_duplicates()
    if dates.empty:
        return pd.Series(dtype=float, name="avg_held")
    s = stock[stock["snapshot_date"].isin(dates)]
    per = s.groupby(list(keys) + ["snapshot_date"])["pcs"].sum().unstack("snapshot_date")
    per = per.reindex(columns=dates.tolist()).fillna(0.0)
    return per.mean(axis=1).rename("avg_held")


def product_params(ideal_rows, rules):
    """Reorder-point inputs per (branch, item_name) from the ideal stock's rows per brick group: cover days and
    service level weighted by forecast, spread by cover demand (as kkj.metrics.ideal_stock.decide_by_product), and
    the product's ideal. Columns cover_days, dispersion, service_pct, ideal."""
    if ideal_rows is None or ideal_rows.empty:
        return pd.DataFrame(columns=["cover_days", "dispersion", "service_pct", "ideal"])
    r = ideal_rows.assign(branch=ideal_rows["scope"], item_name=ideal_rows["item_name"].fillna(""))
    for c in ("annual", "cover_days", "cover_demand", "dispersion", "service_pct", "ideal_pcs"):
        r[c] = pd.to_numeric(r[c], errors="coerce").fillna(0.0)
    r["_w"] = r["annual"].where(r["annual"] > 0, 1e-9)
    r["_cw"], r["_sw"] = r["cover_days"] * r["_w"], r["service_pct"] * r["_w"]
    r["_dw"] = r["dispersion"] * r["cover_demand"]
    g = r.groupby(["branch", "item_name"])
    p = pd.DataFrame({"w": g["_w"].sum(), "cw": g["_cw"].sum(), "sw": g["_sw"].sum(), "dw": g["_dw"].sum(),
                      "cd": g["cover_demand"].sum(), "disp_mean": g["dispersion"].mean(), "ideal": g["ideal_pcs"].sum()})
    p["cover_days"] = p["cw"] / p["w"]
    p["service_pct"] = p["sw"] / p["w"]
    p["dispersion"] = np.where(p["cd"] > 0, p["dw"] / p["cd"].where(p["cd"] > 0), p["disp_mean"])
    return p[["cover_days", "dispersion", "service_pct", "ideal"]]


def group_params(ideal_rows):
    """Reorder-point inputs per (branch, brick_group), straight from the ideal stock's rows."""
    if ideal_rows is None or ideal_rows.empty:
        return pd.DataFrame(columns=["cover_days", "dispersion", "service_pct", "ideal"])
    r = ideal_rows.rename(columns={"scope": "branch", "ideal_pcs": "ideal"}).set_index(["branch", "brick_group"])
    return r[["cover_days", "dispersion", "service_pct", "ideal"]].apply(pd.to_numeric, errors="coerce")


def reorder_point(wd, cover_days, dispersion, service_pct):
    """Pieces: demand over the cover days at the service level. 0 without demand."""
    mu = np.asarray(wd, float) / DAYS_PER_MONTH * np.asarray(cover_days, float)
    disp = np.nan_to_num(np.asarray(dispersion, float), nan=1.0)
    svc = np.nan_to_num(np.asarray(service_pct, float), nan=80.0) / 100
    return np.array([count_quantile(m, d, s) for m, d, s in zip(mu, disp, svc)], dtype=float)


def defaults_for_missing(params, index, rules):
    """params reindexed to index; rows without an ideal stock take the default cover (replacement + review days),
    a Poisson spread and grade C's service level."""
    p = params.reindex(index)
    p["cover_days"] = p["cover_days"].fillna(float(rules["replacement_days"]) + float(rules["review_days"]))
    p["dispersion"] = p["dispersion"].fillna(1.0)
    p["service_pct"] = p["service_pct"].fillna(float(rules["service_c_pct"]))
    return p


def movement_table(now, sales, held, params, rules, as_of, keys, showrooms=None):
    """One row per keys: pcs (on hand now), value, sold_3m/6m/12m, sold_3m_ly (same 3 months a year earlier),
    trend_pct, trend, wd (pieces a month), days_of_stock, avg_held, holding_days, reorder_point, ideal, at_reorder (pieces on hand at or below the reorder point while selling).

    With showrooms, at_reorder is only raised at those branches: exhibitions sell from stock sent for the event and
    hold nothing in between, so a reorder point means nothing there."""
    on_hand = now.groupby(list(keys)).agg(pcs=("pcs", "sum"), value=("value", "sum"))
    t = on_hand.join(window_sold(sales, as_of, keys), how="outer").fillna(0.0)
    t["avg_held"] = held.reindex(t.index).fillna(0.0).to_numpy() if len(held) else 0.0
    t = t[(t["pcs"] > 0) | (t["sold_12m"] > 0)]
    t["trend_pct"], t["trend"] = demand_trend(t["sold_3m"], t["sold_3m_ly"], float(rules["trend_pct"]) / 100,
                                              float(rules["trend_min_pcs"]))
    t["wd"] = weighted_demand(t["sold_3m"], t["sold_6m"], t["sold_12m"], wd_weights(rules))
    t["days_of_stock"] = days_of_stock(t["pcs"], t["wd"])
    t["holding_days"] = holding_days(t["avg_held"], t["sold_12m"])
    p = defaults_for_missing(params, t.index, rules)
    t["reorder_point"] = reorder_point(t["wd"], p["cover_days"], p["dispersion"], p["service_pct"])
    t["ideal"] = p["ideal"]
    t["at_reorder"] = (t["wd"] > 0) & (t["pcs"] <= t["reorder_point"])
    if showrooms is not None and "branch" in t.index.names:
        t["at_reorder"] &= t.index.get_level_values("branch").isin(list(showrooms))
    return t


def totals(t):
    """Days of stock and holding days for the rows of a movement table added up (company or a branch)."""
    pcs, wd, held, sold = t["pcs"].sum(), t["wd"].sum(), t["avg_held"].sum(), t["sold_12m"].sum()
    return {"pcs": pcs, "value": t["value"].sum(), "wd": wd, "sold_12m": sold, "avg_held": held,
            "days_of_stock": float(days_of_stock([pcs], [wd])[0]), "holding_days": float(holding_days([held], [sold])[0]),
            "at_reorder": int(t["at_reorder"].sum())}


# ── sold % ────────────────────────────────────────────────────────────────────
def final_sales_day(loads, today):
    """The latest day whose sales are final: a successful load covering it finished after the day ended
    (loads: date_from, date_to, finished_at). None when no day is final yet. Never today."""
    today = pd.Timestamp(today).normalize()
    best = None
    for r in loads.itertuples(index=False):
        last_closed = min(pd.Timestamp(r.date_to), pd.Timestamp(r.finished_at).normalize() - pd.Timedelta(days=1),
                          today - pd.Timedelta(days=1))
        if last_closed >= pd.Timestamp(r.date_from) and (best is None or last_closed > best):
            best = last_closed
    return best


def opening(stock_by_date, day):
    """Stock rows at the start of day: the snapshot taken that day (loaded late morning, before most sales), else
    the latest one before it. Returns (rows, snapshot date) or (empty, None)."""
    dates = stock_by_date["snapshot_date"]
    before = dates[dates <= pd.Timestamp(day)]
    if before.empty:
        return stock_by_date.iloc[0:0], None
    d = before.max()
    return stock_by_date[dates == d], d


def sold_share(stock_by_date, sales, new, start, end, keys=()):
    """Sold % for the days start..end: pieces and value sold / (stock at the start of `start` + new pieces labelled
    in start..end). Per keys (e.g. branch) when given, else one row. Columns opening_pcs, new_pcs, sold_pcs,
    sold_pct, opening_value, new_value, sold_value, sold_value_pct; plus stock_date (the opening snapshot used)."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    rows, d = opening(stock_by_date, start)
    s = sales[(sales["sale_date"] >= start) & (sales["sale_date"] <= end) & (sales["pcs"] > 0)]
    n = new[(new["label_date"] >= start) & (new["label_date"] <= end)] if new is not None else new
    k = list(keys)

    def agg(df, prefix):
        if df is None or df.empty:
            return pd.DataFrame({f"{prefix}_pcs": [], f"{prefix}_value": []})
        if not k:
            return pd.DataFrame({f"{prefix}_pcs": [df["pcs"].sum()], f"{prefix}_value": [df["value"].sum()]})
        return df.groupby(k).agg(**{f"{prefix}_pcs": ("pcs", "sum"), f"{prefix}_value": ("value", "sum")})

    t = agg(rows, "opening").join(agg(n, "new"), how="outer").join(agg(s, "sold"), how="outer").fillna(0.0)
    base_p, base_v = t["opening_pcs"] + t["new_pcs"], t["opening_value"] + t["new_value"]
    t["sold_pct"] = np.where(base_p > 0, t["sold_pcs"] / base_p.where(base_p > 0), np.nan)
    t["sold_value_pct"] = np.where(base_v > 0, t["sold_value"] / base_v.where(base_v > 0), np.nan)
    t.attrs["stock_date"] = d
    return t
