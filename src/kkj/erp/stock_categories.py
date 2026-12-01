"""
Business Studio's 7 stock categories from several ERP pulls (config/stock_categories.json).

Business Studio takes the category from which export a row came from, so each pull carries its category.
The main diamond pull is split per set (set code, or the piece's own barcode): a set with any loose diamond
(or an SD set code) is Loose; one with any D Kundan Jewellery / Kundan / Polki piece (or a DPK set code) is
Kundan; watches are Watch; the rest is Diamond. Customer Diamond is not loaded.
Value is the ERP Item Amt plus Other Charges, as in Business Studio's files; Stone Mala takes Item Amt alone.
Platinum: the gold in a platinum piece sits in the ERP's stone line at the rate typed at labelling (often Rs 75/g);
Business Studio prices it at the day's 18K gold rate, so stock_value does too (see platinum_value).
"""
import json

import pandas as pd

from kkj import settings

CATEGORIES_FILE = settings.CONFIG_DIR / "stock_categories.json"
CATEGORIES = ["diamond", "kundan", "loose", "platinum", "stone", "stone_mala", "watch"]


def load_config(path=CATEGORIES_FILE):
    cfg = json.loads(path.read_text(encoding="utf-8"))
    used = [p["category"] for p in cfg["pulls"]] + [r["category"] for r in cfg["main_rules"]["set_rules"]]
    unknown = sorted(set(used) - set(CATEGORIES))
    if unknown:
        raise ValueError(f"Unknown categories in {path.name}: {unknown}")
    return cfg


def set_key(df):
    """A set's code, or the piece's own barcode when it is not in a set."""
    return df["set_item_barcode"].where(df["set_item_barcode"].notna() & df["set_item_barcode"].ne(""),
                                        df["barcode"]).astype(str).str.strip()


def main_categories(df, rules):
    """Category per row of the main pull, decided per set."""
    key = set_key(df)
    name = df["item_name"].fillna("").str.upper()
    group = df["item_class_group"].fillna("")
    cat = pd.Series("diamond", index=df.index)
    decided = pd.Series(False, index=df.index)
    for r in rules["set_rules"]:
        hit = group.isin(r.get("any_group", []))
        for word in r.get("name_contains", []):
            hit |= name.str.contains(word, regex=False)
        hit |= key.str.startswith(tuple(r.get("set_prefix", []))) if r.get("set_prefix") else False
        sets = set(key[hit])
        now = ~decided & key.isin(sets)
        cat[now] = r["category"]
        decided |= now
    return cat


def assign(frames, cfg):
    """frames: {pull name: cleaned df}. Returns (rows to load with stock_category, pull, stock_value; counts left out)."""
    rules = cfg["main_rules"]
    parts, left_out = [], {}
    for p in cfg["pulls"]:
        df = frames[p["name"]].assign(stock_category=p["category"], pull=p["name"])
        if p["name"] == "main":
            not_loaded = df["item_class_group"].isin(rules["not_loaded_groups"])
            left_out = {f"group {g}": int(df["item_class_group"].eq(g).sum()) for g in rules["not_loaded_groups"]}
            df = df[~not_loaded].copy()
            df["stock_category"] = main_categories(df, rules)
        parts.append(df)
    out = pd.concat(parts, ignore_index=True)
    # Business Studio's value: Item Amt + Other Charges, except Stone Mala, which it values at Item Amt alone
    other = out["other_charges"].fillna(0).where(out["stock_category"] != "stone_mala", 0)
    out["stock_value"] = out["item_amt"].fillna(0) + other
    pt = out["stock_category"] == "platinum"
    if pt.any():
        out.loc[pt, "stock_value"] += platinum_gold_change(out[pt], gold_rate_18k(out), cfg["platinum_gold"])
    return unique_barcodes(out), left_out


def gold_rate_18k(df):
    """The day's 18K gold rate per gram: the rate most 18K (purity 75) labels in the same pulls carry."""
    rates = df.loc[df["purity"].eq(75) & df["rate"].gt(0), "rate"]
    if rates.empty:
        raise ValueError("No 18K labels in the pulls, so no gold rate to price the gold in platinum pieces.")
    return float(rates.mode().iloc[0])


def platinum_gold_change(pt, rate_18k, rules):
    """Change to each platinum label's value when its gold is priced at today's 18K rate.

    The ERP stone line holds diamonds + colour stones (carats) and the gold (grams). Gold grams = stone wt minus
    the diamond and colour-stone carats in grams; its ERP amount = stone amt minus diamond and colour-stone amt.
    Only repriced when that part is priced like metal (under rules['max_rate_per_g'] a gram), so a stone line
    holding real stones is left as the ERP has it."""
    num = lambda c: pt[c].astype(float).fillna(0)
    gold_g = (num("stone_wt") - (num("dia_wt") + num("cst_wt")) * rules["grams_per_carat"]).round(3)
    gold_amt = num("stone_amt") - num("dia_amt") - num("cst_amt")
    is_gold = (gold_g > 0) & (gold_amt > 0) & (gold_amt < gold_g * rules["max_rate_per_g"])
    return (gold_g * rate_18k - gold_amt).where(is_gold, 0).round(2)


def unique_barcodes(df):
    """Batch stock (loose stones) keeps one barcode across locations: such rows get code@location, then
    code@location#sr_no if still shared, so (snapshot_date, barcode) stays unique."""
    df = df.copy()
    for suffix in (lambda d: "@" + d["location"].fillna(""), lambda d: "#" + d["sr_no"].astype(str)):
        shared = df["barcode"].duplicated(keep=False)
        if not shared.any():
            break
        df.loc[shared, "barcode"] = df.loc[shared, "barcode"] + suffix(df.loc[shared])
    return df
