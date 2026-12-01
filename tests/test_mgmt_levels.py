"""Management-level rules (kkj.study.mgmt_levels.classify): one synthetic brick per branch, no database."""
import pytest

from kkj.study import mgmt_levels as ml

CFG = {**ml.CONFIG, "SIGNATURE_MIN_ASP": 360_000.0}


def brick(**kw):
    b = {"brick": "18KT · D RING · 0.25–0.5ct", "history_months": 60, "first_seen": "2021-06", "asp": 50_000.0,
         "annual": 120.0, "item_group": "Diamond Jewellery", "report_level": "L5", "s6": 60, "s12": 120, "s24": 250,
         "display_share": 1.0, "stock_pcs": 40, "suitability": "Excellent", "score": 95.0, "sbc": "smooth",
         "trend": "Stable", "tested_err": 0.15}
    b.update(kw)
    return b


def test_a_insufficient_history():
    lv, status, sig, why = ml.classify(brick(history_months=8, first_seen="2026-03"), CFG)
    assert lv == ml.UNASSIGNED and not sig and "8 months" in why


def test_b_signature_candidate():
    b = brick(asp=520_000.0, annual=4.1, report_level="L2", s12=3, display_share=0.8, stock_pcs=6)
    lv, status, sig, why = ml.classify(b, CFG)
    assert (lv, status, sig) == (ml.L3_SIG, "Candidate – confirm", True)
    assert "4.1 pcs/yr" in why and "₹5.20L" in why and "80%" in why


def test_b_signature_needs_no_display_but_reason_flags_it():
    b = brick(asp=900_000.0, annual=0.3, report_level="L1", s12=0, display_share=0.2, stock_pcs=1)
    lv, _, sig, why = ml.classify(b, CFG)
    assert lv == ml.L3_SIG and sig and "below 50%" in why


def test_c_range_review_low_volume():
    b = brick(asp=80_000.0, annual=1.0, report_level="L1", s12=1, suitability="Insufficient data", sbc="intermittent")
    lv, status, sig, why = ml.classify(b, CFG)
    assert (lv, status, sig) == (ml.L3_RANGE, "Not signature", False) and "forecasting zero" in why


def test_c_excluded_group_is_possible_signature():
    b = brick(asp=900_000.0, annual=1.3, report_level="L1", s12=0, item_group="Broken Dia Jew")
    lv, status, sig, why = ml.classify(b, CFG)
    assert (lv, status, sig) == (ml.L3_RANGE, "Possible – manual check", False) and "excluded" in why


def test_c_no_sale_in_12_months_even_at_level_3():
    lv, *_ = ml.classify(brick(report_level="L3", annual=7.0, s12=0, asp=60_000.0), CFG)
    assert lv == ml.L3_RANGE


def test_d_forecast_driven():
    lv, status, sig, why = ml.classify(brick(), CFG)
    assert (lv, sig) == (ml.L1, False) and "follow the forecast" in why and "15%" in why


@pytest.mark.parametrize("kw,trigger", [
    ({"report_level": "L3", "annual": 10.0, "suitability": "Good", "sbc": "intermittent"}, "L3"),
    ({"report_level": "L2", "annual": 4.0, "suitability": "Low"}, "L2"),
    ({"sbc": "erratic"}, "erratic"),
    ({"trend": "Increasing"}, "rising"),
    ({"report_level": "L4", "suitability": "Moderate"}, "suitability Moderate"),
])
def test_e_hybrid_names_trigger(kw, trigger):
    lv, _, sig, why = ml.classify(brick(**kw), CFG)
    assert lv == ml.L2 and not sig and trigger in why


def test_overrides():
    cand = brick(asp=520_000.0, annual=4.1, report_level="L2", s12=3, suitability="Low")
    assert ml.apply_override(cand, {"signature_confirmed": "Y"}, CFG)[:3] == (ml.L3_SIG, "Confirmed", True)
    lv, status, sig, why = ml.apply_override(cand, {"signature_confirmed": "N", "note": "sells on order"}, CFG)
    assert lv == ml.L2 and not sig and "declined" in why and "sells on order" in why
    lv, _, _, why = ml.apply_override(brick(), {"forced_level": ml.L3_RANGE}, CFG)
    assert lv == ml.L3_RANGE and why.startswith("Forced") and ml.L1 in why
    with pytest.raises(ValueError):
        ml.apply_override(brick(), {"forced_level": "Level 9"}, CFG)
