"""
Management levels for every brick: how much of its purchasing the system can drive and how much needs a person.

    python -m kkj.study.mgmt_levels            # prints CONFIG, checks and the summary; writes nothing
    python -m kkj.study.mgmt_levels --write    # also writes data/study/brick_mgmt_levels.csv and .xlsx

Read-only. Builds on the demand study (data/study/brick_months.parquet, bricks_report.csv, meta.json, report.html)
and the existing stock turn (kkj.metrics.brick_turn.compute). Nothing is written to the database and no forecast,
ideal stock or recommendation is touched.

Levels (rules in classify(), first match wins):
  A  history < MIN_HISTORY_MONTHS                       -> Unassigned – insufficient data (classify by hand)
  B  pricey, slow, not broken/loose                     -> Level 3 – Signature Pieces (candidate, confirm)
  C  report L1, or no sale in 12 months                 -> Level 3 – Range Review
  D  L4/L5, Excellent/Good, smooth/intermittent, !rising -> Level 1 – Forecast-driven
  E  everything else                                     -> Level 2 – Hybrid (AI + Human)
Overrides from data/study/signature_overrides.csv (brick, signature_confirmed Y/N, forced_level, note).
"""
import argparse
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path("data/study")
HISTORY_FROM = pd.Timestamp("2021-04-01").date()
META = json.loads((OUT / "meta.json").read_text()) if (OUT / "meta.json").exists() else {}

CONFIG = {
    "REF_MONTH": "2026-10",                      # latest complete month; sales windows end here
    "MIN_HISTORY_MONTHS": 12,                    # rule A: months since the brick first appeared (stock or sale)
    "SIGNATURE_MIN_ASP": META.get("hv_price"),   # rule B: top-quartile price of the study's bricks (meta.hv_price)
    "SIGNATURE_MAX_ANNUAL": 6.0,                 # rule B: pieces a year over 36 months (report L1/L2 or no sale)
    "SIGNATURE_EXCLUDED_GROUPS": ["Broken Dia Jew", "LOOSE DIAMOND"],
    "SIGNATURE_MIN_DISPLAY_SHARE": 0.50,         # rule B: supporting signal only, shown in the reason
    "DISPLAY_WINDOW_MONTHS": 36,                 # months on display measured over this window (observed months)
    "FORECAST_LEVELS": ["L4", "L5"],             # rule D
    "FORECAST_SUITABILITY": ["Excellent", "Good"],
    "FORECAST_SBC": ["smooth", "intermittent"],
    "TREND_RATIO": 0.25,                         # fallback trend: s3/3 vs s12/12 differ by >= 25%
    "TREND_MIN_S12": 8,                          # fallback trend: fewer pieces in 12 months -> too few to tell
    "SIGNATURE_EXPECTED_SHARE": 0.30,            # business expectation, reported against, never tuned to
    "TURN_SEASONAL_ADJUST": False,               # turns annualised by window length, not by season
}

L1 = "Level 1 – Forecast-driven"
L2 = "Level 2 – Hybrid (AI + Human)"
L3_SIG = "Level 3 – Signature Pieces (Human-controlled)"
L3_RANGE = "Level 3 – Range Review (Human-controlled)"
UNASSIGNED = "Unassigned – insufficient data"
LEVEL_ORDER = [L1, L2, L3_SIG, L3_RANGE, UNASSIGNED]

TREND_LABEL = {"increasing": "Increasing", "decreasing": "Declining", "stable": "Stable",
               "too few to tell": "Too few to tell"}


# ── formatting ───────────────────────────────────────────────────────────────
def lakh(x):
    return "—" if x is None or pd.isna(x) else f"₹{x / 1e5:.2f}L"


def _n(x, d=1):
    return "—" if x is None or pd.isna(x) else f"{x:.{d}f}"


def _pct(x):
    return "—" if x is None or pd.isna(x) else f"{x * 100:.0f}%"


# ── the rules ────────────────────────────────────────────────────────────────
def classify(b, cfg=CONFIG, skip_signature=False):
    """(assigned level, signature status, is_signature, reason) for one brick.

    b: mapping with history_months, first_seen, asp, annual, item_group, report_level (L1..L5 or None), s6, s12, s24,
       display_share, stock_pcs, suitability, score, sbc, trend (Increasing/Declining/Stable/Too few to tell),
       tested_err. skip_signature: rule B is not tried (an override said "not signature")."""
    asp, annual, lvl = b.get("asp"), b.get("annual") or 0.0, b.get("report_level")
    floor = cfg["SIGNATURE_MIN_ASP"]
    pricey = asp is not None and not pd.isna(asp) and asp >= floor
    excluded = b.get("item_group") in cfg["SIGNATURE_EXCLUDED_GROUPS"]
    no_sale_12 = (b.get("s12") or 0) <= 0
    stock = int(b.get("stock_pcs") or 0)

    # A. too new to judge
    if b["history_months"] < cfg["MIN_HISTORY_MONTHS"]:
        return (UNASSIGNED, "Not signature", False,
                f"First seen {b.get('first_seen')}, only {b['history_months']} months of history "
                f"(< {cfg['MIN_HISTORY_MONTHS']}): classify by hand.")

    # B. Signature Piece candidate
    if not skip_signature and pricey and annual <= cfg["SIGNATURE_MAX_ANNUAL"] and not excluded:
        disp = b.get("display_share")
        shown = (f"on display {_pct(disp)} of months" if disp is not None and not pd.isna(disp)
                 else "display unknown")
        weak = (disp is None or pd.isna(disp) or disp < cfg["SIGNATURE_MIN_DISPLAY_SHARE"])
        return (L3_SIG, "Candidate – confirm", True,
                f"{_n(annual)} pcs/yr, ASP {lakh(asp)}, {shown}{' (below ' + _pct(cfg['SIGNATURE_MIN_DISPLAY_SHARE']) + ')' if weak else ''}, "
                f"{stock} in stock — Signature Piece candidate, confirm.")

    # C. Range review
    if lvl == "L1" or no_sale_12:
        status = "Possible – manual check" if (pricey and excluded) else "Not signature"
        if no_sale_12:
            why = (f"No sale in the last 12 months ({_n(b.get('s24'), 0)} in 24), {stock} in stock")
        else:
            why = f"L1, {_n(annual)} pcs/yr, {stock} in stock: over 12 months no method beat forecasting zero"
        if status != "Not signature":
            why += f"; ASP {lakh(asp)} but {b.get('item_group')} is excluded from Signature, check by hand"
        return L3_RANGE, status, False, why + " — set the range by hand."

    # D. forecast-driven
    sbc, suit, trend = b.get("sbc"), b.get("suitability"), b.get("trend")
    if (lvl in cfg["FORECAST_LEVELS"] and suit in cfg["FORECAST_SUITABILITY"] and sbc in cfg["FORECAST_SBC"]
            and trend != "Increasing"):
        err = b.get("tested_err")
        err_txt = f", tested 4-month error {_pct(err)}" if err is not None and not pd.isna(err) else ""
        return (L1, "Not signature", False,
                f"{lvl}, {_n(annual)} pcs/yr, {sbc}, {suit} (score {_n(b.get('score'))}), trend "
                f"{(trend or '').lower()}{err_txt} — follow the forecast.")

    # E. hybrid: name the trigger(s)
    why = []
    if lvl == "L2":
        why.append(f"L2, {_n(annual)} pcs/yr: study found no method beat “no sale” month to month, use sales history")
    elif lvl == "L3":
        why.append(f"L3, {_n(annual)} pcs/yr: forecast only 4-month and yearly totals")
    elif lvl in cfg["FORECAST_LEVELS"]:
        if sbc not in cfg["FORECAST_SBC"]:
            why.append(f"{sbc} demand (month sizes vary a lot)")
        if trend == "Increasing":
            why.append("rising (forecasts ran 25–35% low on rising bricks, check upward)")
        if suit not in cfg["FORECAST_SUITABILITY"]:
            why.append(f"suitability {suit} (score {_n(b.get('score'))})")
        why = [f"{lvl}, {_n(annual)} pcs/yr: " + "; ".join(why)] if why else [f"{lvl}, {_n(annual)} pcs/yr"]
    else:
        why.append(f"no study level, {_n(annual)} pcs/yr")
    return L2, "Not signature", False, why[0] + " — AI suggestion, checked by a person."


def apply_override(b, ov, cfg=CONFIG):
    """classify() with a human override row (signature_confirmed Y/N, forced_level, note) applied."""
    if ov is None:
        return classify(b, cfg)
    note = f" Note: {ov['note']}." if isinstance(ov.get("note"), str) and ov["note"].strip() else ""
    conf = str(ov.get("signature_confirmed") or "").strip().upper()
    if conf == "Y":
        res = (L3_SIG, "Confirmed", True,
               f"{_n(b.get('annual'))} pcs/yr, ASP {lakh(b.get('asp'))}, {int(b.get('stock_pcs') or 0)} in stock — "
               f"Signature Piece, confirmed by hand.{note}")
    elif conf == "N":
        lv, st, sig, why = classify(b, cfg, skip_signature=True)
        res = (lv, "Not signature (confirmed)" if st != "Possible – manual check" else st, sig,
               why + " Signature declined by hand." + note)
    else:
        res = classify(b, cfg)
    forced = ov.get("forced_level")
    if isinstance(forced, str) and forced.strip():
        forced = forced.strip()
        if forced not in LEVEL_ORDER:
            raise ValueError(f"forced_level {forced!r} for {b.get('brick')} is not one of {LEVEL_ORDER}")
        sig = forced == L3_SIG
        res = (forced, "Confirmed" if sig else res[1], sig,
               f"Forced to {forced} by hand (rules said {res[0]}: {res[3]}){note}")
    return res


# ── features ─────────────────────────────────────────────────────────────────
def report_bricks():
    """bricks_report.csv, cross-checked against the JSON embedded in report.html (stops on any difference)."""
    csv = pd.read_csv(OUT / "bricks_report.csv")
    html = OUT / "report.html"
    if html.exists():
        txt = html.read_text(encoding="utf-8")
        m = re.search(r"const D = (\{.*?\});\n", txt, re.S)
        if m:
            js = pd.DataFrame(json.loads(m.group(1))["bricks"])
            diffs = []
            if set(js["brick"]) != set(csv["brick"]):
                diffs.append(f"brick sets differ: {set(js['brick']) ^ set(csv['brick'])}")
            j = csv.merge(js, on="brick", suffixes=("_csv", "_html"))
            for c in ("level", "pcs_36m", "annual", "asp", "value_36m", "active", "observed", "zero_no_stock", "cv",
                      "last_12m", "last_24m", "trend", "sbc", "patterns", "suitability", "score", "tested_err"):
                a, h = j[f"{c}_csv"], j[f"{c}_html"]
                if a.dtype.kind in "fi" and h.dtype.kind in "fi":
                    bad = ~(np.isclose(a, h, rtol=1e-6, atol=1e-6, equal_nan=True))
                else:
                    bad = a.fillna("").astype(str) != h.fillna("").astype(str)
                for _, r in j[bad].iterrows():
                    diffs.append(f"{r['brick']}: {c} csv={r[f'{c}_csv']} html={r[f'{c}_html']}")
            if diffs:
                raise SystemExit("bricks_report.csv and report.html disagree:\n  " + "\n  ".join(diffs[:50]))
            print(f"cross-check: bricks_report.csv = report.html JSON on {len(j)} bricks")
    return csv


def monthly_features(cfg=CONFIG):
    """Per brick (all bricks ever seen) from the study's monthly frame: rolling net sales, history, display share,
    36-month activity, all-time value per piece."""
    m = pd.read_parquet(OUT / "brick_months.parquet")
    m["month"] = pd.PeriodIndex(m["month"], freq="M")
    ref = pd.Period(cfg["REF_MONTH"], "M")
    m = m[m["month"] <= ref]
    g = m.groupby("brick_group")
    f = pd.DataFrame(index=g.size().index)
    for k in (3, 6, 12, 24, 36):
        f[f"s{k}"] = m[m["month"] > ref - k].groupby("brick_group")["net_pcs"].sum().reindex(f.index, fill_value=0)
    obs = m[m["observed"]]
    f["first_seen"] = obs.groupby("brick_group")["month"].min().reindex(f.index)
    f["history_months"] = obs.groupby("brick_group").size().reindex(f.index, fill_value=0).astype(int)
    win = obs[obs["month"] > ref - cfg["DISPLAY_WINDOW_MONTHS"]]
    f["observed_36"] = win.groupby("brick_group").size().reindex(f.index, fill_value=0)
    f["display_months"] = win.groupby("brick_group")["in_stock"].sum().reindex(f.index, fill_value=0)
    f["display_share"] = f["display_months"] / f["observed_36"].where(f["observed_36"] > 0)
    f["active_36"] = win[win["pcs"] > 0].groupby("brick_group").size().reindex(f.index, fill_value=0)
    allv = m.groupby("brick_group").agg(v=("value", "sum"), p=("net_pcs", "sum"))
    f["asp_all"] = (allv["v"] / allv["p"].where(allv["p"] > 0)).reindex(f.index)
    f["item_group"] = g["item_class_group"].first()
    f["first_seen"] = f["first_seen"].astype(str).replace("NaT", None)
    return f


def stock_and_turn(cfg=CONFIG):
    """Company stock at the last reading of REF_MONTH and the 3/6/12-month turns, from kkj.metrics.brick_turn."""
    from kkj import rules as rules_mod
    from kkj import settings
    from kkj.db import queries as q
    from kkj.metrics import brick_turn as bt
    from kkj.metrics import sets
    end = pd.Period(cfg["REF_MONTH"], "M").end_time.normalize()
    with settings.app_engine().connect() as conn:
        rules = rules_mod.load(conn)
        dates = q.stock_dates(conn)["snapshot_date"]
        as_of = dates[dates <= end].max()
        grid = bt.fortnight_grid(as_of, dates[dates <= as_of])
        stock = bt.add_brick(sets.stock_units(q.brick_stock(conn, [s for _, s in grid if s is not None])), rules)
        sales = bt.add_brick(sets.sales_units(q.brick_sales(conn, HISTORY_FROM)), rules)
    sales = sales[~sales["order_booked"].fillna(False).astype(bool)]          # as in the study and the forecast
    sales = sales[pd.to_datetime(sales["sale_date"]) <= as_of]
    t = bt.compute(stock, sales, as_of, rules, level="brick_group", season=None).set_index("brick_group")
    out = t[["current_pcs", "current_value", "turn_3m", "turn_6m", "turn_12m"]].rename(
        columns={"current_pcs": "stock_pcs", "current_value": "stock_value"})
    # a brick can hold labels from several item groups (33 do): it belongs to the one with most of its value
    now = stock[stock["snapshot_date"] == stock["snapshot_date"].max()]
    v = pd.concat([sales.groupby(["brick_group", "item_class_group"])["value"].sum().clip(lower=0),
                   now.groupby(["brick_group", "item_class_group"])["value"].sum()], axis=1).fillna(0).sum(axis=1)
    top = v.reset_index(name="v").sort_values("v").drop_duplicates("brick_group", keep="last")
    out = out.join(top.set_index("brick_group")["item_class_group"].rename("main_group"), how="outer")
    return out, pd.Timestamp(as_of)


def sku(name):
    return re.sub(r"[^A-Z0-9.]+", "-", name.upper().replace("–", "-").replace("+", "PLUS")).strip("-")


def build(cfg=CONFIG):
    rep = report_bricks().set_index("brick")
    f = monthly_features(cfg)
    st, as_of = stock_and_turn(cfg)
    f = f.join(st, how="left")                          # stock bricks absent from the study frame are none
    f[["stock_pcs", "stock_value"]] = f[["stock_pcs", "stock_value"]].fillna(0)
    f["item_group"] = f["main_group"].fillna(f["item_group"])
    carry = ["level", "sbc", "cv", "trend", "patterns", "suitability", "score", "asp", "annual", "zero_no_stock",
             "active", "observed", "pcs_36m", "tested_err"]
    f = f.join(rep[carry].add_prefix("r_"), how="left")
    f["in_study"] = f["r_level"].notna()

    # numbers for bricks outside the study (no net sale in the 36 months)
    f["annual"] = np.where(f["in_study"], f["s36"] / 3, f["s36"].clip(lower=0) / 3)
    stock_ppv = f["stock_value"] / f["stock_pcs"].where(f["stock_pcs"] > 0)
    f["asp"] = f["r_asp"].fillna(f["asp_all"]).fillna(stock_ppv)
    f["asp_source"] = np.select([f["r_asp"].notna(), f["asp_all"].notna(), stock_ppv.notna()],
                                ["sales 36m", "sales since 2021", "stock label value"], "none")
    fallback = np.select([f["s12"] < cfg["TREND_MIN_S12"],
                          f["s3"] / 3 >= f["s12"] / 12 * (1 + cfg["TREND_RATIO"]),
                          f["s3"] / 3 <= f["s12"] / 12 * (1 - cfg["TREND_RATIO"])],
                         ["Too few to tell", "Increasing", "Declining"], "Stable")
    f["trend"] = f["r_trend"].map(TREND_LABEL).fillna(pd.Series(fallback, index=f.index))
    f["movement"] = np.select([f["s12"] <= 0, f["r_level"] == "L5", f["r_level"].isin(["L3", "L4"]),
                               f["r_level"].isin(["L1", "L2"])], ["Non-moving", "Fast", "Medium", "Slow"], "Slow")

    ov = load_overrides()
    res = []
    for name, r in f.iterrows():
        b = {"brick": name, "history_months": int(r["history_months"]), "first_seen": r["first_seen"],
             "asp": r["asp"], "annual": r["annual"], "item_group": r["item_group"],
             "report_level": r["r_level"] if r["in_study"] else None, "s6": r["s6"], "s12": r["s12"],
             "s24": r["s24"], "display_share": r["display_share"], "stock_pcs": r["stock_pcs"],
             "suitability": r["r_suitability"], "score": r["r_score"], "sbc": r["r_sbc"], "trend": r["trend"],
             "tested_err": r["r_tested_err"]}
        res.append(apply_override(b, ov.get(name)))
    f["level_assigned"], f["signature_status"], f["is_signature"], f["reason"] = zip(*res)
    f["sku"] = [sku(n) for n in f.index]
    return f, as_of


def load_overrides():
    path = OUT / "signature_overrides.csv"
    if not path.exists():
        return {}
    o = pd.read_csv(path, dtype=str)
    if o["brick"].duplicated().any():
        raise SystemExit(f"duplicate bricks in {path}: {o.loc[o['brick'].duplicated(), 'brick'].tolist()}")
    return {r["brick"]: r.to_dict() for _, r in o.iterrows()}


# ── outputs ──────────────────────────────────────────────────────────────────
def upload_table(f):
    pred = (f["r_sbc"].fillna("no study data") + " · " + f["r_suitability"].fillna("—"))
    freq = [f"{int(a)}/{int(o)} ({a / o:.0%})" if o else "0/0" for a, o in zip(f["active_36"], f["observed_36"])]
    return pd.DataFrame({
        "Brick SKU": f["sku"], "Brick Name": f.index, "Product Cost (asp)": f["asp"].round(0),
        "Current Stock": f["stock_pcs"].astype(int), "3M Sales": f["s3"].astype(int), "6M Sales": f["s6"].astype(int),
        "12M Sales": f["s12"].astype(int), "3M Turn": f["turn_3m"].round(2), "6M Turn": f["turn_6m"].round(2),
        "12M Turn": f["turn_12m"].round(2), "Avg Monthly Sales (12M)": (f["s12"] / 12).round(2),
        "Sales Trend": f["trend"], "Demand Predictability": pred.to_numpy(), "Sales Frequency": freq,
        "Movement Category": f["movement"], "Signature Status": f["signature_status"],
        "Assigned Level": f["level_assigned"], "Reason": f["reason"],
    }).replace([np.inf, -np.inf], np.nan).sort_values(["Assigned Level", "Brick Name"]).reset_index(drop=True)


def summary(f, cfg=CONFIG):
    n = len(f)
    lv = f.groupby("level_assigned").agg(bricks=("sku", "size"), stock_pcs=("stock_pcs", "sum"),
                                         stock_value=("stock_value", "sum")).reindex(LEVEL_ORDER, fill_value=0)
    lv["pct_bricks"] = lv["bricks"] / n
    lv["pct_stock_value"] = lv["stock_value"] / f["stock_value"].sum()
    cross = pd.crosstab(f["r_level"].fillna("not in study"), f["level_assigned"]).reindex(
        columns=LEVEL_ORDER, fill_value=0)
    sig = f[f["is_signature"]]
    facts = {
        "Total bricks": n,
        "Signature candidates (to confirm)": int((f["signature_status"] == "Candidate – confirm").sum()),
        "Signature confirmed": int((f["signature_status"] == "Confirmed").sum()),
        "Possible signature, manual check (excluded groups)": int((f["signature_status"] == "Possible – manual check").sum()),
        "Insufficient data (classify by hand)": int((f["level_assigned"] == UNASSIGNED).sum()),
        "Manual classification needed (insufficient + candidates + possible)": int(
            (f["level_assigned"] == UNASSIGNED).sum() + f["signature_status"].isin(
                ["Candidate – confirm", "Possible – manual check"]).sum()),
        "Signature share of bricks": len(sig) / n,
        "Signature share of stock value": sig["stock_value"].sum() / f["stock_value"].sum(),
        "Signature candidates with nothing in stock": int((sig["stock_pcs"] <= 0).sum()),
    }
    share = facts["Signature share of bricks"]
    exp = cfg["SIGNATURE_EXPECTED_SHARE"]
    facts["Against the ~30% expectation"] = (
        f"{share:.0%} of bricks vs ~{exp:.0%} expected"
        + (" — far apart; thresholds NOT tuned to match, review the rule inputs instead." if abs(share - exp) > 0.10
           else " — close."))
    return lv, cross, facts


def validate(f, cfg=CONFIG):
    from kkj.study.demand_levels import level_of
    errs = []
    universe = pd.read_parquet(OUT / "brick_months.parquet", columns=["brick_group"])["brick_group"].nunique()
    if len(f) != universe or f.index.duplicated().any():
        errs.append(f"{len(f)} rows / {f.index.nunique()} unique vs universe {universe}")
    if f["sku"].duplicated().any():
        errs.append(f"duplicate SKUs: {f.loc[f['sku'].duplicated(), 'sku'].tolist()}")
    for c in ("level_assigned", "reason"):
        if f[c].isna().any() or (f[c].astype(str).str.strip() == "").any():
            errs.append(f"nulls in {c}")
    rep = pd.read_csv(OUT / "bricks_report.csv")
    missing = set(rep["brick"]) - set(f.index)
    if missing:
        errs.append(f"{len(missing)} study bricks missing")
    s = f[f["in_study"]]
    recomputed = s["s36"].map(lambda x: level_of(x / 3)).str[:2]
    if (recomputed != s["r_level"]).any() or (s["s36"] != s["r_pcs_36m"]).any():
        bad = s[(recomputed != s["r_level"]) | (s["s36"] != s["r_pcs_36m"])].index.tolist()
        errs.append(f"report level / 36m pieces do not match the monthly data: {bad[:10]}")
    if (s["active_36"] != s["r_active"]).any() or (s["observed_36"] != s["r_observed"]).any():
        errs.append("months with a sale / observed differ from the report")
    if (f["in_study"].sum()) != len(rep):
        errs.append("study brick count mismatch")
    l1_dead = f[(f["level_assigned"] == L1) & (f["s6"] <= 0)]
    if len(l1_dead):
        errs.append(f"Level 1 bricks with no sale in 6 months: {l1_dead.index.tolist()}")
    sig_fast = f[f["is_signature"] & (f["annual"] > cfg["SIGNATURE_MAX_ANNUAL"])
                 & (f["signature_status"] != "Confirmed")]
    if len(sig_fast):
        errs.append(f"Signature bricks above {cfg['SIGNATURE_MAX_ANNUAL']}/yr: {sig_fast.index.tolist()}")
    return errs


def write(f, as_of, lv, cross, facts):
    up = upload_table(f)
    up.to_csv(OUT / "brick_mgmt_levels.csv", index=False, encoding="utf-8-sig")
    tmpl = f[f["signature_status"].isin(["Candidate – confirm", "Possible – manual check"])]
    tmpl = pd.DataFrame({"brick": tmpl.index, "Brick SKU": tmpl["sku"], "item_group": tmpl["item_group"],
                         "asp": tmpl["asp"].round(0), "pcs_per_year": tmpl["annual"].round(1),
                         "stock_pcs": tmpl["stock_pcs"].astype(int), "stock_value": tmpl["stock_value"].round(0),
                         "on_display": tmpl["display_share"].round(2), "status_now": tmpl["signature_status"],
                         "signature_confirmed": "", "forced_level": "", "note": ""}).sort_values(
        "stock_value", ascending=False)
    with pd.ExcelWriter(OUT / "brick_mgmt_levels.xlsx", engine="openpyxl") as xw:
        head = pd.DataFrame({"": [f"Sales to {CONFIG['REF_MONTH']}, stock at {as_of:%d %b %Y}"]
                             + [f"{k}: {v:.1%}" if isinstance(v, float) else f"{k}: {v}" for k, v in facts.items()]})
        head.to_excel(xw, sheet_name="Summary", index=False, header=False)
        r = len(head) + 2
        lv.to_excel(xw, sheet_name="Summary", startrow=r)
        r += len(lv) + 3
        cross.to_excel(xw, sheet_name="Summary", startrow=r)
        r += len(cross) + 3
        pd.DataFrame({"setting": list(CONFIG), "value": [str(v) for v in CONFIG.values()]}).to_excel(
            xw, sheet_name="Summary", startrow=r, index=False)
        for sheet, lvl in (("Level 1", L1), ("Level 2", L2), ("L3 Signature Pieces", L3_SIG),
                           ("L3 Range Review", L3_RANGE), ("Insufficient data", UNASSIGNED)):
            up[up["Assigned Level"] == lvl].to_excel(xw, sheet_name=sheet, index=False)
        tmpl.to_excel(xw, sheet_name="Signature to confirm", index=False)
        for ws in xw.book.worksheets:
            for col in ws.columns:
                width = max(len(str(c.value or "")) for c in col[:200])
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 70)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="write the csv and xlsx (default: preview only)")
    a = ap.parse_args()
    pd.set_option("display.width", 220)
    print("CONFIG")
    for k, v in CONFIG.items():
        print(f"  {k:30} {v}")
    f, as_of = build()
    print(f"\nsales to {CONFIG['REF_MONTH']}; stock and turns at {as_of:%Y-%m-%d}")
    errs = validate(f)
    lv, cross, facts = summary(f)
    print("\nSUMMARY")
    for k, v in facts.items():
        print(f"  {k}: {v:.1%}" if isinstance(v, float) else f"  {k}: {v}")
    print("\n", lv.assign(stock_value=(lv["stock_value"] / 1e7).round(2), pct_bricks=lv["pct_bricks"].round(3),
                          pct_stock_value=lv["pct_stock_value"].round(3)).rename(
        columns={"stock_value": "stock_value_cr"}).to_string())
    print("\nreport level x management level\n", cross.to_string())
    for lvl in (L3_SIG, L3_RANGE):
        top = f[f["level_assigned"] == lvl].nlargest(15, "stock_value")
        print(f"\nTop 15 {lvl} by stock value")
        print(top.assign(asp_l=(top["asp"] / 1e5).round(2), value_l=(top["stock_value"] / 1e5).round(1))[
            ["item_group", "r_level", "annual", "asp_l", "stock_pcs", "value_l", "display_share", "signature_status"]
        ].round(2).to_string())
    print("\nVALIDATION:", "all passed" if not errs else "FAILED")
    for e in errs:
        print("  ✗", e)
    if errs:
        raise SystemExit(1)
    if a.write:
        write(f, as_of, lv, cross, facts)
        print("\nwrote", OUT / "brick_mgmt_levels.csv", "and", OUT / "brick_mgmt_levels.xlsx")
    else:
        print("\npreview only; run with --write to write the files")
    return f


if __name__ == "__main__":
    main()
