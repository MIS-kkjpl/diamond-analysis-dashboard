"""Calculation audit (kkj.audit): independence, arithmetic, edge cases and the PASS / FAIL / REVIEW rules."""
import ast
import math
from pathlib import Path

import pandas as pd
import pytest

from kkj.audit import compare as cmp
from kkj.audit import edge
from kkj.audit import recalc as rc
from kkj.audit.extract import month_ago

AUDIT_DIR = Path(__file__).resolve().parents[1] / "src" / "kkj" / "audit"
BANNED = ("kkj.metrics", "kkj.brain", "kkj.db", "kkj.scope", "kkj.web")


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
            yield from (f"{node.module}.{a.name}" for a in node.names)


def test_audit_does_not_import_the_app_calculations():
    offenders = {}
    for f in AUDIT_DIR.glob("*.py"):
        if f.name == "dashboard_side.py":
            continue
        bad = [m for m in _imports(f) if m.startswith(BANNED) and m != "kkj.audit.dashboard_side"]
        bad += [m for m in _imports(f) if m.startswith("kkj.audit.dashboard_side")] if f.name not in ("run.py",) else []
        if bad:
            offenders[f.name] = bad
    assert not offenders, f"audit modules importing app calculation code: {offenders}"


def test_set_prefixes_agree_with_the_app():
    from kkj.metrics.sets import SET_TYPES
    assert rc.SET_PREFIXES == SET_TYPES


@pytest.mark.parametrize("mu", [0.02, 0.3, 1.0, 2.39, 7.5, 31.0])
@pytest.mark.parametrize("disp", [1.0, 1.3, 2.5])
@pytest.mark.parametrize("q", [0.8, 0.9, 0.95])
def test_count_quantile_matches_a_brute_force_sum(mu, disp, q):
    # brute force with exact binomial-coefficient terms (yet another way to write the pmf)
    if disp <= 1.0001:
        pmf = lambda n: math.exp(-mu) * mu ** n / math.factorial(n)
    else:
        r, p = mu / (disp - 1), 1 / disp
        pmf = lambda n: math.gamma(n + r) / (math.gamma(r) * math.factorial(n)) * p ** r * (1 - p) ** n
    n, cdf = 0, pmf(0)
    while cdf < q:
        n += 1
        cdf += pmf(n)
    assert rc.count_cdf_quantile(mu, disp, q) == n


def test_count_quantile_without_demand_is_zero():
    assert rc.count_cdf_quantile(0, 1.0, 0.95) == 0
    assert rc.count_cdf_quantile(float("nan"), 1.0, 0.95) == 0


@pytest.mark.parametrize("d,m,want", [("2026-05-31", 3, "2026-02-28"), ("2024-05-31", 3, "2024-02-29"),
                                      ("2026-11-23", 12, "2025-11-23"), ("2026-03-31", 1, "2026-02-28"),
                                      ("2026-01-15", 15, "2024-10-15")])
def test_month_ago_clamps_to_month_end(d, m, want):
    assert month_ago(pd.Timestamp(d), m) == pd.Timestamp(want)


def test_month_ago_agrees_with_calendar_offsets_over_two_years():
    for d in pd.date_range("2025-01-01", "2026-12-31"):
        for m in (3, 6, 12, 15):
            assert month_ago(d, m) == d - pd.DateOffset(months=m)


def test_edge_cases_audit_matches_hand_worked_answers():
    bad = [r for r in edge.run() if not r["audit_ok"]]
    assert not bad, bad


def test_edge_cases_dashboard_matches_hand_worked_answers():
    from kkj.audit.dashboard_side import edge_values
    bad = [r for r in edge.run(edge_values) if not r["dashboard_ok"]]
    assert not bad, bad


def test_judge_tolerance_and_infinity():
    assert cmp.judge("Weighted demand / month", 1.234, 1.24)[2] == "PASS"
    assert cmp.judge("Weighted demand / month", 1.2, 1.25)[2] == "FAIL"
    assert cmp.judge("Reorder point", 3, 3)[2] == "PASS"
    assert cmp.judge("Reorder point", 3, 4)[2] == "FAIL"
    assert cmp.judge("Days of stock", math.inf, math.inf)[2] == "PASS"
    assert cmp.judge("Days of stock", math.inf, 300.0)[2] == "FAIL"
    assert cmp.judge("Days of stock", 10.0, 10.4, ["new product"])[2] == "REVIEW"
    assert cmp.judge("Days of stock", 10.0, 20.0, ["new product"])[2] == "FAIL"     # a mismatch is never hidden
    assert cmp.judge("Ideal stock", None, 3.0)[2] == "REVIEW"


def test_weighted_turn_blends_three_qualifying_windows():
    as_of = pd.Timestamp("2026-11-24")
    dates = [as_of - pd.Timedelta(days=14 * k) for k in range(26)]
    g = rc.grid(as_of, dates)
    held = {d: 2.0 for d in dates}                                     # 2 held all year
    sold = pd.Series(1.0, index=pd.to_datetime([as_of - pd.Timedelta(days=30 * k) for k in range(12)]))
    rules = {"turn_history_pct": 60, "turn_availability_pct": 60, "turn_w3_all": 60, "turn_w6_all": 30, "turn_w12_all": 10,
             "turn_w6_of_6_12": 75, "turn_w3_of_3_6": 75}
    steps = []
    t, pattern, res = rc.weighted_turn(held, sold, as_of, g, {}, rules, steps)
    assert pattern == "3m+6m+12m"
    # by hand: 3m window 84 days holds 3 sales -> 3 / (84/365) / 2; 6m 182 days: 7 sales; 12m 364 days: 12 sales
    want = 0.6 * (3 / (84 / 365) / 2) + 0.3 * (7 / (182 / 365) / 2) + 0.1 * (12 / (364 / 365) / 2)
    assert t == pytest.approx(want)


def test_band_label_matches_the_settings_wording():
    edges = [0.1, 0.25, 0.5, 1.0, 2.0, 5.0]
    assert rc.band_label(0.3, edges) == ("0.25–0.5ct", 2)
    assert rc.band_label(0.05, edges) == ("< 0.1ct", 0)
    assert rc.band_label(0.1, edges) == ("0.1–0.25ct", 1)
    assert rc.band_label(7, edges) == ("5ct +", 6)
    assert rc.band_label(0, edges) == ("weight not recorded", -1)


def test_set_labels_become_one_unit_at_the_main_piece():
    stock = pd.DataFrame({
        "snapshot_date": pd.Timestamp("2026-11-24"), "branch": ["KJ2", "KJ3", "KJ3"],
        "barcode": ["A", "B", "C"], "set_item_barcode": ["DPS12", "DPS12", "DTP5"],
        "item_name": ["D PENDANT", "LOOSE DIAMOND", "D TOPS"], "value": [50000, 90000, 20000],
        "dia_wt": [0.2, 0, 0.1], "gross_wt": [3, 0.5, 2], "purity": [75, 0, 75], "pcs": [1, 1, 1]})
    u = rc.stock_units(stock)
    assert u["units"].sum() == 2
    s = u[u["set_id"] == "DPS12"].iloc[0]
    assert s["unit_name"] == "Diamond Pendant Set" and s["branch"] == "KJ2"        # the stone is never the main piece
    assert s["unit_ct"] == pytest.approx(0.7)                                       # stone carats from gross weight
