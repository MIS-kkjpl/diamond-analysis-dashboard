import numpy as np
import pandas as pd
import pytest

from kkj import rules as rules_mod
from kkj.metrics import item_forecast as ifc

LAST = pd.Period("2026-10", "M")
FEST = pd.DataFrame({"name": ["Dhanteras", "Dussehra", "Dhanteras", "Dhanteras", "Dhanteras", "Dhanteras",
                              "Dhanteras", "Dhanteras"],
                     "day": pd.to_datetime(["2021-11-02", "2021-10-25", "2022-10-22", "2023-11-10", "2024-10-29",
                                            "2025-10-18", "2026-11-06", "2027-10-27"])})


def _units(item, per_day, start="2021-06-01", end="2026-10-31", festival_extra=0, weight_band="0.25–0.5ct",
           category="MICRO", value=50_000):
    """per_day pieces every day, plus festival_extra pieces on each Dhanteras."""
    days = pd.date_range(start, end)
    rows = [(d, per_day) for d in days]
    rows += [(d, festival_extra) for d in FEST.loc[FEST["name"] == "Dhanteras", "day"] if start <= str(d.date()) <= end]
    df = pd.DataFrame(rows, columns=["sale_date", "pcs"])
    df = df[df["pcs"] > 0]
    return df.assign(item_name=item, branch="KJ1", purity="18KT", category=category, weight_band=weight_band,
                     value=df["pcs"] * value)


def test_last_complete_month():
    s = pd.DataFrame({"sale_date": pd.to_datetime(["2026-11-24"])})
    assert ifc.last_complete_month(s) == pd.Period("2026-10", "M")
    s = pd.DataFrame({"sale_date": pd.to_datetime(["2026-11-30"])})
    assert ifc.last_complete_month(s) == pd.Period("2026-11", "M")


def test_params_from_rules():
    p = ifc.Params.from_rules({"ifc_combined": ["A + B", "C"], "ifc_horizon_months": 2})
    assert p.combined == (("A", "B"),)          # a single name is not a combination
    assert p.horizon == 2


def test_forecast_rules_defined():
    keys = {r.key for r in rules_mod.RULES if r.section == "Forecast"}
    assert {"ifc_min_pcs_year", "ifc_horizon_months", "ifc_mix_months", "ifc_combined", "ifc_pick_tests"} <= keys


def test_dussehra_inside_diwali_season_is_dropped():
    ev = ifc.festival_events(FEST)
    assert "Dussehra" not in set(ev["name"])     # 25 Oct 2021 is inside Dhanteras 2 Nov 2021 -21 days
    d = ev[ev["name"] == "Dhanteras"].iloc[0]
    assert d["start"] == pd.Timestamp("2021-10-12") and d["end"] == pd.Timestamp("2021-11-03")


def test_festival_model_measures_lift_and_places_it_by_date():
    u = _units("X", 1, festival_extra=60)
    model = ifc.FestivalModel(u, ifc.festival_events(FEST), "2027-12-31")
    assert model.normal_rate(pd.Timestamp("2026-10-31")) == pytest.approx(1.0)
    # window = 23 days at 1/day + 60 extra on Dhanteras = 83 pieces = 83 normal days
    assert model.lifts(pd.Timestamp("2026-10-31"))["Dhanteras"] == pytest.approx(83, rel=0.01)
    # Dhanteras 6 Nov 2026: window 16 Oct - 7 Nov, 7 of its 23 days in November
    nov = model.forecast(pd.Period("2026-10", "M"), [pd.Period("2026-11", "M")])[0]
    assert nov == pytest.approx(23 + 83 * 7 / 23, rel=0.01)
    # Dhanteras 27 Oct 2027: window 6-28 Oct, all in October -> Oct = 8 normal days + 83, Nov = 30 normal days
    u = _units("X", 1, end="2027-08-31", festival_extra=60)
    model = ifc.FestivalModel(u, ifc.festival_events(FEST), "2027-12-31")
    f = model.forecast(pd.Period("2027-08", "M"), [pd.Period("2027-10", "M"), pd.Period("2027-11", "M")])
    assert f == pytest.approx([8 + 83, 30], rel=0.01)


def test_backtest_never_sees_the_future():
    u = _units("X", 2)
    m = ifc.monthly(u, LAST)
    model = ifc.FestivalModel(u, ifc.festival_events(FEST), "2027-01-31")
    a = ifc.backtest(m["pcs"], model, LAST, 3)
    later = pd.concat([u, _units("X", 50, start="2025-01-01")])   # a jump from Jan 2025
    m2 = ifc.monthly(later, LAST)
    model2 = ifc.FestivalModel(later, ifc.festival_events(FEST), "2027-01-31")
    b = ifc.backtest(m2["pcs"], model2, LAST, 3)
    before = a["origin"] <= pd.Period("2024-12", "M")
    pd.testing.assert_series_equal(a.loc[before, "forecast"], b.loc[before, "forecast"])
    assert (b.loc[~before, "forecast"].values > a.loc[~before, "forecast"].values).any()


def test_score_and_range():
    t = pd.DataFrame({"method": ["A"] * 4 + ["B"] * 4, "origin": list(pd.period_range("2025-01", periods=4, freq="M")) * 2,
                      "forecast": [10, 10, 10, 10, 20, 20, 20, 20], "actual": [10, 9, 11, 10] * 2})
    s = ifc.score(t, 4)
    assert s.index[0] == "A"
    assert s.loc["A", "accuracy"] == pytest.approx(95.0)
    lo, hi = ifc.forecast_range(t, "A", 4)
    assert lo < 1 < hi


def test_split_shares_and_thin_cells():
    u = pd.concat([_units("X", 1, start="2025-11-01", weight_band="0.25–0.5ct", category="MICRO"),
                   _units("X", 1, start="2026-10-30", weight_band="1–2ct", category="MICRO")])
    sp = ifc.split(u, 100, LAST, ifc.Params(), ["X"])
    assert sp["share"].sum() == pytest.approx(1.0)
    thin = sp[sp["weight_band"] == "1–2ct"].iloc[0]
    assert thin["sold_mix"] == 2 and thin["thin"]                     # under 3 sold: thin, still has its share
    assert sp["forecast"].sum() == pytest.approx(100)                 # cells add up to the total


def test_combined_items_split_by_recent_share():
    old = _units("Half", 2, end="2026-04-30")
    new = _units("Pendant", 2, start="2026-05-01")
    p = ifc.Params(combined=(("Half", "Pendant"),))
    groups, listing = ifc.forecast_items(pd.concat([old, new]), LAST, p)
    assert list(groups) == ["Half + Pendant"] and set(groups["Half + Pendant"]) == {"Half", "Pendant"}
    sp = ifc.split(pd.concat([old, new]), 100, LAST, p, ["Half", "Pendant"])
    by_item = sp.groupby("item_name")["share"].sum()
    assert by_item["Pendant"] == pytest.approx(1.0)                 # last 6 months: only Pendant sold


def test_saved_rows_match_the_tables():
    from kkj.brain import item_forecast as job
    sold = _units("BIG", 1, festival_extra=30)
    stock = pd.DataFrame({"snapshot_date": "2026-11-24", "branch": "KJ1", "purity": "18KT", "item_name": ["BIG"] * 9,
                          "category": "MICRO", "weight_band": "0.25–0.5ct", "pcs": 1.0, "value": 50_000.0})
    out = ifc.run(sold, stock, FEST, {"ifc_combined": []}, last_month=LAST)
    out["as_of"] = pd.Timestamp("2026-11-24").date()
    f = job.frames(out, run_id=7)
    assert set(f) == set(job.TABLES)
    assert {"as_of", "item", "members", "last_month", "method", "forecast", "cover_months", "run_id"} <= set(f["item_forecast"])
    assert f["item_forecast"]["last_month"].iloc[0] == pd.Timestamp("2026-10-01").date()
    fm = f["item_forecast_month"]
    assert fm["month"].tolist()[-3:] == [pd.Timestamp(m).date() for m in ("2026-11-01", "2026-12-01", "2027-01-01")]
    assert len(fm) == ifc.HISTORY_SHOWN + 3 and fm["actual"].notna().sum() == ifc.HISTORY_SHOWN
    assert set(f["item_forecast_split"]) == {"as_of", "item", "item_name", "weight_band", "category", "sold_mix",
                                             "share", "forecast", "thin", "price", "amount", "stock_pcs",
                                             "stock_value"}
    assert set(f["item_forecast_test"]) == {"as_of", "item", "method", "origin", "forecast", "actual"}


def test_run_end_to_end():
    sold = pd.concat([_units("BIG", 1, festival_extra=30), _units("SMALL", 0.1)])
    sold = sold[sold["pcs"] > 0]
    small = sold["item_name"] == "SMALL"
    sold = pd.concat([sold[~small], sold[small].iloc[::30].assign(pcs=1)])   # ~12 a year
    stock = pd.DataFrame({"snapshot_date": "2026-11-24", "branch": "KJ1", "purity": "18KT",
                          "item_name": ["BIG"] * 90 + ["SMALL"] * 5, "category": "MICRO",
                          "weight_band": "0.25–0.5ct", "pcs": 1.0, "value": 50_000.0})
    out = ifc.run(sold, stock, FEST, {"ifc_combined": []}, last_month=LAST)
    items = out["items"].set_index("item")
    assert list(items.index) == ["BIG"]
    assert "SMALL" in out["others"].index and out["others"].loc["SMALL", "stock_pcs"] == 5
    big = items.loc["BIG"]
    assert big["accuracy"] > 90
    assert big["low"] <= big["forecast"] <= big["high"]
    assert big["cover_months"] == pytest.approx(90 / (big["forecast"] / 3))
    assert out["months"]["forecast"].notna().sum() == 3
    assert out["split"]["forecast"].sum() == pytest.approx(big["forecast"])
