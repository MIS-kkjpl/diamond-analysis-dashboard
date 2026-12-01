"""
Independent recalculation. Written from the documented rules (Settings, page notes, the agreed specs), not from the
app's functions; where the app's documentation leaves a choice open the choice made here is listed in ASSUMPTIONS and
shows on the workbook's Review sheet.

Units: a selling unit is a single label, or all labels of one multi-label set (set id = letters + number, letters in
SET_PREFIXES) on one stock date (stock) or one sale day with the same sign (sales). The set is named after its set
type and sits at the branch of its main piece (not a loose stone; the most valuable). A sale line counts +1 or -1 by
the sign of its pieces.
"""
import math
import re

import numpy as np
import pandas as pd

from kkj.audit.extract import month_ago

DAYS_PER_MONTH = 365.25 / 12          # 30.4375
FORTNIGHT_DAYS = 14
GRID_FORTNIGHTS = 26
MIN_FORTNIGHTS = 20                   # approved 2026-11-26: fewer -> REVIEW
HELD_C, HELD_RANGE = 0.25, 2.0        # documented constants of the sales response to pieces held (forecast notes)

# set prefixes named by the business (kkj.metrics.sets documents the same list; a test checks they agree)
SET_PREFIXES = {
    "DPS": "Diamond Pendant Set", "DHS": "Diamond Half Set", "SDRN": "Solitaire Diamond Ring",
    "DPK": "Diamond Polki/Kundan Set", "SDTP": "Solitaire Diamond Tops", "SDPD": "Solitaire Diamond Pendant",
    "SDPT": "Solitaire Diamond Pendant Set", "SDNK": "Solitaire Diamond Necklace",
    "SDBC": "Solitaire Diamond Bracelet", "SDMS": "Solitaire Diamond Mangalsutra",
    "SOJ": "Solitaire Jewellery Set",
}
LOOSE_NAMES = {"LOOSE DIAMOND", "LOOSE DIAMOND (C)"}
_SET_RE = re.compile(r"([A-Z]+)([1-9][0-9]*)")

ASSUMPTIONS = [
    ("Safety stock", "reorder point − average demand over the cover days (approved 2026-11-26); not shown on the "
                     "dashboard, so the dashboard side is derived from its reorder point and weighted demand"),
    ("Excess stock", "pieces held − ideal, only where the product's status is 'reduce' (outside ±ideal_band_pct and "
                     "at least ideal_min_change_pcs); else 0 (approved 2026-11-26)"),
    ("Stock turn", "two turns audited: the Stock movement page's (sold 12 months ÷ average held) and the Stock turn "
                   "page's weighted turn per brick group (approved 2026-11-26)"),
    ("Forecast", "ideal stock is checked from the saved forecast (annual, cover demand) onwards; the forecast itself "
                 "is an input, not independently verified"),
    ("Season shares", "the weighted turn annualises each window by its saved season share; the shares are inputs, "
                      "not independently verified"),
    ("Missing fortnights", f"average held uses the fortnights that have a snapshot; fewer than {MIN_FORTNIGHTS} of "
                           f"{GRID_FORTNIGHTS} -> REVIEW"),
    ("No ideal-stock row", "the dashboard uses replacement + review days, a Poisson spread and grade C's service level "
                           "-> REVIEW"),
    ("New products", "first stocked or first sold under 12 months ago (within what the audit reads) -> REVIEW: 12-month "
                     "demand is divided by 12 though it covers less time"),
    ("Festival spikes", "flagged for information when the last 3 months hold over 60% of 12 months' sales; never FAIL"),
    ("Negative stock", "a label row with negative pieces still counts as one unit on the dashboard -> REVIEW"),
    ("Rounding", "whole-piece results (choice cover, held choice) rounded half up here; a difference of exactly one "
                 "piece at a .5 can be the app's round-half-to-even"),
]


# ── units ─────────────────────────────────────────────────────────────────────
def set_of(v):
    s = str(v or "").strip().upper()
    m = _SET_RE.fullmatch(s)
    return s if m and m.group(1) in SET_PREFIXES else None


def carats(df):
    dia = pd.to_numeric(df["dia_wt"], errors="coerce").fillna(0.0)
    gross = pd.to_numeric(df["gross_wt"], errors="coerce").fillna(0.0)
    return np.where((dia == 0) & df["item_name"].isin(LOOSE_NAMES), gross, dia)


def to_units(rows, group_cols, sign=None):
    """Rows -> units. group_cols: what ties a set's labels into one unit (besides the set id). sign: a column holding
    +1/-1 per row (sales) or None (stock: +1)."""
    r = rows.copy()
    r["set_id"] = r["set_item_barcode"].map(set_of)
    r["_ct"] = carats(r)
    r["_v"] = pd.to_numeric(r["value"], errors="coerce").fillna(0.0)
    r["_loose"] = r["item_name"].isin(LOOSE_NAMES)
    r["unit_sign"] = r[sign] if sign else 1.0
    single = r[r["set_id"].isna()].copy()
    single["unit_name"], single["unit_ct"], single["labels"] = single["item_name"], single["_ct"], 1
    sets = r[r["set_id"].notna()]
    if len(sets):
        keys = list(group_cols) + ["set_id"] + (["unit_sign"] if sign else [])
        ordered = sets.sort_values(keys + ["_loose", "_v", "barcode"], ascending=[True] * len(keys) + [True, False, True])
        lead = ordered.groupby(keys, sort=False).head(1).set_index(keys)
        sets = sets.assign(_g=pd.to_numeric(sets["gross_wt"], errors="coerce").fillna(0.0))
        agg = sets.groupby(keys).agg(unit_ct=("_ct", "sum"), labels=("barcode", "size"), _vsum=("_v", "sum"),
                                     _gsum=("_g", "sum"))
        u = lead.drop(columns=["gross_wt"]).join(agg).reset_index().rename(columns={"_gsum": "gross_wt"})
        u["unit_name"] = u["set_id"].str.extract(r"^([A-Z]+)")[0].map(SET_PREFIXES)
        u["_v"] = u["_vsum"]
        single = pd.concat([single, u.drop(columns="_vsum")], ignore_index=True)
    single["units"] = single["unit_sign"].astype(float)
    return single


def stock_units(stock):
    return to_units(stock, ["snapshot_date"])


def sales_units(lines, labels, label_sets, exclude_orders):
    """Sale lines -> units. Each line takes its piece's stock label (item group, purity, product, weights) where the
    barcode was ever stocked, else its own; the set id from the label's latest set id, else the line's."""
    s = lines.copy()
    if exclude_orders:
        s = s[~s["order_booked"].astype(bool)]
    s = s[pd.to_numeric(s["pcs"], errors="coerce").fillna(0) != 0].copy()
    s["sign"] = np.sign(pd.to_numeric(s["pcs"], errors="coerce"))
    lab = labels.set_index("barcode") if len(labels) else pd.DataFrame()
    for c in ("item_class_group", "purity", "item_name", "dia_wt", "gross_wt"):
        if len(lab):
            hit = s["barcode"].map(lab[c])
            found = s["barcode"].isin(lab.index)
            s[c] = np.where(found, hit, s[c])
    s["from_label"] = s["barcode"].isin(lab.index) if len(lab) else False
    if len(label_sets):
        ls = label_sets.set_index("barcode")["label_set"]
        s["set_item_barcode"] = s["barcode"].map(ls).fillna(s["set_item_barcode"])
    return to_units(s, ["sale_date"], sign="sign")


# ── windows and averages ──────────────────────────────────────────────────────
def window(as_of, months):
    """(start exclusive, end inclusive) for 'the last N months' ending on as_of."""
    return month_ago(as_of, months), pd.Timestamp(as_of)


def grid(as_of, dates, n=GRID_FORTNIGHTS):
    """[(fortnight start, end, snapshot or None)]: fortnight k covers as_of-14k-13 .. as_of-14k; its snapshot is the
    latest date inside."""
    ds = sorted(pd.to_datetime(pd.Series(list(dates))).unique())
    out = []
    for k in range(n):
        end = pd.Timestamp(as_of) - pd.Timedelta(days=FORTNIGHT_DAYS * k)
        start = end - pd.Timedelta(days=FORTNIGHT_DAYS - 1)
        inside = [d for d in ds if start <= d <= end]
        out.append((start, end, pd.Timestamp(inside[-1]) if inside else None))
    return out


# ── the movement metrics ──────────────────────────────────────────────────────
def wd(s3, s6, s12, w):
    w3, w6, w12 = (x / sum(w) for x in w)
    return max(0.0, w3 * s3 / 3 + w6 * s6 / 6 + w12 * s12 / 12)


def days_cover(pcs, wd_month):
    if wd_month > 0:
        return pcs / (wd_month / DAYS_PER_MONTH)
    return math.inf if pcs > 0 else math.nan


def holding(avg, sold12):
    if sold12 > 0:
        return 365.0 * avg / sold12
    return math.inf if avg > 0 else math.nan


def turn(sold12, avg):
    if avg > 0:
        return sold12 / avg
    return math.inf if sold12 > 0 else math.nan


def count_cdf_quantile(mu, disp, q):
    """Smallest n with P(X <= n) >= q, X a count with mean mu and variance disp × mu: Poisson for disp <= 1, else
    negative binomial (r = mu / (disp - 1), p = 1 / disp). Each probability is computed in closed form from log-gamma
    (no recursion), so it is a separate implementation from the app's."""
    if not (mu > 0):
        return 0
    if disp <= 1.0001:
        logpmf = lambda n: -mu + n * math.log(mu) - math.lgamma(n + 1)
    else:
        r, p = mu / (disp - 1.0), 1.0 / disp
        logpmf = lambda n: (math.lgamma(n + r) - math.lgamma(r) - math.lgamma(n + 1) + r * math.log(p)
                            + n * math.log1p(-p))
    cdf, n = 0.0, 0
    while n <= 10_000:
        cdf += math.exp(logpmf(n))
        if cdf >= q - 1e-12:
            return n
        n += 1
    return n


def round_half_up(x):
    return float(math.floor(x + 0.5))


# ── reorder-point inputs from the saved ideal stock ───────────────────────────
def product_reorder_inputs(ideal_rows):
    """Per (branch, item_name): cover days and service level averaged over the product's brick groups weighted by their
    forecast (a group with none weighs ~0), spread averaged weighted by cover demand (plain mean without any)."""
    out = {}
    if ideal_rows is None or ideal_rows.empty:
        return out
    r = ideal_rows.copy()
    for c in ("annual", "cover_days", "cover_demand", "dispersion", "service_pct", "ideal_pcs"):
        r[c] = pd.to_numeric(r[c], errors="coerce").fillna(0.0)
    r["item_name"] = r["item_name"].fillna("")
    for (b, p), g in r.groupby(["scope", "item_name"]):
        w = np.where(g["annual"] > 0, g["annual"], 1e-9)
        cd = g["cover_demand"].to_numpy()
        out[(b, p)] = {
            "cover_days": float(np.sum(w * g["cover_days"]) / np.sum(w)),
            "service_pct": float(np.sum(w * g["service_pct"]) / np.sum(w)),
            "dispersion": float(np.sum(g["dispersion"] * cd) / cd.sum()) if cd.sum() > 0 else float(g["dispersion"].mean()),
            "ideal": float(g["ideal_pcs"].sum()), "groups": len(g)}
    return out


# ── ideal stock: the decision step ────────────────────────────────────────────
def held_choice_pcs(F, x0, beta, pcs_per_sale, cap):
    """Pieces to hold for choice: hold one more while it adds at least 1/pcs_per_sale sales a year, sales responding as
    F × ((x + c) / (x0 + c))^beta. Setting the marginal gain dS/dx = 1/pcs_per_sale and solving for x."""
    if x0 <= 0:
        return round_half_up(cap)
    m = 1.0 / pcs_per_sale
    x = (beta * F / (m * (x0 + HELD_C) ** beta)) ** (1.0 / (1.0 - beta)) - HELD_C
    x = min(max(x, 0.0), max(HELD_RANGE * x0, cap))
    return round_half_up(x)


def response(x, x0, beta):
    if x0 <= 0 or beta == 0:
        return 1.0
    x = min(max(x, x0 / HELD_RANGE), x0 * HELD_RANGE)
    return ((x + HELD_C) / (x0 + HELD_C)) ** beta


def ideal_decision(g, rule_values, showroom, steps):
    """The product's ideal at a branch from its brick-group rows g (saved inputs), appending the working to steps.
    Returns (ideal, from)."""
    num = lambda c: pd.to_numeric(g[c], errors="coerce").fillna(0.0)
    annual, cover, disp = num("annual"), num("cover_demand"), num("dispersion")
    svc, choice_m, dmin = num("service_pct"), num("choice_months"), num("display_min")
    A, C = annual.sum(), cover.sum()
    service = float((svc * annual).sum() / A) if A > 0 else float(svc.max())
    dispersion = float((disp * cover).sum() / C) if C > 0 else float(disp.mean())
    for_demand = count_cdf_quantile(C, dispersion, service / 100)
    choice_raw = float((annual * choice_m / 12).sum())
    for_choice = round_half_up(choice_raw)
    display = float(dmin.sum())
    steps += [("cover demand", "Σ forecast over cover days (saved)", C),
              ("service level", "Σ(service × annual) ÷ Σ annual", service),
              ("spread", "Σ(dispersion × cover demand) ÷ Σ cover demand", dispersion),
              ("for demand", f"count quantile(mean {C:.3f}, spread {dispersion:.3f}, {service:.1f}%)", for_demand),
              ("for choice", f"round(Σ annual × choice months ÷ 12 = {choice_raw:.3f})", for_choice),
              ("display minimum", "Σ display minimum", display)]
    parts = {"demand": for_demand, "display minimum": display, "choice": for_choice}
    ideal = max(parts.values())
    beta = float(rule_values.get("fc_held_effect") or 0)
    held = float(pd.to_numeric(g["held_12m"], errors="coerce").fillna(0).iloc[0]) if "held_12m" in g else 0.0
    if beta > 0 and showroom and held > 0:
        months_ideal = ideal
        ch = held_choice_pcs(A, held, beta, float(rule_values["choice_pcs_per_sale"]), for_choice)
        resp = response(max(ch, for_demand), held, beta)
        dem = count_cdf_quantile(C * resp, dispersion, service / 100)
        parts = {"demand": dem, "display minimum": display, "choice": ch}
        ideal = max(parts.values())
        floor = g["scope"].iloc[0] in list(rule_values.get("choice_floor_branches") or [])
        steps += [("held 12 months", "average pieces held (saved)", held),
                  ("choice at showroom", f"held choice(F {A:.3f}, held {held:.3f}, β {beta}, "
                                         f"{rule_values['choice_pcs_per_sale']} pcs a sale, cap {for_choice:.0f})", ch),
                  ("demand at that holding", f"count quantile(mean {C:.3f} × response {resp:.4f})", dem)]
        if floor and months_ideal > ideal:
            steps.append(("floor branch", "never below the months-of-choice ideal", months_ideal))
            ideal = months_ideal
    src = max(parts, key=parts.get) if ideal > 0 else "no demand"
    steps.append(("ideal", "largest of demand, display minimum, choice", ideal))
    return ideal, src


def status(current, ideal, rule_values, proven=True):
    band = float(rule_values["ideal_band_pct"]) / 100
    need = max(float(rule_values["ideal_min_change_pcs"]), band * ideal)
    if ideal == 0 and current > 0:
        return "phase_out" if proven else "unproven"
    if ideal - current >= need:
        return "increase"
    if current - ideal >= need:
        return "reduce"
    return "keep"


# ── bricks and the weighted turn ──────────────────────────────────────────────
def band_label(w, edges, unit="ct"):
    """(label, order): weight w against ascending edges; 0 or missing -> 'weight not recorded' (order -1)."""
    w = abs(float(w)) if w is not None and not (isinstance(w, float) and math.isnan(w)) else 0.0
    if w <= 0:
        return "weight not recorded", -1
    e = [float(x) for x in edges]
    i = sum(1 for x in e if w >= x)
    if i == 0:
        return f"< {e[0]:g}{unit}", 0
    if i == len(e):
        return f"{e[-1]:g}{unit} +", i
    return f"{e[i - 1]:g}–{e[i]:g}{unit}", i


def karat_text(purity):
    p = pd.to_numeric(pd.Series([purity]), errors="coerce").fillna(0).iloc[0]
    return f"{int(round(p * 24 / 100))}KT" if p > 0 else ""


def brick_group_key(units, rule_values):
    """The brick-group key per unit: the turn_group_levels joined with ' · ', empty parts left out."""
    levels = list(rule_values["turn_group_levels"])
    edges, basis = rule_values["turn_weight_edges"], rule_values["turn_weight_basis"]
    pur = pd.to_numeric(units["purity"], errors="coerce").fillna(0)
    if basis == "diamond_ct":
        ct = pd.to_numeric(units["unit_ct"], errors="coerce").fillna(0)
        gross = pd.to_numeric(units["gross_wt"], errors="coerce").fillna(0)
        weight, unit = np.where((ct == 0) & (pur <= 0), gross, ct), "ct"
    else:
        weight, unit = pd.to_numeric(units["gross_wt"], errors="coerce").fillna(0), "g"
    kt = (pur * 24 / 100).round().astype(int).astype(str) + "KT"
    bands = {w: band_label(w, edges, unit)[0] for w in pd.unique(np.asarray(weight, dtype=float))}
    parts = {"purity": np.where(pur > 0, kt, "").tolist(),
             "item_name": units["unit_name"].fillna("").astype(str).str.strip().tolist(),
             "category": units.get("category", pd.Series("", index=units.index)).fillna("").astype(str).str.strip().tolist(),
             "sub_category": units.get("sub_category", pd.Series("", index=units.index)).fillna("").astype(str).str.strip().tolist(),
             "weight_band": [bands[w] for w in np.asarray(weight, dtype=float)]}
    order = ["purity", "item_name", "category", "sub_category", "weight_band"]
    use = [lv for lv in order if lv in levels]
    return [" · ".join(v for v in vals if v) for vals in zip(*[parts[lv] for lv in use])]


TURN_WINDOWS = {"3m": 6, "6m": 13, "12m": 26}


def weighted_turn(held_by_date, sold_by_day, as_of, grid_dates, season, rule_values, steps):
    """One brick group: windows of 6 / 13 / 26 fortnights ending on as_of. held_by_date: {snapshot: units};
    sold_by_day: Series of net units by sale date; season: {window: saved share of a year or None}."""
    hist_need, avail_need = float(rule_values["turn_history_pct"]) / 100, float(rule_values["turn_availability_pct"]) / 100
    res = {}
    for name, n in TURN_WINDOWS.items():
        cols = [d for _, _, d in grid_dates[:n] if d is not None]
        held = [held_by_date.get(d, 0.0) for d in cols]
        days = FORTNIGHT_DAYS * n
        start = pd.Timestamp(as_of) - pd.Timedelta(days=days)
        if len(sold_by_day):
            idx = pd.DatetimeIndex(sold_by_day.index)
            sold = float(sold_by_day[(idx > start) & (idx <= pd.Timestamp(as_of))].sum())
        else:
            sold = 0.0
        avg = float(np.mean(held)) if held else math.nan
        share = season.get(name)
        share = share if share is not None and not (isinstance(share, float) and math.isnan(share)) and share > 0 else days / 365
        annual = sold / share
        t = annual / avg if avg > 0 else (math.inf if annual > 0 else math.nan)
        q = len(cols) >= hist_need * n and sum(1 for h in held if h > 0) >= avail_need * max(len(cols), 1)
        res[name] = {"data": len(cols), "avg": avg, "sold": sold, "share": share, "annual": annual, "turn": t, "q": q}
        steps.append((f"turn {name}", f"({sold:g} sold ÷ season share {share:.4f}) ÷ average held {avg:.4f}"
                                      f" over {len(cols)} fortnights; qualifies: {q}", t))
    pattern = {k for k, v in res.items() if v["q"]}
    w = None
    if pattern == {"3m", "6m", "12m"}:
        w = {"3m": float(rule_values["turn_w3_all"]), "6m": float(rule_values["turn_w6_all"]), "12m": float(rule_values["turn_w12_all"])}
    elif pattern == {"6m", "12m"}:
        w = {"6m": float(rule_values["turn_w6_of_6_12"]), "12m": 100 - float(rule_values["turn_w6_of_6_12"])}
    elif pattern == {"3m", "6m"}:
        w = {"3m": float(rule_values["turn_w3_of_3_6"]), "6m": 100 - float(rule_values["turn_w3_of_3_6"])}
    if w:
        tot = sum(w.values())
        blended = sum(v / tot * res[k]["turn"] for k, v in w.items() if v > 0)
        steps.append(("blended turn", " + ".join(f"{v / tot:.2f} × {res[k]['turn']:.4f}" for k, v in w.items() if v > 0), blended))
        return blended, "+".join(k for k in TURN_WINDOWS if k in pattern), res
    if pattern == {"3m"}:
        return math.nan, "new", res
    longest = next((k for k in ("12m", "6m", "3m") if res[k]["data"] >= hist_need * TURN_WINDOWS[k]), None)
    if longest is None:
        return math.nan, "no history", res
    steps.append(("fallback", f"no qualifying blend: the {longest} turn", res[longest]["turn"]))
    return res[longest]["turn"], f"fallback {longest}", res
