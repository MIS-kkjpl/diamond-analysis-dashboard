"""
Run the calculation audit:  python -m kkj.audit
  -> data/audit/calc_audit_<stamp>.xlsx   (Summary, Review, Comparison, Trace, Reconciliation, Monthly sales, Edge cases)
     data/audit/calc_audit_latest.json    (counts the Data quality page shows)
     data/audit/calc_audit_latest.pkl     (comparison + trace rows for the product page)
Reads only (READ ONLY transaction as powerbi_reader); writes nothing to the database.
"""
import math
import sys
import time
from collections import defaultdict

import numpy as np
import pandas as pd

from kkj.audit import compare as cmp
from kkj.audit import edge
from kkj.audit import extract as ex
from kkj.audit import recalc as rc

MOVE_KEYS = ["branch", "unit_name"]


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return math.nan


def _d(x):
    return pd.Timestamp(x).strftime("%d %b %Y") if x is not None and not pd.isna(x) else "–"


def in_scope(L, branch, product):
    """True when the row is inside the run's scope (branch and/or product; None = everything)."""
    b, p = L.get("scope", (None, None))
    return (b is None or branch == b) and (p is None or product == p)


class Trace:
    def __init__(self):
        self.rows = []

    def add(self, product, branch, metric, step, formula, value, source="", dates=""):
        self.rows.append({"product": product, "branch": branch, "metric": metric, "step": step, "formula": formula,
                          "value": value, "source": source, "date_range": dates})


# ── load ──────────────────────────────────────────────────────────────────────
def load(conn, log):
    rv, missing = ex.rules(conn)
    dates = ex.stock_dates(conn)
    final = ex.last_final_sales_day(conn)
    if final is None or dates.empty:
        raise SystemExit("no final sales day or no stock dates: nothing to audit")
    as_of = min(final, dates["snapshot_date"].max())
    stock_date = dates.loc[dates["snapshot_date"] <= as_of, "snapshot_date"].max()
    grid = rc.grid(as_of, dates["snapshot_date"])
    saved_turn = ex.saved_turn(conn)
    turn_as_of = pd.Timestamp(saved_turn["as_of"].iloc[0]) if len(saved_turn) else None
    turn_grid = rc.grid(turn_as_of, dates.loc[dates["snapshot_date"] <= turn_as_of, "snapshot_date"]) if turn_as_of is not None else []
    need = {stock_date} | {d for *_, d in grid if d is not None} | {d for *_, d in turn_grid if d is not None}
    log(f"as of {as_of:%d %b %Y} (final sales {final:%d %b}, stock {stock_date:%d %b}); reading {len(need)} stock dates")
    stock = ex.stock_rows(conn, dates[dates["snapshot_date"].isin(need)], rv)
    after = ex.month_ago(as_of, 15)
    if turn_as_of is not None:
        after = min(after, turn_as_of - pd.Timedelta(days=rc.FORTNIGHT_DAYS * 26))
    upto = max(as_of, turn_as_of) if turn_as_of is not None else as_of
    lines = ex.sale_lines(conn, ex.as_date(after), ex.as_date(upto), rv)
    log(f"{len(stock):,} stock label rows, {len(lines):,} sale lines ({after:%d %b %Y} – {upto:%d %b %Y})")
    labels, label_sets = ex.labels_of(conn, lines["barcode"])
    return {"rules": rv, "missing_rules": missing, "dates": dates, "final": final, "as_of": as_of,
            "stock_date": stock_date, "grid": grid, "turn_as_of": turn_as_of, "turn_grid": turn_grid,
            "stock": stock, "lines": lines, "labels": labels, "label_sets": label_sets,
            "ideal": ex.saved_ideal(conn), "turn": saved_turn, "branches": ex.branches(conn),
            "params": ex.stock_params(conn), "overrides": ex.overrides(conn), "sales_from": after}


# ── movement (product × branch) ───────────────────────────────────────────────
def movement(L, tr):
    rv, as_of = L["rules"], L["as_of"]
    su = L["stock_units"]
    sales = L["sales_units_mv"]
    sales = sales[sales["sale_date"] <= as_of]
    now = su[su["snapshot_date"] == L["stock_date"]].groupby(MOVE_KEYS)["units"].sum()
    neg = L["stock"][(L["stock"]["snapshot_date"] == L["stock_date"]) & (pd.to_numeric(L["stock"]["pcs"], errors="coerce") < 0)]
    neg_keys = set(zip(neg["branch"], neg["item_name"]))
    win = {}
    for m in (3, 6, 12):
        start, end = rc.window(as_of, m)
        win[m] = (start, end, sales[(sales["sale_date"] > start) & (sales["sale_date"] <= end)].groupby(MOVE_KEYS)["units"].sum())
    grid_dates = [d for *_, d in L["grid"] if d is not None]
    per_date = su[su["snapshot_date"].isin(grid_dates)].groupby(MOVE_KEYS + ["snapshot_date"])["units"].sum().unstack(fill_value=0)
    per_date = per_date.reindex(columns=grid_dates, fill_value=0)
    avg = per_date.mean(axis=1) if len(grid_dates) else pd.Series(dtype=float)
    first_stock = per_date.apply(lambda r: r[r > 0].index.min() if (r > 0).any() else pd.NaT, axis=1) if len(per_date) else pd.Series(dtype="datetime64[ns]")
    first_sale = sales.groupby(MOVE_KEYS)["sale_date"].min()
    keys = now.index.union(win[12][2].index)
    oldest = min(grid_dates) if grid_dates else as_of
    params = rc.product_reorder_inputs(L["ideal"])
    w = (float(rv["wd_w3"]), float(rv["wd_w6"]), float(rv["wd_w12"]))
    default_cover = float(rv["replacement_days"]) + float(rv["review_days"])
    unstored = [k for k in ("wd_w3", "wd_w6", "wd_w12") if k in L["missing_rules"]]
    wd_source = "settings wd_w3/6/12" + (" (documented defaults: not stored in config.setting)" if unstored else "")
    out = {}
    ideal_date = _d(L["ideal"]["as_of"].iloc[0]) if len(L["ideal"]) else "–"
    for k in keys:
        b, p = k
        if not in_scope(L, b, p):
            continue
        pcs = float(now.get(k, 0.0))
        s3, s6, s12 = (float(win[m][2].get(k, 0.0)) for m in (3, 6, 12))
        if not (pcs > 0 or s12 > 0):
            continue
        a = float(avg.get(k, 0.0)) if len(avg) else 0.0
        wd = rc.wd(s3, s6, s12, w)
        dos = rc.days_cover(pcs, wd)
        hold = rc.holding(a, s12)
        tn = rc.turn(s12, a)
        par = params.get((b, p))
        cover = par["cover_days"] if par else default_cover
        disp = par["dispersion"] if par else 1.0
        svc = par["service_pct"] if par else float(rv["service_c_pct"])
        mu = wd / rc.DAYS_PER_MONTH * cover
        rop = float(rc.count_cdf_quantile(mu, disp, svc / 100))
        safety = rop - mu
        fs = first_stock.get(k, pd.NaT) if len(first_stock) else pd.NaT
        fsale = first_sale.get(k, pd.NaT)
        firsts = [x for x in (fs, fsale) if not pd.isna(x)]
        new = (not firsts) or (min(firsts) > ex.month_ago(as_of, 12) and (pd.isna(fs) or fs > oldest))
        festival = s12 >= 5 and s3 > 0.6 * s12
        out[k] = dict(pcs=pcs, s3=s3, s6=s6, s12=s12, avg=a, wd=wd, dos=dos, hold=hold, turn=tn, rop=rop, safety=safety,
                      has_params=par is not None, new=new, festival=festival, negative=k in neg_keys, cover=cover)
        src_stock = L["dates"].set_index("snapshot_date").at[L["stock_date"], "source"]
        ranges = {m: f"{_d(win[m][0] + pd.Timedelta(days=1))} – {_d(win[m][1])}" for m in (3, 6, 12)}
        T = lambda metric, step, formula, value, source="", dates="": tr.add(p, b, metric, step, formula, value, source, dates)
        T("Current stock (pcs)", "input", "selling units at the branch (a set counts once)", pcs, src_stock, _d(L["stock_date"]))
        for m, s in ((3, s3), (6, s6), (12, s12)):
            T(f"Sold {m} months", "input", "net units sold (returns −1; customer-order lines left out)" if rv["fc_exclude_orders"]
              else "net units sold (returns −1)", s, "sales.v_sales_line", ranges[m])
        T("Average held (12 months)", "input", f"mean units over {len(grid_dates)} of {rc.GRID_FORTNIGHTS} fortnight "
          "snapshots, zeros included", a, "stock snapshots (best source per date)", f"{_d(oldest)} – {_d(max(grid_dates) if grid_dates else None)}")
        T("Weighted demand / month", "formula", f"{w[0] / sum(w):.2f}×{s3:g}/3 + {w[1] / sum(w):.2f}×{s6:g}/6 + "
          f"{w[2] / sum(w):.2f}×{s12:g}/12, not below 0", wd, wd_source)
        T("Days of stock", "formula", f"{pcs:g} ÷ ({wd:.4f} ÷ {rc.DAYS_PER_MONTH})", dos)
        T("Holding days", "formula", f"365 × {a:.4f} ÷ {s12:g}", hold)
        T("Stock turn (movement)", "formula", f"{s12:g} ÷ {a:.4f}", tn)
        T("Reorder point", "inputs", f"cover {cover:.2f} days, spread {disp:.4f}, service {svc:.2f}%",
          None, f"brain.ideal_stock ({par['groups']} brick groups)" if par else "defaults: replacement + review days, "
          "Poisson, grade C", ideal_date if par else "")
        T("Reorder point", "formula", f"count quantile(mean {wd:.4f} ÷ {rc.DAYS_PER_MONTH} × {cover:.2f} = {mu:.4f}, "
          f"spread {disp:.4f}, {svc:.2f}%)", rop)
        T("Safety stock", "formula", f"{rop:g} − {mu:.4f}", safety)
    return out


# ── ideal stock: decision step per product × branch ───────────────────────────
def _param(params, param, row):
    p = params[params["param"] == param] if len(params) else params
    for level, col in (("group", "brick_group"), ("product", "item_name"), ("item_group", "item_class_group")):
        hit = p[(p["level"] == level) & (p["key"] == row.get(col))] if len(p) else p
        if len(hit):
            return float(hit["value"].iloc[0])
    return None


def ideal(L, tr):
    rv, rows = L["rules"], L["ideal"].copy()
    if rows.empty:
        return {}
    rows["item_name"] = rows["item_name"].fillna("")
    shops = set(L["branches"].loc[L["branches"]["kind"] == "showroom", "erp_branch"])
    svc_of = {"A": float(rv["service_a_pct"]), "B": float(rv["service_b_pct"]), "C": float(rv["service_c_pct"])}
    out = {}
    as_of = _d(rows["as_of"].iloc[0])
    for (b, p), g in rows.groupby(["scope", "item_name"]):
        if not in_scope(L, b, p):
            continue
        steps, reasons = [], []
        for r in g.to_dict("records"):
            rep = _param(L["params"], "replacement_days", r)
            want = (rep if rep is not None else float(rv["replacement_days"])) + float(rv["review_days"])
            if abs(_f(r["cover_days"]) - want) > 1e-6:
                reasons.append(f"{r['brick_group']}: cover {r['cover_days']} saved, settings give {want:g}")
            if r.get("grade") in svc_of and abs(_f(r["service_pct"]) - svc_of[r["grade"]]) > 1e-6:
                reasons.append(f"{r['brick_group']}: service {r['service_pct']} saved, grade {r['grade']} gives {svc_of[r['grade']]:g}")
        val, src = rc.ideal_decision(g, rv, b in shops, steps)
        if g["override_pcs"].notna().any():
            reasons.append("an override fixes part of this product (not recalculated)")
        cur = float(pd.to_numeric(g["current_pcs"], errors="coerce").fillna(0).sum())
        dm = pd.to_numeric(g.get("display_months"), errors="coerce").fillna(0)
        s12 = pd.to_numeric(g.get("sold_12m"), errors="coerce").fillna(0)
        held = pd.to_numeric(g["current_pcs"], errors="coerce").fillna(0)
        proven = bool(((dm >= float(rv["stop_display_months"])) & (s12 <= 0) | (held <= 0)).all())
        st = rc.status(cur, val, rv, proven)
        excess = cur - val if st == "reduce" else 0.0
        out[(b, p)] = {"ideal": val, "from": src, "status": st, "excess": excess, "current": cur, "reasons": reasons}
        for step, formula, v in steps:
            tr.add(p, b, "Ideal stock", step, formula, v, "brain.ideal_stock (saved forecast inputs)", as_of)
        tr.add(p, b, "Excess stock", "formula", f"status {st} (held {cur:g} vs ideal {val:g}, band ±{rv['ideal_band_pct']}%, "
               f"min {rv['ideal_min_change_pcs']} pcs) -> {'held − ideal' if st == 'reduce' else '0'}", excess)
    return out


# ── weighted turn per brick group ─────────────────────────────────────────────
def weighted_turns(L, tr, log):
    saved = L["turn"]
    if saved.empty or L["turn_as_of"] is None:
        return {}
    rv, as_of = L["rules"], L["turn_as_of"]
    su = L["stock_units"].copy()
    su["group"] = rc.brick_group_key(su, rv)
    sales = L["sales_units_turn"]
    sales = sales[(sales["sale_date"] > as_of - pd.Timedelta(days=rc.FORTNIGHT_DAYS * 26)) & (sales["sale_date"] <= as_of)].copy()
    sales["group"] = rc.brick_group_key(sales, rv)
    shops = set(L["branches"].loc[L["branches"]["kind"] == "showroom", "erp_branch"])
    grid_dates = [d for *_, d in L["turn_grid"] if d is not None]
    su = su[su["snapshot_date"].isin(grid_dates)]
    shop_su, shop_sl = su[su["branch"].isin(shops)], sales[sales["branch"].isin(shops)]
    split = lambda df, keys, when: {k: g.groupby(when)["units"].sum() for k, g in df.groupby(keys)}
    held_c, sold_c = split(su, "group", "snapshot_date"), split(sales, "group", "sale_date")
    held_b = split(shop_su, ["branch", "group"], "snapshot_date")
    sold_b = split(shop_sl, ["branch", "group"], "sale_date")
    empty = pd.Series(dtype=float)
    out = {}
    seen = set()
    for r in saved.to_dict("records"):
        scope, grp = r["scope"], r["brick"]
        if not in_scope(L, scope, r.get("item_name")):
            continue
        if scope == "Company":
            hb, sb = held_c.get(grp, empty), sold_c.get(grp, empty)
        else:
            hb, sb = held_b.get((scope, grp), empty), sold_b.get((scope, grp), empty)
        steps = []
        season = {w: _f(r.get(f"season_{w}")) for w in rc.TURN_WINDOWS}
        val, pattern, res = rc.weighted_turn(hb.to_dict(), sb.sort_index(), as_of, L["turn_grid"], season, rv, steps)
        reasons = []
        if pattern in ("new", "no history") or pattern.startswith("fallback"):
            reasons.append(f"no blended turn ({pattern})")
        out[(scope, grp)] = {"turn": val, "pattern": pattern, "dash": _f(r.get("blended_turn")),
                             "current": _f(r.get("current_pcs")),
                             "dash_pattern": r.get("pattern"), "reasons": reasons}
        seen.add((scope, grp))
        for step, formula, v in steps:
            tr.add(grp, scope, "Stock turn (weighted, brick group)", step, formula, v,
                   "stock snapshots + sales.v_sales_line; season shares saved in brain.brick_turn", _d(as_of))
    # groups the audit finds with stock now or sales, that the saved table lacks
    cur = su[su["snapshot_date"] == max(grid_dates)] if grid_dates else su.iloc[0:0]
    net = sales.groupby("group")["units"].sum()
    found = {("Company", g) for g in cur["group"].unique()} | {("Company", g) for g in net[net != 0].index}
    if any(x is not None for x in L["scope"]):
        found = set()                       # only checked on a full run
    for k in sorted(found - seen):
        out[k] = {"turn": math.nan, "pattern": "", "dash": None, "dash_pattern": None, "current": math.nan,
                  "reasons": ["brick group with stock or sales is not in brain.brick_turn"]}
    log(f"weighted turn: {len(seen):,} saved brick-group rows recalculated, {len(found - seen)} missing from the saved table")
    return out


# ── reconciliation ────────────────────────────────────────────────────────────
def reconciliation(L, dash_d):
    rows = []
    roles = {L["stock_date"]: "stock date (pieces now)"}
    for i, (_, _, d) in enumerate(L["grid"]):
        if d is not None:
            roles.setdefault(d, f"fortnight {i + 1} of 26")
    missing = [f"{_d(s)} – {_d(e)}" for s, e, d in L["grid"] if d is None]
    dates = L["dates"].set_index("snapshot_date")
    su = L["stock_units"].groupby("snapshot_date")["units"].sum()
    kept = L["stock"].groupby("snapshot_date").size()
    ds = dash_d["stock"].groupby("snapshot_date")["pcs"].sum() if dash_d is not None else pd.Series(dtype=float)
    for d, role in sorted(roles.items()):
        a, b = float(su.get(d, 0)), (float(ds.get(d, math.nan)) if len(ds) else math.nan)
        rows.append({"check": "Stock snapshot", "date / month": _d(d), "role": role, "source": dates.at[d, "source"],
                     "labels in source": int(dates.at[d, "labels"]), "label rows kept": int(kept.get(d, 0)),
                     "audit units": a, "dashboard units": b, "status": "PASS" if a == b else "FAIL"})
    for m in missing:
        rows.append({"check": "Stock snapshot", "date / month": m, "role": "fortnight with no snapshot", "source": "",
                     "labels in source": None, "label rows kept": None, "audit units": None, "dashboard units": None,
                     "status": "REVIEW"})
    # calendar months: raw net pieces, audit units, dashboard units
    sl = L["lines"][L["lines"]["sale_date"] <= L["as_of"]]
    if L["rules"]["fc_exclude_orders"]:
        sl = sl[~sl["order_booked"].astype(bool)]
    au = L["sales_units_mv"][L["sales_units_mv"]["sale_date"] <= L["as_of"]]
    du = dash_d["sales"] if dash_d is not None else None
    start = (L["as_of"] - pd.DateOffset(months=12)).to_period("M")
    for per in pd.period_range(start, L["as_of"].to_period("M"), freq="M"):
        f = lambda df, c: df[df["sale_date"].dt.to_period("M") == per][c]
        a = float(f(au, "units").sum())
        b = float(f(du, "pcs").sum()) if du is not None else math.nan
        part = " (to " + _d(L["as_of"]) + ")" if per == L["as_of"].to_period("M") else ""
        rows.append({"check": "Sales by calendar month", "date / month": f"{per.strftime('%b %Y')}{part}",
                     "role": "order lines left out" if L["rules"]["fc_exclude_orders"] else "",
                     "source": "sales.v_sales_line", "labels in source": int(f(sl, "pcs").size),
                     "label rows kept": float(pd.to_numeric(f(sl, "pcs"), errors="coerce").sum()),
                     "audit units": a, "dashboard units": b, "status": "PASS" if a == b else "FAIL"})
    rec = pd.DataFrame(rows).rename(columns={"labels in source": "lines / labels in source",
                                             "label rows kept": "label rows kept / net pieces"})
    # monthly sales per product × branch
    am = au.assign(month=au["sale_date"].dt.to_period("M").astype(str)).groupby(MOVE_KEYS + ["month"])["units"].sum()
    if du is not None:
        dm = du.assign(month=du["sale_date"].dt.to_period("M").astype(str)).groupby(["branch", "item_name", "month"])["pcs"].sum()
        dm.index = dm.index.set_names(MOVE_KEYS + ["month"])
    else:
        dm = pd.Series(dtype=float)
    months = [str(p) for p in pd.period_range(start, L["as_of"].to_period("M"), freq="M")]
    mm = pd.concat([am.rename("audit"), dm.rename("dashboard")], axis=1).fillna(0).reset_index()
    mm = mm[mm["month"].isin(months)]
    mm["diff"] = mm["audit"] - mm["dashboard"]
    mm["status"] = np.where(mm["diff"] == 0, "PASS", "FAIL")
    return rec, mm.rename(columns={"unit_name": "product"})


# ── comparison ────────────────────────────────────────────────────────────────
def comparisons(L, mv_ind, ideal_ind, turn_ind, dash_t, dash_ideal):
    rows = []
    few = sum(1 for *_, d in L["grid"] if d is not None) < rc.MIN_FORTNIGHTS
    dash_t = dash_t if dash_t is not None else pd.DataFrame()
    dkeys = set(dash_t.index) if len(dash_t) else set()
    for k in sorted(set(mv_ind) | dkeys, key=lambda x: (str(x[0]), str(x[1]))):
        b, p = k
        if not in_scope(L, b, p):
            continue
        i = mv_ind.get(k)
        d = dash_t.loc[k] if k in dkeys else None
        cur = _f(d["pcs"]) if d is not None else (i["pcs"] if i else math.nan)
        g = lambda col: None if d is None else _f(d[col])
        v = lambda key: math.nan if i is None else i[key]
        base = [] if i is not None else ["the audit finds no stock or 12-month sales here"]
        hist = ["fewer than %d of 26 fortnights have a snapshot" % rc.MIN_FORTNIGHTS] if few else []
        nohist = ["sold but never in stock in the 26 fortnights (average held 0)"] if i and i["avg"] == 0 and i["s12"] > 0 else []
        new = ["first stocked or sold under 12 months ago"] if i and i["new"] else []
        neg = ["a label with negative pieces counts as one unit"] if i and i["negative"] else []
        nopar = ["no ideal-stock row: default cover, Poisson, grade C"] if i and not i["has_params"] else []
        info = "festival-season spike: last 3 months > 60% of 12 months" if i and i["festival"] else ""
        spec = [("Current stock (pcs)", "pcs", "pcs", neg), ("Sold 3 months", "sold_3m", "s3", []),
                ("Sold 6 months", "sold_6m", "s6", []), ("Sold 12 months", "sold_12m", "s12", []),
                ("Average held (12 months)", "avg_held", "avg", hist), ("Weighted demand / month", "wd", "wd", new),
                ("Days of stock", "days_of_stock", "dos", new + neg), ("Holding days", "holding_days", "hold", hist + nohist),
                ("Reorder point", "reorder_point", "rop", new + nopar), ("Safety stock", "safety", "safety", new + nopar),
                ("Stock turn (movement)", "turn", "turn", hist + nohist)]
        for metric, dcol, icol, why in spec:
            r = cmp.row(metric, p, b, g(dcol), v(icol), base + why)
            r["info"], r["current_stock"] = info, cur
            rows.append(r)
    dash_ideal = dash_ideal if dash_ideal is not None else pd.DataFrame()
    dik = set(dash_ideal.index) if len(dash_ideal) else set()
    for k in sorted(set(ideal_ind) | dik, key=lambda x: (str(x[0]), str(x[1]))):
        b, p = k
        if not in_scope(L, b, p):
            continue
        i = ideal_ind.get(k, {})
        d = dash_ideal.loc[k] if k in dik else None
        reasons = list(i.get("reasons", []))
        for metric, dcol, icol in (("Ideal stock", "ideal_pcs", "ideal"), ("Excess stock", "excess", "excess")):
            r = cmp.row(metric, p, b, None if d is None else _f(d[dcol]), i.get(icol, math.nan), reasons)
            r["current_stock"] = i.get("current", _f(d["current_pcs"]) if d is not None else math.nan)
            r["info"] = f"dashboard status {d['status']}, audit {i.get('status')}" if d is not None and d["status"] != i.get("status") else ""
            rows.append(r)
    for (scope, grp), t in sorted(turn_ind.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
        r = cmp.row("Stock turn (weighted, brick group)", grp, scope, t["dash"], t["turn"], t["reasons"])
        r["current_stock"] = t.get("current", math.nan)
        r["info"] = f"windows: dashboard {t['dash_pattern']}, audit {t['pattern']}" if t["dash_pattern"] and t["dash_pattern"] != t["pattern"].replace("fallback ", "") and "+" in t["pattern"] else ""
        rows.append(r)
    return pd.DataFrame(rows)


def review_items(L):
    items = [{"item": a, "detail": b, "kind": "assumption"} for a, b in rc.ASSUMPTIONS]
    for k in L["missing_rules"]:
        items.append({"item": f"Setting {k}", "detail": "not stored in config.setting: the dashboard and the audit both use "
                      "the documented default from kkj.rules (open Settings and save it to make it explicit)", "kind": "setting"})
    gaps = [f"{_d(s)} – {_d(e)}" for s, e, d in L["grid"] if d is None]
    if gaps:
        items.append({"item": "Fortnights without a stock snapshot", "detail": ", ".join(gaps), "kind": "data"})
    ideal_date = pd.Timestamp(L["ideal"]["as_of"].iloc[0]) if len(L["ideal"]) else None
    if ideal_date is not None and ideal_date != L["stock_date"]:
        items.append({"item": "Ideal stock date", "detail": f"saved ideal stock is from {_d(ideal_date)}; the Stock movement "
                      f"page's pieces are from {_d(L['stock_date'])}", "kind": "data"})
    return pd.DataFrame(items)


def execute(branch=None, product=None, by=None, progress=None):
    """One audit run, saved to schema audit and an Excel workbook. Returns the run id. branch / product narrow what is
    compared (the inputs are read in full either way, so the figures are the same as on a full run)."""
    from kkj import rules as app_rules
    from kkj import settings
    from kkj.audit import AUDIT_VERSION, report, store
    from kkj.audit import dashboard_side as ds

    run_id = store.start(AUDIT_VERSION, branch, product, by)
    t0 = time.time()

    def log(m):
        print(f"[{time.time() - t0:5.1f}s] {m}", flush=True)
        try:
            store.step(run_id, m)
        except Exception:                                  # progress is a nicety; never stop the run for it
            pass
        if progress:
            progress(m)
    try:
        log("reading stock, sales and settings (read-only)")
        with ex.read_only() as conn:
            L = load(conn, log)
        L["scope"] = (branch or None, product or None)
        rv = L["rules"]
        log("building selling units")
        L["stock_units"] = rc.stock_units(L["stock"])
        L["sales_units_mv"] = rc.sales_units(L["lines"], L["labels"], L["label_sets"], exclude_orders=bool(rv["fc_exclude_orders"]))
        L["sales_units_turn"] = rc.sales_units(L["lines"], L["labels"], L["label_sets"], exclude_orders=False)
        tr = Trace()
        log("recalculating stock movement")
        mv_ind = movement(L, tr)
        log("recalculating ideal stock")
        ideal_ind = ideal(L, tr)
        log("recalculating weighted stock turn")
        turn_ind = weighted_turns(L, tr, log)
        log("collecting the dashboard's figures")
        with settings.reader_engine().connect() as conn:
            dash_t, dash_d = ds.movement(conn)
            dash_ideal = ds.ideal_products(conn, app_rules.load(conn))
        if dash_d is not None and pd.Timestamp(dash_d["as_of"]) != L["as_of"]:
            raise RuntimeError(f"dashboard as of {dash_d['as_of']:%d %b %Y}, audit {L['as_of']:%d %b %Y}: a load "
                               "finished during the run; run it again")
        log("comparing")
        comp = comparisons(L, mv_ind, ideal_ind, turn_ind, dash_t, dash_ideal)
        rec, monthly = reconciliation(L, dash_d)
        if branch or product:
            monthly = monthly[[in_scope(L, b, p) for b, p in zip(monthly["branch"], monthly["product"])]]
        edges = pd.DataFrame(edge.run(ds.edge_values))
        review = review_items(L)
        summ = cmp.summary(comp)
        trace = pd.DataFrame(tr.rows, columns=["product", "branch", "metric", "step", "formula", "value", "source", "date_range"])
        log("writing the workbook and saving the results")
        path = report.write(run_id, L, comp, trace, rec, monthly, edges, review, summ)
        store.finish(run_id, L, comp, trace, summ, review, rec, monthly, edges, path.name)
        print(summ.to_string(index=False))
        return run_id
    except Exception as e:
        store.fail(run_id, f"{type(e).__name__}: {e}")
        raise


def main(argv=None):
    """python -m kkj.audit [--branch NAME] [--product NAME]"""
    import argparse
    a = argparse.ArgumentParser(prog="python -m kkj.audit")
    a.add_argument("--branch")
    a.add_argument("--product")
    args = a.parse_args(argv)
    execute(args.branch, args.product, by="command line")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
