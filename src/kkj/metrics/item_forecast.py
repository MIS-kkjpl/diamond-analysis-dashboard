"""
Item forecast: pieces each item name (product) will sell in the next months, split by ct band and category.

Built from the forecast lessons (kkj.study.learn, steps 2-4). Pure functions: the caller passes sold pieces, stock
and festival dates; inputs() reads them from the database.

Units: one row per piece sold (a set or a pair of tops = 1 piece, kkj.metrics.sets), a return = -1, counted under the
item name it was stocked as. Customer-order sales are left out when the rule fc_exclude_orders is on.

1. Monthly pieces per forecast item, complete months from HISTORY_FROM. Item names listed together in the rule
   ifc_combined (e.g. "Diamond Half Set + Diamond Pendant Set": partly renamed) are forecast as one item.
2. Methods, each using only the months up to the forecast month:
     Festival           normal days x pieces per normal day (non-festival days, last 12 months)
                        + each festival window x its lift (how many normal days it is worth, averaged over past years)
                        x share of the window inside the month. Windows: Dhanteras -21..+1 days (Dussehra falls inside),
                        Akshaya Tritiya -1..0, Gudi Padwa the day. Dates: Settings -> Festivals.
     Average 12 months, Average 3 months, Weighted 6 months (weights 1..6), Exp. smoothing (alpha fitted)
3. Tests: from 24 months after the history starts, every month is a forecast month; the next ifc_horizon months are
   forecast and compared with what sold. Accuracy = 100% - pieces missed / pieces sold, on each test's total.
   The method with the best accuracy over the last ifc_pick_tests tests is used. Range = 10th..90th percentile of
   actual / forecast over the same tests.
4. Split, top-down: share of the last ifc_mix_months' sales per ct band x category (per item name first, over
   ifc_mix_months_combined, for combined items). Every cell gets its share, so the cells add up to the total; cells
   with fewer than ifc_min_cell_pcs sold are marked thin (too few sales to judge their cover).
5. Items selling fewer than ifc_min_pcs_year pieces in the last 12 months are listed, not forecast.
"""
from dataclasses import dataclass

import numpy as np
import pandas as pd

HISTORY_FROM = pd.Period("2021-06", "M")   # Apr-May 2021 were lockdown months
HISTORY_SHOWN = 36                          # months of actual sales kept beside the forecast (for the chart)
TEST_AFTER_MONTHS = 24                     # history a test needs (a year to measure festival lifts, and more)
WINDOWS = {"Dhanteras": (-21, 1), "Akshaya Tritiya": (-1, 0), "Dussehra": (0, 0), "Gudi Padwa": (0, 0)}
NO_WEIGHT = "weight not recorded"
DAY = pd.Timedelta(days=1)


@dataclass(frozen=True)
class Params:
    min_pcs_year: int = 100
    horizon: int = 3
    mix_months: int = 12
    mix_months_combined: int = 6
    min_cell_pcs: int = 3
    pick_tests: int = 24
    combined: tuple = (("Diamond Half Set", "Diamond Pendant Set"),)

    @classmethod
    def from_rules(cls, rules):
        groups = tuple(tuple(n.strip() for n in str(g).split("+") if n.strip()) for g in rules.get("ifc_combined", []))
        return cls(min_pcs_year=int(rules.get("ifc_min_pcs_year", cls.min_pcs_year)),
                   horizon=int(rules.get("ifc_horizon_months", cls.horizon)),
                   mix_months=int(rules.get("ifc_mix_months", cls.mix_months)),
                   mix_months_combined=int(rules.get("ifc_mix_months_combined", cls.mix_months_combined)),
                   min_cell_pcs=int(rules.get("ifc_min_cell_pcs", cls.min_cell_pcs)),
                   pick_tests=int(rules.get("ifc_pick_tests", cls.pick_tests)),
                   combined=tuple(g for g in groups if len(g) > 1))


# ── inputs ───────────────────────────────────────────────────────────────────
def inputs(conn, rules):
    """(sold pieces, stock pieces, festival dates) from the database, for every item name."""
    from kkj.db import queries as q
    from kkj.metrics import brick_turn as bt
    from kkj.metrics import sets

    lines = q.brick_sales(conn, HISTORY_FROM.start_time.date())
    if rules.get("fc_exclude_orders", True):
        lines = lines[~lines["order_booked"].fillna(False).astype(bool)]
    sold = bt.add_brick(sets.sales_units(lines), rules)
    sold = sold[["sale_date", "branch", "purity", "item_name", "category", "weight_band", "pcs", "value"]].assign(
        sale_date=lambda d: pd.to_datetime(d["sale_date"]))
    dates = q.stock_dates(conn)
    latest = dates.loc[dates["rank"] == 1, "snapshot_date"].max()
    held = bt.add_brick(sets.stock_units(q.brick_stock(conn, [latest])), rules)
    held = held[["snapshot_date", "branch", "purity", "item_name", "category", "weight_band", "pcs", "value"]]
    return sold, held, q.festivals(conn)


def last_complete_month(sold):
    """The last month whose sales are fully loaded: the month before the latest sale's month, unless that sale is
    on the month's last day."""
    last = pd.Timestamp(sold["sale_date"].max())
    month = last.to_period("M")
    return month if last.normalize() == month.end_time.normalize() else month - 1


def forecast_items(sold, last_month, p):
    """{forecast item: [item names]} for items selling at least p.min_pcs_year pieces in the last 12 months, and a
    frame of every item with its 12-month sales and whether it is forecast."""
    in_group = {n: " + ".join(g) for g in p.combined for n in g}
    recent = sold[(sold["sale_date"] > (last_month - 12).end_time) & (sold["sale_date"] <= last_month.end_time)]
    key = recent["item_name"].map(lambda n: in_group.get(n, n))
    per = recent.groupby(key)["pcs"].sum()
    chosen = per[per >= p.min_pcs_year].index
    groups = {k: [n for n in sold["item_name"].dropna().unique() if in_group.get(n, n) == k] for k in chosen}
    listing = pd.DataFrame({"sold_12m": per, "forecast": per.index.isin(chosen)})
    return groups, listing


# ── 1. monthly pieces ────────────────────────────────────────────────────────
def monthly(units, last_month):
    u = units.assign(month=pd.to_datetime(units["sale_date"]).dt.to_period("M"))
    m = u.groupby("month").agg(pcs=("pcs", "sum"), value=("value", "sum"))
    return m.reindex(pd.period_range(HISTORY_FROM, last_month, freq="M"), fill_value=0).astype(float)


# ── 2. methods ───────────────────────────────────────────────────────────────
def festival_events(festivals):
    """Festival windows: one row per festival and year. A window inside the Diwali season belongs to it."""
    f = festivals[festivals["name"].isin(WINDOWS)].copy()
    f["day"] = pd.to_datetime(f["day"])
    ev = pd.DataFrame([{"name": n, "start": d + WINDOWS[n][0] * DAY, "end": d + WINDOWS[n][1] * DAY}
                       for n, d in f.sort_values("day")[["name", "day"]].itertuples(index=False)],
                      columns=["name", "start", "end"])
    diwali = ev[ev["name"] == "Dhanteras"]
    inside = [n != "Dhanteras" and bool(((diwali["start"] <= s) & (diwali["end"] >= e)).any())
              for n, s, e in ev[["name", "start", "end"]].itertuples(index=False)]
    return ev[~np.array(inside, dtype=bool)].reset_index(drop=True)


class FestivalModel:
    """Pieces per normal day + festival lifts, from daily sales (see the module docstring)."""

    def __init__(self, units, events, until):
        daily = units.groupby(pd.to_datetime(units["sale_date"]).dt.normalize())["pcs"].sum()
        end = max(pd.Timestamp(until), events["end"].max() if len(events) else pd.Timestamp(until))
        self.daily = daily.reindex(pd.date_range(HISTORY_FROM.start_time, end), fill_value=0).astype(float)
        self.events = events
        fest = np.zeros(len(self.daily), dtype=bool)
        idx = self.daily.index
        for s, e in events[["start", "end"]].itertuples(index=False):
            fest |= (idx >= s) & (idx <= e)
        self.is_fest = pd.Series(fest, index=idx)
        self.cum = self.daily.cumsum()
        self.cum_normal = self.daily.where(~self.is_fest, 0).cumsum()
        self.cum_ndays = (~self.is_fest).astype(int).cumsum()

    def _sum(self, cum, start, end):
        start = max(start, self.daily.index[0])
        if end < start:
            return 0.0
        before = cum.loc[start - DAY] if start - DAY >= self.daily.index[0] else 0.0
        return float(cum.loc[end] - before)

    def normal_rate(self, end, days=365):
        start = end - (days - 1) * DAY
        n = self._sum(self.cum_ndays, start, end)
        return self._sum(self.cum_normal, start, end) / n if n else 0.0

    def lifts(self, end):
        first = self.daily.index[0] + 365 * DAY
        out = {}
        for name, g in self.events.groupby("name"):
            r = []
            for s, e in g[["start", "end"]].itertuples(index=False):
                if e <= end and s >= first:
                    rate = self.normal_rate(s - DAY)
                    if rate > 0:
                        r.append(self._sum(self.cum, s, e) / rate)
            out[name] = float(np.mean(r)) if r else None
        return out

    def forecast(self, origin, targets):
        end = origin.end_time.normalize()
        rate, lifts = self.normal_rate(end), self.lifts(end)
        out = []
        for t in targets:
            m0, m1 = t.start_time, t.end_time.normalize()
            days = (m1 - m0).days + 1
            f = 0.0
            for name, s, e in self.events[["name", "start", "end"]].itertuples(index=False):
                overlap = (min(e, m1) - max(s, m0)).days + 1
                if overlap > 0:
                    length = (e - s).days + 1
                    days -= overlap
                    lift = lifts.get(name)
                    f += (lift if lift is not None else length) * rate * overlap / length
            out.append(f + days * rate)
        return np.array(out)


def _flat(v, n):
    return np.repeat(max(float(v), 0.0), n)


def average(k):
    return lambda hist, targets: _flat(hist.iloc[-k:].mean(), len(targets))


def weighted6(hist, targets):
    w = np.arange(1, 7)[-len(hist.iloc[-6:]):]
    return _flat((hist.iloc[-6:].values * w).sum() / w.sum(), len(targets))


def exp_smoothing(hist, targets):
    y = hist.values
    best = None
    for a in (0.05, 0.1, 0.2, 0.3, 0.5):
        level, err = y[0], 0.0
        for v in y[1:]:
            err += (v - level) ** 2
            level = a * v + (1 - a) * level
        if best is None or err < best[0]:
            best = (err, level)
    return _flat(best[1], len(targets))


SIMPLE = {"Average 12 months": average(12), "Average 3 months": average(3), "Weighted 6 months": weighted6,
          "Exp. smoothing": exp_smoothing}
METHOD_NAMES = ["Festival", *SIMPLE]


def method_forecast(name, pcs, origin, targets, model):
    if name == "Festival":
        return np.maximum(model.forecast(origin, targets), 0)
    return np.maximum(SIMPLE[name](pcs[:origin], targets), 0)


# ── 3. tests ─────────────────────────────────────────────────────────────────
def accuracy(f, a):
    a_sum = float(np.sum(a))
    return 100 * (1 - float(np.abs(np.asarray(f) - np.asarray(a)).sum()) / a_sum) if a_sum > 0 else np.nan


def backtest(pcs, model, last_month, horizon):
    """One row per (method, test month): the next `horizon` months' forecast and actual totals."""
    rows = []
    for origin in pd.period_range(HISTORY_FROM + TEST_AFTER_MONTHS, last_month - horizon, freq="M"):
        targets = [origin + h for h in range(1, horizon + 1)]
        actual = float(sum(pcs[t] for t in targets))
        for name in METHOD_NAMES:
            rows.append({"method": name, "origin": origin, "forecast": method_forecast(name, pcs, origin, targets,
                                                                                         model).sum(),
                         "actual": actual})
    return pd.DataFrame(rows, columns=["method", "origin", "forecast", "actual"])


def score(tests, pick_tests):
    """Accuracy and bias per method over all tests and over the last pick_tests tests; best (picked) first."""
    out = []
    for name, g in tests.groupby("method", sort=False):
        g = g.sort_values("origin")
        r = g.iloc[-pick_tests:]
        out.append({"method": name, "accuracy": accuracy(r["forecast"], r["actual"]),
                    "accuracy_all": accuracy(g["forecast"], g["actual"]),
                    "bias": 100 * (r["forecast"].sum() - r["actual"].sum()) / r["actual"].sum()
                    if r["actual"].sum() else np.nan, "tests": len(r)})
    s = pd.DataFrame(out).set_index("method")
    return s.sort_values(["accuracy", "accuracy_all"], ascending=False)


def forecast_range(tests, method, pick_tests):
    """10th and 90th percentile of actual / forecast over the picked tests (1, 1 when there are none)."""
    t = tests[(tests["method"] == method) & (tests["forecast"] > 0)].sort_values("origin").iloc[-pick_tests:]
    if t.empty:
        return 1.0, 1.0
    ratio = t["actual"] / t["forecast"]
    return float(ratio.quantile(0.10)), float(ratio.quantile(0.90))


# ── 4. split ─────────────────────────────────────────────────────────────────
def shares(units, last_month, months, by):
    recent = units[(units["sale_date"] > (last_month - months).end_time) & (units["sale_date"] <= last_month.end_time)]
    sold = recent.groupby(by)["pcs"].sum()
    sold = sold[sold > 0]
    return (sold / sold.sum() if sold.sum() else sold), sold


def split(units, total, last_month, p, members):
    """Forecast per item name x ct band x category: item share (combined items) x ct band x category share."""
    units = units.assign(weight_band=units["weight_band"].fillna(NO_WEIGHT), category=units["category"].fillna("–"))
    item_share = shares(units, last_month, p.mix_months_combined, "item_name")[0] if len(members) > 1 \
        else pd.Series(1.0, index=members)
    rows = []
    for item, s_item in item_share.items():
        u = units[units["item_name"] == item]
        sh, sold = shares(u, last_month, p.mix_months, ["weight_band", "category"])
        for (band, cat), share in sh.items():
            n = sold[(band, cat)]
            rows.append({"item_name": item, "weight_band": band, "category": cat, "sold_mix": float(n),
                         "share": float(s_item * share), "forecast": float(total * s_item * share),
                         "thin": bool(n < p.min_cell_pcs)})
    return pd.DataFrame(rows, columns=["item_name", "weight_band", "category", "sold_mix", "share", "forecast", "thin"])


def band_test(units, tests, method, last_month, p):
    """Accuracy of the top-down ct band split over the picked tests: picked method's total x ct band shares at each
    test month vs each band's actual."""
    units = units.assign(weight_band=units["weight_band"].fillna(NO_WEIGHT),
                         month=pd.to_datetime(units["sale_date"]).dt.to_period("M"))
    t = tests[tests["method"] == method].sort_values("origin").iloc[-p.pick_tests:]
    f, a = [], []
    for origin, total in t[["origin", "forecast"]].itertuples(index=False):
        sh, _ = shares(units, origin, p.mix_months, "weight_band")
        targets = [origin + h for h in range(1, p.horizon + 1)]
        act = units[units["month"].isin(targets)].groupby("weight_band")["pcs"].sum()
        bands = sh.index.union(act.index)
        f.extend(total * sh.reindex(bands, fill_value=0))
        a.extend(act.reindex(bands, fill_value=0))
    return accuracy(f, a) if a else np.nan


# ── 5. run ───────────────────────────────────────────────────────────────────
def run(sold, stock, festivals, rules, last_month=None):
    """Everything the Forecast page shows. Returns dict of frames:
      items:  one row per forecast item (method, accuracy, bias, range, next months, amount, stock, cover)
      months: forecast item x month: the last HISTORY_SHOWN months' actual pieces, then the forecast months
      split:  forecast item x item name x ct band x category (forecast, amount, stock)
      tests:  forecast item x method x test month
      others: item names not forecast (sold in 12 months, stock)
    """
    p = Params.from_rules(rules)
    last_month = last_month or last_complete_month(sold)
    events = festival_events(festivals)
    groups, listing = forecast_items(sold, last_month, p)
    targets = [last_month + h for h in range(1, p.horizon + 1)]
    stock = stock.assign(weight_band=stock["weight_band"].fillna(NO_WEIGHT), category=stock["category"].fillna("–"))
    sold = sold[sold["sale_date"] <= last_month.end_time]

    items, months, splits, all_tests = [], [], [], []
    for key, members in groups.items():
        u = sold[sold["item_name"].isin(members)]
        m = monthly(u, last_month)
        model = FestivalModel(u, events, targets[-1].end_time)
        tests = backtest(m["pcs"], model, last_month, p.horizon)
        sc = score(tests, p.pick_tests)
        best = sc.index[0]
        lo, hi = forecast_range(tests, best, p.pick_tests)
        f = method_forecast(best, m["pcs"], last_month, targets, model)
        total = float(f.sum())

        sp = split(u, total, last_month, p, members)
        recent = u[u["sale_date"] > (last_month - 6).end_time]
        price = (recent.assign(weight_band=recent["weight_band"].fillna(NO_WEIGHT)).groupby("weight_band")
                 .apply(lambda g: g["value"].sum() / g["pcs"].sum() if g["pcs"].sum() > 0 else np.nan,
                        include_groups=False))
        sp["price"] = sp["weight_band"].map(price)
        sp["amount"] = sp["forecast"] * sp["price"]
        held = stock[stock["item_name"].isin(members)].groupby(["item_name", "weight_band", "category"]).agg(
            stock_pcs=("pcs", "sum"), stock_value=("value", "sum")).reset_index()
        sp = sp.merge(held, on=["item_name", "weight_band", "category"], how="outer").fillna(
            {"sold_mix": 0, "share": 0, "forecast": 0, "stock_pcs": 0, "stock_value": 0})
        sp["thin"] = sp["thin"].astype("boolean").fillna(True).astype(bool)    # stock with no sale: thin
        sp.insert(0, "item", key)
        splits.append(sp)

        stock_pcs = float(held["stock_pcs"].sum())
        items.append({"item": key, "members": list(members), "method": best,
                      "accuracy": sc.loc[best, "accuracy"], "accuracy_all": sc.loc[best, "accuracy_all"],
                      "bias": sc.loc[best, "bias"], "tests": int(sc.loc[best, "tests"]),
                      "band_accuracy": band_test(u, tests, best, last_month, p),
                      "sold_12m": float(m["pcs"].iloc[-12:].sum()), "forecast": total,
                      "low": total * lo, "high": total * hi, "amount": float(sp["amount"].sum(skipna=True)),
                      "stock_pcs": stock_pcs, "stock_value": float(held["stock_value"].sum()),
                      "cover_months": stock_pcs / (total / p.horizon) if total > 0 else np.inf})
        months += [{"item": key, "month": t, "actual": float(v), "forecast": np.nan, "low": np.nan, "high": np.nan}
                   for t, v in m["pcs"].iloc[-HISTORY_SHOWN:].items()]
        months += [{"item": key, "month": t, "actual": np.nan, "forecast": float(v), "low": float(v * lo),
                    "high": float(v * hi)} for t, v in zip(targets, f)]
        all_tests.append(tests.assign(item=key))

    others = listing[~listing["forecast"]].drop(columns="forecast")
    held_all = stock.groupby("item_name").agg(stock_pcs=("pcs", "sum"), stock_value=("value", "sum"))
    others = others.join(held_all, how="outer").fillna(0)
    in_groups = {n for g in groups.values() for n in g}
    others = others[~others.index.isin(in_groups) & ~others.index.isin(groups.keys())]
    return {"last_month": last_month, "params": p,
            "items": pd.DataFrame(items).sort_values("sold_12m", ascending=False).reset_index(drop=True),
            "months": pd.DataFrame(months), "split": pd.concat(splits, ignore_index=True) if splits else pd.DataFrame(),
            "tests": pd.concat(all_tests, ignore_index=True) if all_tests else pd.DataFrame(),
            "others": others.sort_values("sold_12m", ascending=False)}
