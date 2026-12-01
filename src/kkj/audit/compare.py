"""
PASS / FAIL / REVIEW (tolerances approved 2026-11-26).

  PASS    the two values agree within the metric's tolerance and nothing about the row needs a person
  FAIL    they differ by more than the tolerance (a mismatch is reported as FAIL even if the row also has a review note)
  REVIEW  they agree, but an input is missing, a formula is ambiguous or an assumption is unverified (the reason says
          which); or the dashboard has no value to compare

Infinite values ("no sale": stock but no demand) match only each other; "nothing" (no stock and no demand) likewise.
"""
import math

import pandas as pd

# metric -> (absolute tolerance, unit shown)
TOLERANCE = {
    "Current stock (pcs)": (0, "pcs"),
    "Sold 3 months": (0, "pcs"),
    "Sold 6 months": (0, "pcs"),
    "Sold 12 months": (0, "pcs"),
    "Average held (12 months)": (0.001, "pcs"),
    "Weighted demand / month": (0.01, "pcs/month"),
    "Days of stock": (1.0, "days"),
    "Holding days": (1.0, "days"),
    "Reorder point": (0, "pcs"),
    "Safety stock": (0.01, "pcs"),
    "Ideal stock": (0, "pcs"),
    "Excess stock": (0, "pcs"),
    "Stock turn (movement)": (0.005, "×/year"),
    "Stock turn (weighted, brick group)": (0.005, "×/year"),
}
METRICS = list(TOLERANCE)


def _kind(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "none"
    if isinstance(x, float) and math.isinf(x):
        return "inf"
    return "num"


def judge(metric, dash, ind, reasons=()):
    """(abs diff, % diff, status, reason) for one pair of values."""
    tol = TOLERANCE[metric][0]
    reasons = [r for r in reasons if r]
    dash = None if dash is None else float(dash)
    ind = None if ind is None else float(ind)
    kd, ki = _kind(dash), _kind(ind)
    if dash is None:
        return math.nan, math.nan, "REVIEW", "; ".join(["no dashboard value"] + reasons)
    if kd != "num" or ki != "num":
        if kd == ki:
            return 0.0, 0.0, ("REVIEW" if reasons else "PASS"), "; ".join(reasons)
        return math.nan, math.nan, "FAIL", "; ".join([f"dashboard {_word(dash)}, audit {_word(ind)}"] + reasons)
    diff = abs(dash - ind)
    pct = diff / abs(dash) if dash else (0.0 if diff == 0 else math.inf)
    if diff > tol + 1e-9:
        return diff, pct, "FAIL", "; ".join([f"differs by {diff:.4g} (tolerance {tol:g})"] + reasons)
    return diff, pct, ("REVIEW" if reasons else "PASS"), "; ".join(reasons)


def _word(x):
    k = _kind(x)
    return "no sale (∞)" if k == "inf" else "blank" if k == "none" else f"{x:.4g}"


def row(metric, product, branch, dash, ind, reasons=()):
    diff, pct, st, why = judge(metric, dash, ind, reasons)
    return {"metric": metric, "product": product, "branch": branch, "dashboard": dash, "audit": ind,
            "abs_diff": diff, "pct_diff": pct, "tolerance": TOLERANCE[metric][0], "unit": TOLERANCE[metric][1],
            "status": st, "reason": why}


def summary(comp):
    """Counts per metric and status, plus a total row."""
    if comp.empty:
        return pd.DataFrame(columns=["metric", "PASS", "FAIL", "REVIEW", "rows"])
    t = comp.pivot_table(index="metric", columns="status", values="product", aggfunc="size", fill_value=0)
    for s in ("PASS", "FAIL", "REVIEW"):
        if s not in t:
            t[s] = 0
    t = t[["PASS", "FAIL", "REVIEW"]].reindex([m for m in METRICS if m in t.index])
    t["rows"] = t.sum(axis=1)
    t.loc["All metrics"] = t.sum()
    return t.reset_index()
