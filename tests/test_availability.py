import numpy as np
import pandas as pd

from kkj.metrics import availability as av

AS_OF = pd.Timestamp("2026-11-23")


def _sales(rows):
    return pd.DataFrame(rows, columns=["sale_date", "item_name", "labels"]).assign(
        sale_date=lambda d: pd.to_datetime(d["sale_date"]))


def _stock(rows):
    return pd.DataFrame(rows, columns=["snapshot_date", "item_name", "labels"]).assign(
        snapshot_date=lambda d: pd.to_datetime(d["snapshot_date"]))


def _year(item, n, start, held=10):
    """n sales spread over the 12 months from start, and `held` on display at two readings."""
    days = pd.date_range(start, periods=n, freq=f"{max(1, 360 // max(n, 1))}D")
    s = [(d, item, 1) for d in days]
    st = [(pd.Timestamp(start) + pd.Timedelta(days=60), item, held), (pd.Timestamp(start) + pd.Timedelta(days=240), item, held)]
    return s, st


def test_trend_labels():
    s, st = [], []
    for item, now, before, h_now, h_before in [("UP", 200, 100, 10, 10), ("FLAT", 100, 100, 10, 10),
                                               ("STOCK", 200, 100, 40, 10), ("FEW", 3, 2, 5, 5)]:
        a, b = _year(item, now, "2025-12-01", h_now), _year(item, before, "2024-12-01", h_before)
        s += a[0] + b[0]
        st += a[1] + b[1]
    t = av.trend(_sales(s), _stock(st), AS_OF, ["item_name"])
    assert t.loc["UP", "label"] == "Growing"
    assert t.loc["FLAT", "label"] == "Stable"
    assert t.loc["STOCK", "label"] == "Follows stock"      # 4x on display, 2x sold: sqrt effect explains it
    assert t.loc["FEW", "label"] == "Too few to tell"


def test_trend_new_when_nothing_on_display_a_year_ago():
    a = _year("NEW", 40, "2025-12-01")
    t = av.trend(_sales(a[0] + [("2025-01-05", "NEW", 1)]), _stock(a[1]), AS_OF, ["item_name"])
    assert t.loc["NEW", "label"] == "New"


def test_availability_counts_months_and_sold_per_held():
    st = pd.DataFrame({"snapshot_date": pd.to_datetime(["2026-01-10", "2026-01-20", "2026-03-10", "2026-03-20"]),
                       "brick_group": "G", "branch": "B", "labels": [2, 0, 4, 2]})
    st = st[st["labels"] > 0]
    sales = pd.DataFrame({"sale_date": pd.to_datetime(["2026-02-01", "2026-04-01", "2024-01-01"]),
                          "brick_group": "G", "branch": "B", "labels": [1, 2, 5]})
    a = av.availability(st, sales, AS_OF, min_months=2).loc[("G", "B")]
    assert a["months_on"] == 2 and a["available"]
    assert a["sold"] == 3                                   # the 2024 sale is outside the 12 months
    assert np.isclose(a["held"], 8 / 3)                     # 3 readings in the window, 8 labels in all


def test_rolling_12m_sums_each_window():
    s = _sales([("2025-01-15", "X", 1), ("2025-06-15", "X", 2), ("2026-02-15", "X", 4)])
    r = av.rolling_12m(s, AS_OF, ["item_name"], start="2025-12-31")
    assert r.loc["X", pd.Timestamp("2025-12-31")] == 3
    assert r.loc["X", AS_OF] == 4


def test_share_trend_adjusts_for_stock_and_needs_carats_to_agree():
    def rows(cat, n, start, ct):
        return [(d, cat, 1, ct) for d in pd.date_range(start, periods=n, freq=f"{max(1, 360 // n)}D")]
    s = (rows("A", 300, "2024-12-01", 1.0) + rows("A", 450, "2025-12-01", 1.5)      # share up, carats up
         + rows("B", 300, "2024-12-01", 1.0) + rows("B", 300, "2025-12-01", 0.5)    # share down, carats down
         + rows("C", 400, "2024-12-01", 1.0) + rows("C", 250, "2025-12-01", 1.0))
    sales = pd.DataFrame(s, columns=["sale_date", "category", "labels", "carats"])
    st = pd.DataFrame([(d, c, 10) for d in pd.to_datetime(["2025-03-01", "2026-03-01"]) for c in "ABC"],
                      columns=["snapshot_date", "category", "labels"])
    t = av.share_trend(sales, st, AS_OF, "category", ["A", "B", "C"], carats=True)
    assert t.loc["A", "label"] == "Growing"
    assert t.loc["C", "label"] == "Declining"
    assert abs(t[["share_now"]].sum().iloc[0] - 1) < 1e-9
    # same sales, but A's counter stock tripled: its share gain is explained by display
    st2 = st.copy()
    st2.loc[(st2["category"] == "A") & (st2["snapshot_date"] > "2025-12-01"), "labels"] = 30
    t2 = av.share_trend(sales, st2, AS_OF, "category", ["A", "B", "C"], carats=True)
    assert t2.loc["A", "label"] == "Follows stock"
    few = av.share_trend(sales, st, AS_OF, "category", ["A", "B", "C"], min_pcs=1000)
    assert set(few["label"]) == {"Too few to tell"}
