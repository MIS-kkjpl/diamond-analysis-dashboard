"""Stock movement formulas (kkj.metrics.movement) on small hand-worked cases."""
import numpy as np
import pandas as pd
import pytest

from kkj.metrics import movement as mv

RULES = {"wd_w3": 50.0, "wd_w6": 30.0, "wd_w12": 20.0, "replacement_days": 45, "review_days": 7,
         "service_c_pct": 80.0, "trend_pct": 25.0, "trend_min_pcs": 8}


def test_weighted_demand_is_the_agreed_formula():
    # 0.5 × 30/3 + 0.3 × 48/6 + 0.2 × 96/12 = 5 + 2.4 + 1.6
    assert mv.weighted_demand([30], [48], [96], mv.wd_weights(RULES))[0] == pytest.approx(9.0)
    # weights are scaled to add up to 1, and returns never make demand negative
    assert mv.wd_weights({"wd_w3": 5, "wd_w6": 3, "wd_w12": 2}) == pytest.approx((0.5, 0.3, 0.2))
    assert mv.weighted_demand([-3], [0], [0], (1, 0, 0))[0] == 0


def test_days_of_stock_and_holding_days():
    d = mv.days_of_stock([10, 5, 0], [2, 0, 0])
    assert d[0] == pytest.approx(10 / (2 / mv.DAYS_PER_MONTH)) and np.isinf(d[1]) and np.isnan(d[2])
    h = mv.holding_days([20, 4, 0], [40, 0, 0])            # turn 2 -> 182.5 days
    assert h[0] == pytest.approx(182.5) and np.isinf(h[1]) and np.isnan(h[2])


def test_window_sold_counts_each_window_back_from_as_of():
    sales = pd.DataFrame({"sale_date": pd.to_datetime(["2026-11-10", "2026-09-01", "2026-06-01", "2026-01-01",
                                                       "2025-10-01", "2026-11-20"]),
                          "k": "a", "pcs": [1, 1, 1, 1, 1, 1]})
    w = mv.window_sold(sales, "2026-11-15", ["k"]).loc["a"]
    assert (w["sold_3m"], w["sold_6m"], w["sold_12m"]) == (2, 3, 4)   # after as_of and > 12 months left out


def test_held_average_counts_dates_without_stock_as_zero():
    stock = pd.DataFrame({"snapshot_date": pd.to_datetime(["2026-01-01", "2026-01-01", "2026-01-15"]),
                          "k": ["a", "b", "a"], "pcs": [4, 2, 2]})
    held = mv.held_average(stock, pd.to_datetime(["2026-01-01", "2026-01-15", "2026-01-29"]), ["k"])
    assert held["a"] == pytest.approx(2.0) and held["b"] == pytest.approx(2 / 3)


def test_reorder_point_and_flag_only_at_showrooms():
    # 30.4375 pieces a month over 52 days of cover -> mean 52; Poisson at 50% is about the mean
    assert mv.reorder_point([mv.DAYS_PER_MONTH], [52], [1.0], [50.0])[0] == pytest.approx(52, abs=1)
    assert mv.reorder_point([0], [52], [1.0], [95.0])[0] == 0
    now = pd.DataFrame({"branch": ["KJ2", "EXB"], "item_name": ["RING", "RING"], "pcs": [1, 0], "value": [1.0, 0.0]})
    sales = pd.DataFrame({"sale_date": pd.to_datetime(["2026-11-01"] * 2), "branch": ["KJ2", "EXB"],
                          "item_name": ["RING", "RING"], "pcs": [20, 20]})
    held = pd.Series(dtype=float, name="avg_held")
    t = mv.movement_table(now, sales, held, pd.DataFrame(columns=["cover_days", "dispersion", "service_pct", "ideal"]),
                          RULES, "2026-11-15", ["branch", "item_name"], showrooms={"KJ2"})
    assert t.loc[("KJ2", "RING"), "at_reorder"] and not t.loc[("EXB", "RING"), "at_reorder"]


def test_final_sales_day_needs_a_load_after_the_day_ended():
    loads = pd.DataFrame({"date_from": pd.to_datetime(["2026-11-14", "2026-11-15"]),
                          "date_to": pd.to_datetime(["2026-11-14", "2026-11-16"]),
                          "finished_at": pd.to_datetime(["2026-11-16 12:15", "2026-11-16 12:16"])})
    # the 16th was loaded at midday on the 16th: not final; the 15th is
    assert mv.final_sales_day(loads, "2026-11-24") == pd.Timestamp("2026-11-15")
    assert mv.final_sales_day(loads.iloc[:0], "2026-11-24") is None


def test_sold_share_divides_by_opening_plus_new():
    stock = pd.DataFrame({"snapshot_date": pd.to_datetime(["2026-11-01"] * 3 + ["2026-11-02"]),
                          "branch": ["A", "A", "B", "A"], "pcs": [1.0] * 4, "value": [100.0] * 4})
    sales = pd.DataFrame({"sale_date": pd.to_datetime(["2026-11-01", "2026-11-03", "2026-11-03"]),
                          "branch": ["A", "A", "B"], "pcs": [1.0, 1.0, -1.0], "value": [100.0, 100.0, -100.0]})
    new = pd.DataFrame({"label_date": pd.to_datetime(["2026-11-02"]), "branch": ["A"], "pcs": [1.0], "value": [50.0]})
    s = mv.sold_share(stock, sales, new, "2026-11-01", "2026-11-03")
    assert s["sold_pcs"].iloc[0] == 2 and s["sold_pct"].iloc[0] == pytest.approx(2 / 4)    # a return is not a sale
    assert s.attrs["stock_date"] == pd.Timestamp("2026-11-01")
    b = mv.sold_share(stock, sales, new, "2026-11-01", "2026-11-03", keys=["branch"])
    assert b.loc["A", "sold_pct"] == pytest.approx(2 / 3) and b.loc["B", "sold_pct"] == 0
    # a day without its own snapshot uses the latest one before it
    assert mv.sold_share(stock, sales, new, "2026-11-03", "2026-11-03").attrs["stock_date"] == pd.Timestamp("2026-11-02")


def test_product_params_weight_by_forecast():
    rows = pd.DataFrame({"scope": ["KJ2", "KJ2"], "brick_group": ["g1", "g2"], "item_name": ["RING", "RING"],
                         "annual": [30.0, 10.0], "cover_days": [52.0, 92.0], "cover_demand": [4.0, 1.0],
                         "dispersion": [2.0, 1.0], "service_pct": [95.0, 80.0], "ideal_pcs": [10, 3]})
    p = mv.product_params(rows, RULES).loc[("KJ2", "RING")]
    assert p["cover_days"] == pytest.approx(62.0) and p["service_pct"] == pytest.approx(91.25)
    assert p["dispersion"] == pytest.approx(1.8) and p["ideal"] == 13


def test_window_sold_takes_the_same_3_months_a_year_earlier():
    sales = pd.DataFrame({"sale_date": pd.to_datetime(["2025-11-10", "2025-08-16", "2025-08-15", "2026-11-10"]),
                          "k": "a", "pcs": [2, 1, 5, 1]})
    w = mv.window_sold(sales, "2026-11-15", ["k"]).loc["a"]
    assert w["sold_3m_ly"] == 3                              # 16 Aug - 15 Nov 2025; 15 Aug is outside


def test_demand_trend_against_last_year():
    pct, label = mv.demand_trend([10, 6, 8, 3, 9, 5], [8, 8, 10, 2, 0, 5], 0.25, 8)
    assert pct[0] == pytest.approx(0.25) and label[0] == "Growing"          # exactly the threshold counts
    assert pct[1] == pytest.approx(-0.25) and label[1] == "Declining"
    assert label[2] == "Stable"                                              # -20%
    assert np.isnan(pct[3]) and label[3] == "Too few to tell"                # 5 pcs in the two periods
    assert np.isinf(pct[4]) and label[4] == "Growing"                        # nothing sold a year earlier
    assert label[5] == "Stable"                                              # 10 pcs, no change
