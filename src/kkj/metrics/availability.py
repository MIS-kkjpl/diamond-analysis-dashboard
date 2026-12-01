"""
Availability and trend: how long each brick group stood on a showroom counter and how it sold, and which way each
product's sales are going.

Units: each label counts once, under its own ERP product (a pendant set = a pendant + a pair of tops). Set
products (kkj.metrics.sets) only exist since set ids began to be tagged, so they would break a five-year line.
On display = a label at a location of kind 'counter' (config.location); approval, transit, repair and safes are not.

Availability (brick group × branch, the 12 months to as_of):
    months on display    calendar months (the last 12) with at least one label on a counter in any stock reading
    pieces on display    average labels on a counter over the stock readings (none = 0)
    days on display      share of the readings with at least one label × 365
    sold per 30 days     sold / days on display × 30
    sold per piece held  sold / pieces on display
    available            months on display >= rule avail_min_months

Trend (product, company or branch):
    a = sold in the last 12 months, b = sold in the 12 months before
    real change          |a − b| > z × √(a + b)                 z = rule trend_z (chance alone moves a count by
                                                                about √ of itself)
    stock effect         expected = b × √((held now + ¼) / (held before + ¼))   held = pieces on display; the
                         exponent is rule fc_held_effect, the one the forecast measured (10% more held, ~5% more sold)
    Too few to tell      not a real change and a + b < rule trend_min_pcs
    Stable               not a real change
    New                  nothing on display a year earlier
    Follows stock        a real change, but sales against the expected are not (or go the other way)
    Growing / Declining  a real change, also against the expected
    borderline           the deciding test is within rule trend_border of z: a piece or two flips the label

Share of mix (share_trend): categories within the main Diamond Jewellery categories, and products within their
gold group (rules gold_light/medium/heavy_products; products in one group face about the same gold-price rise).
Counting share instead of pieces takes out whatever moves the whole business (festivals, footfall, gold price).
A price adjustment was tested (negative binomial on a gold-rate price index) and left out: with a shock for every
month the price effect was not measurable.
"""
import numpy as np
import pandas as pd

LABELS = ("Growing", "Declining", "Follows stock", "Stable", "New", "Too few to tell")


def windows(as_of):
    """(start of the last 12 months, start of the 12 before): each window is (start, end]."""
    as_of = pd.Timestamp(as_of)
    return as_of - pd.DateOffset(months=12), as_of - pd.DateOffset(months=24)


def held_average(stock, dates, keys):
    """Average labels on display per keys over the given stock dates (a date without any = 0).
    stock: (snapshot_date, *keys, labels)."""
    dates = set(pd.to_datetime(pd.Series(list(dates))))
    s = stock[stock["snapshot_date"].isin(dates)]
    if not dates:
        return pd.Series(dtype=float)
    return s.groupby(keys)["labels"].sum() / len(dates)


def availability(stock, sales, as_of, keys=("brick_group", "branch"), min_months=9):
    """Per keys over the 12 months to as_of. stock: counter labels (snapshot_date, *keys, labels), readings inside
    the window only are used; sales: (sale_date, *keys, labels) with returns negative."""
    keys = list(keys)
    y1, _ = windows(as_of)
    as_of = pd.Timestamp(as_of)
    months = pd.period_range(end=as_of.to_period("M"), periods=12, freq="M")
    s = stock[(stock["snapshot_date"] > y1) & (stock["snapshot_date"] <= as_of)]
    dates = s["snapshot_date"].unique()
    n = len(dates)
    per = s.groupby(keys + ["snapshot_date"])["labels"].sum()
    on = per[per > 0].reset_index()
    on["month"] = on["snapshot_date"].dt.to_period("M")
    out = pd.DataFrame({
        "months_on": on[on["month"].isin(months)].groupby(keys)["month"].nunique(),
        "readings_on": on.groupby(keys)["snapshot_date"].nunique(),
        "held": per.groupby(keys).sum() / n if n else pd.Series(dtype=float)})
    sold = sales[(sales["sale_date"] > y1) & (sales["sale_date"] <= as_of)].groupby(keys)["labels"].sum()
    out = out.join(sold.rename("sold"), how="outer").fillna(0)
    out["display_days"] = out["readings_on"] / n * 365 if n else 0.0
    with np.errstate(divide="ignore", invalid="ignore"):
        out["sold_per_30d"] = np.where(out["display_days"] > 0, out["sold"] / out["display_days"] * 30, np.nan)
        out["sold_per_held"] = np.where(out["held"] > 0, out["sold"] / out["held"], np.nan)
    out["available"] = out["months_on"] >= min_months
    return out.drop(columns="readings_on")


def trend(sales, stock, as_of, keys, z=2.0, border=0.5, min_pcs=8, held_effect=0.5):
    """Per keys: sold now (a) and before (b), last 3 months against the same 3 a year earlier, pieces on display
    now and before, expected sales from the stock change, label and borderline. sales: (sale_date, *keys, labels);
    stock: counter labels (snapshot_date, *keys, labels) covering both years."""
    keys = list(keys)
    as_of = pd.Timestamp(as_of)
    y1, y2 = windows(as_of)

    def sold(lo, hi):
        return sales[(sales["sale_date"] > lo) & (sales["sale_date"] <= hi)].groupby(keys)["labels"].sum()

    d_now = stock.loc[(stock["snapshot_date"] > y1) & (stock["snapshot_date"] <= as_of), "snapshot_date"].unique()
    d_before = stock.loc[(stock["snapshot_date"] > y2) & (stock["snapshot_date"] <= y1), "snapshot_date"].unique()
    t = pd.concat({"a": sold(y1, as_of), "b": sold(y2, y1),
                   "a3": sold(as_of - pd.DateOffset(months=3), as_of), "b3": sold(y1 - pd.DateOffset(months=3), y1),
                   "held_now": held_average(stock, d_now, keys), "held_before": held_average(stock, d_before, keys)},
                  axis=1).fillna(0.0)
    for c in ("a", "b", "a3", "b3"):
        t[c] = t[c].clip(lower=0)
    t = t[(t["a"] + t["b"]) > 0]
    a, b = t["a"].to_numpy(float), t["b"].to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        t["change"] = np.where(b > 0, a / b - 1, np.inf)
        t["change_3m"] = np.where(t["b3"] > 0, t["a3"] / t["b3"] - 1, np.where(t["a3"] > 0, np.inf, np.nan))
    diff = a - b
    z_raw = np.abs(diff) / np.sqrt(np.clip(a + b, 1, None))
    ratio = ((t["held_now"].to_numpy(float) + 0.25) / (t["held_before"].to_numpy(float) + 0.25)) ** held_effect
    expected = b * ratio
    diff_rate = a - expected
    z_rate = np.abs(diff_rate) / np.sqrt(np.clip(a + b * ratio ** 2, 1, None))
    real = z_raw > z
    real_rate = (z_rate > z) & (np.sign(diff_rate) == np.sign(diff))
    t["expected"] = expected
    t["label"] = np.select(
        [~real & (a + b < min_pcs), ~real, t["held_before"].to_numpy(float) <= 0, ~real_rate, diff > 0],
        ["Too few to tell", "Stable", "New", "Follows stock", "Growing"], "Declining")
    lab = t["label"].to_numpy()
    deciding = np.select([lab == "Stable", lab == "Follows stock", np.isin(lab, ["Growing", "Declining"])],
                         [z_raw, np.maximum(z_raw, z_rate), np.minimum(z_raw, z_rate)], np.nan)
    t["borderline"] = np.abs(deciding - z) <= border
    return t


def rolling_12m(sales, as_of, keys, start="2022-03-31"):
    """Sold in the 12 months ending at each month end from start, plus a last point at as_of when it is not a month
    end. Returns a frame: rows = keys, columns = end dates."""
    keys = list(keys)
    as_of = pd.Timestamp(as_of)
    ends = list(pd.date_range(start, as_of, freq="ME"))
    if not ends or ends[-1] != as_of.normalize():
        ends.append(as_of.normalize())
    s = sales[sales["sale_date"] <= as_of]
    daily = s.groupby(keys + ["sale_date"])["labels"].sum().unstack(keys, fill_value=0).sort_index()
    if daily.empty:
        return pd.DataFrame(columns=ends)
    cum = daily.cumsum()

    def at(day):
        upto = cum[cum.index <= day]
        return upto.iloc[-1] if len(upto) else cum.iloc[0] * 0

    rows = {e: at(e) - at(e - pd.DateOffset(months=12)) for e in ends}
    return pd.DataFrame(rows)


SHARE_LABELS = ("Growing", "Declining", "Follows stock", "Pieces and carats disagree", "Stable", "Too few to tell")


def share_trend(sales, stock, as_of, key, members, groups=None, floor=0.10, z=2.0, min_pcs=100, carats=False,
                held_effect=0.5):
    """Share of the mix, last 12 months against the 12 before, for each member of `key` within its group.

    sales: (sale_date, key, labels[, carats]); stock: counter labels (snapshot_date, key, labels).
    members: the values of key compared; groups: {member: group} (one group for all when None).
    Per member:
        share now / before          its pieces ÷ its group's pieces (carats the same way)
        stock share now / before    its average counter pieces ÷ its group's
        raw change                  share now ÷ share before − 1
        adjusted change             (share ratio) ÷ (stock-share ratio)^held_effect − 1
        z                           (p1 − expected) ÷ √(p1(1−p1)/n1 + r·p0(1−p0)/n0), expected = p0 · r^½,
                                    r = stock-share ratio (r = 1 for the raw z)
    Label: Too few to tell (fewer than min_pcs pieces in either year); Growing / Declining (adjusted change at
    least floor and |z| > z, and with carats=True the carat share moving the same way by at least floor);
    Pieces and carats disagree (pieces pass, carats don't); Follows stock (raw passes, adjusted doesn't); Stable."""
    as_of = pd.Timestamp(as_of)
    y1, y2 = windows(as_of)
    groups = groups or {m: "all" for m in members}
    members = [m for m in members if m in groups]

    def by_window(df, col, value):
        d = df[df[key].isin(members)]
        now = d[(d[col] > y1) & (d[col] <= as_of)]
        before = d[(d[col] > y2) & (d[col] <= y1)]
        if value == "held":
            n1, n0 = max(now[col].nunique(), 1), max(before[col].nunique(), 1)
            return now.groupby(key)["labels"].sum() / n1, before.groupby(key)["labels"].sum() / n0
        return now.groupby(key)[value].sum(), before.groupby(key)[value].sum()

    t = pd.DataFrame(index=pd.Index(members, name=key))
    t["group"] = [groups[m] for m in members]
    t["pcs_now"], t["pcs_before"] = (s.reindex(members).fillna(0).clip(lower=0) for s in by_window(sales, "sale_date", "labels"))
    if carats:
        t["ct_now"], t["ct_before"] = (s.reindex(members).fillna(0).clip(lower=0) for s in by_window(sales, "sale_date", "carats"))
    t["held_now"], t["held_before"] = (s.reindex(members).fillna(0) for s in by_window(stock, "snapshot_date", "held"))

    def share(col):
        tot = t.groupby("group")[col].transform("sum")
        return t[col] / tot.where(tot > 0)

    for c in ["pcs_now", "pcs_before", "held_now", "held_before"] + (["ct_now", "ct_before"] if carats else []):
        t[c.replace("pcs", "share").replace("held", "stock_share").replace("ct", "ct_share")] = share(c)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = t["share_now"] / t["share_before"]
        rk = t["stock_share_now"] / t["stock_share_before"]
        t["raw_change"] = rs - 1
        t["adj_change"] = rs / rk ** held_effect - 1
        n1 = t.groupby("group")["pcs_now"].transform("sum")
        n0 = t.groupby("group")["pcs_before"].transform("sum")
        p1, p0 = t["share_now"], t["share_before"]
        t["z_raw"] = (p1 - p0) / np.sqrt(p1 * (1 - p1) / n1 + p0 * (1 - p0) / n0)
        t["z_adj"] = (p1 - p0 * rk ** held_effect) / np.sqrt(p1 * (1 - p1) / n1 + rk * p0 * (1 - p0) / n0)
        if carats:
            t["ct_change"] = t["ct_share_now"] / t["ct_share_before"] - 1
    raw_pass = (t["raw_change"].abs() >= floor) & (t["z_raw"].abs() > z)
    adj_pass = (t["adj_change"].abs() >= floor) & (t["z_adj"].abs() > z)
    agree = ((np.sign(t["ct_change"]) == np.sign(t["adj_change"])) & (t["ct_change"].abs() >= floor)) if carats \
        else pd.Series(True, index=t.index)
    few = (t["pcs_now"] < min_pcs) | (t["pcs_before"] < min_pcs)
    t["label"] = np.select([few, adj_pass & agree & (t["adj_change"] > 0), adj_pass & agree, adj_pass, raw_pass],
                           ["Too few to tell", "Growing", "Declining", "Pieces and carats disagree", "Follows stock"],
                           "Stable")
    return t


def rolling_share(sales, as_of, key, members, start="2024-01-31"):
    """Each member's share of the members' pieces sold in the 12 months to each month end (0-1), plus as_of."""
    r = rolling_12m(sales[sales[key].isin(members)], as_of, [key], start=start)
    r = r.reindex([m for m in members if m in r.index])
    tot = r.sum(axis=0)
    return r / tot.where(tot > 0)
