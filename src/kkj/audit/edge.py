"""
Edge cases: small made-up products with answers worked out by hand, run through the audit's arithmetic AND the app's
(via dashboard_side.edge_values). Weights 50/30/20, a month = 30.4375 days, cover 52 days, Poisson spread, 80% service.

Hand-worked expectations (pieces a month for WD):
  zero sales        5 held, nothing sold: WD 0, days of stock ∞, holding ∞, reorder point 0
  zero stock        0 held, 6 sold in 3m (also in 6m and 12m): WD = .5×2 + .3×1 + .2×.5 = 1.4; days 0; ROP:
                    mean 1.4/30.4375×52 = 2.3918, Poisson 80% -> 4 (P(<=3) = 0.781)
  negative stock    a label with -1 piece: REVIEW (the dashboard counts every label row as one unit)
  missing months    sold 3 in months 7-12 only: WD = .2×3/12 = 0.05; 2 held -> 1,217.5 days
  new product       first sold 2 months ago, 4 sold: WD = .5×4/3 + .3×4/6 + .2×4/12 = 0.9333, ROP 3 (mean 1.5945) (REVIEW: <12 months)
  very low sales    1 sold in 12 months, 2 held, held 2 on average: WD 0.01667, days 3,652.5, holding 730, ROP 0
                    (P(0) = e^-0.02848 = 0.972 >= 0.8)
  festival spike    30 sold in 3m, 32 in 6m, 36 in 12m, 10 held: WD = 5 + 1.6 + 0.6 = 7.2, ROP 15 (mean 12.30); info flag (3m = 83% of 12m)
  no snapshots      sold 4 in 12m, nothing in the grid: average held 0 -> holding days 0 (REVIEW: no stock history)
  returns > sales   net -2 in 3m, 0 in 6m and 12m: WD clipped to 0
"""
import math

from kkj.audit import recalc as rc

BASE = {"rules": {"wd_w3": 50.0, "wd_w6": 30.0, "wd_w12": 20.0}, "cover_days": 52.0, "dispersion": 1.0,
        "service_pct": 80.0}

CASES = [
    # name, inputs, expected {wd, days_of_stock, holding_days, reorder_point}, expected audit status, note
    ("Zero sales", dict(pcs=5, s3=0, s6=0, s12=0, avg_held=5),
     dict(wd=0.0, days_of_stock=math.inf, holding_days=math.inf, reorder_point=0), "PASS", ""),
    ("Zero stock", dict(pcs=0, s3=6, s6=6, s12=6, avg_held=1),
     dict(wd=1.4, days_of_stock=0.0, holding_days=365 / 6, reorder_point=4), "PASS", ""),
    ("Negative stock", dict(pcs=-1, s3=0, s6=1, s12=2, avg_held=1),
     dict(wd=0.5 * 0 + 0.3 * 1 / 6 + 0.2 * 2 / 12, days_of_stock=-1 / ((0.05 + 2 / 60) / rc.DAYS_PER_MONTH),
          holding_days=182.5, reorder_point=0), "REVIEW",
     "the dashboard counts a label row as one unit whatever its pieces, so a -1 label adds +1; flagged for a person"),
    ("Missing months", dict(pcs=2, s3=0, s6=0, s12=3, avg_held=2),
     dict(wd=0.05, days_of_stock=2 / (0.05 / rc.DAYS_PER_MONTH), holding_days=365 * 2 / 3, reorder_point=0), "PASS", ""),
    ("New product", dict(pcs=3, s3=4, s6=4, s12=4, avg_held=1.5),
     dict(wd=0.5 * 4 / 3 + 0.3 * 4 / 6 + 0.2 * 4 / 12, days_of_stock=3 / ((2 / 3 + 0.2 + 1 / 15) / rc.DAYS_PER_MONTH),
          holding_days=365 * 1.5 / 4, reorder_point=3), "REVIEW", "first sold under 12 months ago"),
    ("Very low sales", dict(pcs=2, s3=0, s6=0, s12=1, avg_held=2),
     dict(wd=1 / 60, days_of_stock=2 / ((1 / 60) / rc.DAYS_PER_MONTH), holding_days=730.0, reorder_point=0), "PASS", ""),
    ("Festival spike", dict(pcs=10, s3=30, s6=32, s12=36, avg_held=12),
     dict(wd=7.2, days_of_stock=10 / (7.2 / rc.DAYS_PER_MONTH), holding_days=365 * 12 / 36, reorder_point=15), "PASS",
     "info: last 3 months = 83% of the 12 months' sales"),
    ("No snapshots", dict(pcs=0, s3=1, s6=2, s12=4, avg_held=0),
     dict(wd=0.5 / 3 + 0.1 + 0.2 / 3, days_of_stock=0.0, holding_days=0.0, reorder_point=1), "REVIEW",
     "no stock history in the 26 fortnights"),
    ("Returns exceed sales", dict(pcs=3, s3=-2, s6=0, s12=0, avg_held=3),
     dict(wd=0.0, days_of_stock=math.inf, holding_days=math.inf, reorder_point=0), "PASS", ""),
]


def audit_values(c):
    wd = rc.wd(c["s3"], c["s6"], c["s12"], (c["rules"]["wd_w3"], c["rules"]["wd_w6"], c["rules"]["wd_w12"]))
    return {"wd": wd, "days_of_stock": rc.days_cover(c["pcs"], wd), "holding_days": rc.holding(c["avg_held"], c["s12"]),
            "reorder_point": float(rc.count_cdf_quantile(wd / rc.DAYS_PER_MONTH * c["cover_days"], c["dispersion"],
                                                         c["service_pct"] / 100))}


def _same(a, b, tol=1e-6):
    if isinstance(a, float) and isinstance(b, float) and (math.isinf(a) or math.isinf(b)):
        return a == b
    if a is None or b is None or (isinstance(a, float) and math.isnan(a)) or (isinstance(b, float) and math.isnan(b)):
        return (a is None or math.isnan(a)) and (b is None or math.isnan(b))
    return abs(a - b) <= tol


def run(dashboard_fn=None):
    """One row per case × measure: expected (by hand), audit, dashboard (if dashboard_fn is given), and whether each
    matches the hand-worked answer."""
    out = []
    for name, inputs, expected, st, note in CASES:
        c = {**BASE, **inputs}
        a = audit_values(c)
        d = dashboard_fn(c) if dashboard_fn else {}
        for k, exp in expected.items():
            out.append({"case": name, "measure": k, "inputs": ", ".join(f"{x}={v}" for x, v in inputs.items()),
                        "expected": exp, "audit": a[k], "dashboard": d.get(k),
                        "audit_ok": _same(float(a[k]), float(exp)),
                        "dashboard_ok": None if k not in d else _same(float(d[k]), float(exp)),
                        "case_status": st, "note": note})
    return out
