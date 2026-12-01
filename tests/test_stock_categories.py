"""Business Studio category rules (kkj.erp.stock_categories), offline."""
import pandas as pd

from kkj.erp.stock_categories import assign, load_config

COLS = ["sr_no", "barcode", "set_item_barcode", "item_name", "item_class_group", "location", "item_amt",
        "other_charges"]


STONE_COLS = ["purity", "rate", "stone_wt", "dia_wt", "cst_wt", "stone_amt", "dia_amt", "cst_amt"]


def frame(rows, stones=None):
    """rows in COLS order; stones: {barcode: dict of STONE_COLS} (others 0)."""
    df = pd.DataFrame(rows, columns=COLS)
    for c in STONE_COLS:
        df[c] = df["barcode"].map(lambda b: (stones or {}).get(b, {}).get(c, 0)).astype(float)
    return df


def test_assign_follows_business_studio():
    cfg = load_config()
    frames = {
        "main": frame([
            (1, "A1", None, "D RING", "Diamond Jewellery", "KJ1", 10, None),
            (2, "S1a", "SDRN1", "D RING", "Diamond Jewellery", "KJ1", 20, None),     # set with a loose diamond
            (3, "S1b", "SDRN1", "LOOSE DIAMOND", "LOOSE DIAMOND", "KJ1", 30, None),  # -> whole set loose
            (4, "L1", None, "LOOSE DIAMOND (C)", "LOOSE DIAMOND", "KJ3", 5, None),   # loose stone itself
            (5, "P1", None, "D POLKI SET", "D Kundan Jewellery", "KJ2", 40, None),   # polki -> kundan
            (6, "K1", None, "F D KUNDAN SET", "MRP DIAMOND", "KJ2", 50, 7),          # + other charges
            (7, "M1", "DPK9", "MANGALSUTRA D", "Diamond Jewellery", "KJ2", 8, None),  # DPK set code -> kundan
            (8, "W1", None, "F D WATCH FIX", "MRP DIAMOND", "KJ2", 60, 3),
            (9, "C1", None, "CUSTOMER DIAMOND", "Customer Diamond", "KJ3", 0, None),  # not loaded
        ], stones={"A1": {"purity": 75, "rate": 9727}, "S1a": {"purity": 75, "rate": 9727},
                   "M1": {"purity": 58.3, "rate": 8106}}),
        "platinum": frame([(1, "P7", None, "PT RING", "PLATINUM", "KJ1", 70, None),
                           (2, "P8", None, "PT RING", "PLATINUM", "KJ1", 74671.25, None),   # gold + diamond
                           (3, "P9", None, "PT RING", "PLATINUM", "KJ1", 100000, None)],    # real stone: kept
                          stones={"P8": {"stone_wt": 2.69, "dia_wt": 0.3, "stone_amt": 37397.25, "dia_amt": 37200},
                                  "P9": {"stone_wt": 1.0, "stone_amt": 50000}}),
        "stone": frame([(1, "S1/1", None, "RUBY (MQ)", "LOOSE STONE", "Approval", 5, None),   # batch: 2 places
                        (2, "S1/1", None, "RUBY (MQ)", "LOOSE STONE", "MO Diamond", 6, None)]),
        "stonemala": frame([(1, "M9", None, "STONE MALA FIX", "MRP STONE", "KJ3", 9, 4)]),  # other charges not added
    }
    out, left_out = assign(frames, cfg)
    cat = dict(zip(out["barcode"], out["stock_category"]))
    assert cat == {"A1": "diamond", "S1a": "loose", "S1b": "loose", "L1": "loose", "P1": "kundan", "K1": "kundan",
                   "M1": "kundan", "W1": "watch", "P7": "platinum", "P8": "platinum", "P9": "platinum", "S1/1@Approval": "stone",
                   "S1/1@MO Diamond": "stone", "M9": "stone_mala"}
    assert left_out == {"group Customer Diamond": 1}
    assert out["barcode"].is_unique
    value = dict(zip(out["barcode"], out["stock_value"]))
    assert value["K1"] == 57 and value["W1"] == 63 and value["A1"] == 10 and value["M9"] == 9
    # PRN1519 on 25 Nov: 2.69 g stone - 0.3 ct diamond (0.06 g) = 2.63 g gold at 18K 9,727 -> Business Studio's figure
    assert value["P8"] == 74671.25 - 37397.25 + 37200 + 2.63 * 9727
    assert value["P7"] == 70 and value["P9"] == 100000
