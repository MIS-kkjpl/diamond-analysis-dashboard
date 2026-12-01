"""
Read-only extraction for the calculation audit. Every query runs inside a READ ONLY transaction as powerbi_reader,
and is written here from the table definitions, not taken from kkj.db.queries.

Sources:
  stock      erp.stock_snapshot (daily load) and stock_hist.snapshot (ERP as-on pulls, legacy files); per date the
             best one: daily > as-on > legacy (stock_hist.snapshot_status = 'loaded' only)
  sales      sales.v_sales_line (net lines, returns negative)
  settings   config.setting (stored values), kkj.rules (documented defaults), config.location, config.branch,
             config.stock_param, config.ideal_stock_override
  saved      brain.ideal_stock, brain.brick_turn (what the nightly run stored and the pages show)
"""
from contextlib import contextmanager
from datetime import date, timedelta

import pandas as pd
from sqlalchemy import text

from kkj import settings
from kkj import rules as documented

SOURCE_RANK = {"erp.stock_snapshot": 1, "stock_hist.snapshot/erp_asof": 2, "stock_hist.snapshot/csv_legacy": 3}


@contextmanager
def read_only():
    """A connection whose transaction cannot write (SET TRANSACTION READ ONLY), rolled back at the end."""
    with settings.reader_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        try:
            yield conn
        finally:
            conn.rollback()


def frame(conn, sql, **params):
    return pd.read_sql(text(sql), conn, params=params)


# ── settings ──────────────────────────────────────────────────────────────────
def rules(conn):
    """({key: value}, [keys not stored, so taken from the documented default]). Stored values win."""
    stored = dict(conn.execute(text("SELECT key, value FROM config.setting")).all())
    out, missing = {}, []
    for r in documented.RULES:
        if r.key in stored:
            out[r.key] = stored[r.key]
        else:
            out[r.key] = r.default
            missing.append(r.key)
    return out, missing


def not_stock_locations(conn):
    return [r[0] for r in conn.execute(text("SELECT location FROM config.location WHERE NOT counts_as_stock"))]


def branches(conn):
    return frame(conn, "SELECT erp_branch, short_name, kind FROM config.branch")


def stock_params(conn):
    return frame(conn, "SELECT param, level, key, value FROM config.stock_param")


def overrides(conn):
    return frame(conn, "SELECT level, key, branch, pcs, reason FROM config.ideal_stock_override")


# ── dates ─────────────────────────────────────────────────────────────────────
def stock_dates(conn):
    """One row per stock date: its best source (daily > as-on > legacy) and the label rows it holds."""
    df = frame(conn, """
        WITH d AS (
            SELECT snapshot_date, 'erp.stock_snapshot' AS source, count(*) AS labels
            FROM erp.stock_snapshot GROUP BY snapshot_date
            UNION ALL
            SELECT s.snapshot_date, 'stock_hist.snapshot/' || s.source, s.labels
            FROM stock_hist.snapshot_status s WHERE s.status = 'loaded')
        SELECT snapshot_date, source, labels FROM d ORDER BY snapshot_date""")
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    df["rank"] = df["source"].map(SOURCE_RANK).fillna(9)
    return df.sort_values(["snapshot_date", "rank"]).drop_duplicates("snapshot_date").reset_index(drop=True)


def last_final_sales_day(conn, today=None):
    """The latest day whose sales can no longer change: a successful ERP sales load covered it and finished after the
    day was over (finish time in IST). Never today. None if no load qualifies."""
    today = pd.Timestamp(today or pd.Timestamp.now()).normalize()
    loads = frame(conn, """SELECT date_from, date_to, (finished_at AT TIME ZONE 'Asia/Kolkata')::date AS finished_day
                           FROM sales.load_log WHERE source = 'erp' AND status = 'success' AND finished_at IS NOT NULL""")
    best = None
    for f, t, fin in loads.itertuples(index=False):
        closed = min(pd.Timestamp(t), pd.Timestamp(fin) - pd.Timedelta(days=1), today - pd.Timedelta(days=1))
        if closed >= pd.Timestamp(f):
            best = closed if best is None else max(best, closed)
    return best


# ── stock ─────────────────────────────────────────────────────────────────────
STOCK_COLS = """snapshot_date, branch, location, barcode, set_item_barcode, item_class_group, purity, item_name,
                dia_wt, gross_wt, pcs, coalesce(taxable_amount, item_amt) AS value"""


def stock_rows(conn, dates_df, rule_values):
    """Label rows on the given dates (rows of stock_dates), each date from its best source, own goods only and only
    at locations that count as stock. Adds 'source' (the table the row came from)."""
    xg, xp = list(rule_values["excluded_groups"]), list(rule_values["excluded_products"])
    locs = not_stock_locations(conn)
    by_src = {s: [d.date() for d in g["snapshot_date"]] for s, g in dates_df.groupby("source")}
    parts = []
    keep = """NOT (coalesce(item_class_group, '') = ANY(:xg) OR coalesce(item_name, '') = ANY(:xp))
              AND NOT (coalesce(location, '') = ANY(:locs))"""
    if by_src.get("erp.stock_snapshot"):
        parts.append(frame(conn, f"SELECT {STOCK_COLS} FROM erp.stock_snapshot WHERE snapshot_date = ANY(:d) AND {keep}",
                           d=by_src["erp.stock_snapshot"], xg=xg, xp=xp, locs=locs).assign(source="erp.stock_snapshot"))
    for src in ("erp_asof", "csv_legacy"):
        ds = by_src.get(f"stock_hist.snapshot/{src}")
        if ds:
            parts.append(frame(conn, f"""SELECT {STOCK_COLS} FROM stock_hist.snapshot
                                        WHERE source = :s AND snapshot_date = ANY(:d) AND {keep}""",
                               s=src, d=ds, xg=xg, xp=xp, locs=locs).assign(source=f"stock_hist.snapshot/{src}"))
    df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    if len(df):
        df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    return df


# ── sales ─────────────────────────────────────────────────────────────────────
def sale_lines(conn, after, upto, rule_values):
    """Net sale lines with sale_date in (after, upto], own goods only (judged on the sale line, as the app's filter is
    written). A return without a barcode takes the barcode of the sale it reverses (same original bill and
    inventory reference). Order-booked lines are kept and flagged; the caller decides."""
    xg, xp = list(rule_values["excluded_groups"]), list(rule_values["excluded_products"])
    df = frame(conn, """
        SELECT line_id, source, sale_date, bill_no, barcode, set_item_barcode, item_class_group, item_name, branch, purity,
               dia_wt, gross_wt, pcs, coalesce(taxable_amount, item_amt) AS value, coalesce(order_booked, false) AS order_booked,
               orig_bill_no, inventory_ref_code
        FROM sales.v_sales_line
        WHERE sale_date > :a AND sale_date <= :b
          AND NOT (coalesce(item_class_group, '') = ANY(:xg) OR coalesce(item_name, '') = ANY(:xp))""",
               a=after, b=upto, xg=xg, xp=xp)
    df["sale_date"] = pd.to_datetime(df["sale_date"])
    ret = df[(df["pcs"] < 0) & df["barcode"].isna() & df["orig_bill_no"].notna()]
    if len(ret):
        orig = frame(conn, """
            SELECT DISTINCT ON (bill_no, inventory_ref_code) bill_no, inventory_ref_code, barcode
            FROM sales.v_sales_line WHERE pcs > 0 AND barcode IS NOT NULL AND bill_no = ANY(:b)
            ORDER BY bill_no, inventory_ref_code, sale_date DESC, line_id""", b=ret["orig_bill_no"].unique().tolist())
        m = ret.merge(orig, left_on=["orig_bill_no", "inventory_ref_code"], right_on=["bill_no", "inventory_ref_code"],
                      how="left", suffixes=("", "_orig"))
        df.loc[ret.index, "barcode"] = m["barcode_orig"].to_numpy()
    return df


def labels_of(conn, barcodes):
    """Each barcode's most recent stock label (any snapshot, daily load preferred on the same date) and, separately,
    its most recent valid-looking set id (letters then a number not starting with 0)."""
    b = [x for x in pd.Series(list(barcodes)).dropna().unique().tolist()]
    if not b:
        return pd.DataFrame(columns=["barcode"]), pd.DataFrame(columns=["barcode", "label_set"])
    union = """SELECT snapshot_date, 0 AS pref, barcode, set_item_barcode, item_class_group, purity, item_name, dia_wt, gross_wt
               FROM erp.stock_snapshot WHERE barcode = ANY(:b)
               UNION ALL
               SELECT snapshot_date, 1, barcode, set_item_barcode, item_class_group, purity, item_name, dia_wt, gross_wt
               FROM stock_hist.snapshot WHERE barcode = ANY(:b)"""
    lab = frame(conn, f"""SELECT DISTINCT ON (barcode) barcode, item_class_group, purity, item_name, dia_wt, gross_wt
                          FROM ({union}) u ORDER BY barcode, snapshot_date DESC, pref""", b=b)
    sets = frame(conn, f"""SELECT DISTINCT ON (barcode) barcode, set_item_barcode AS label_set
                           FROM ({union}) u WHERE set_item_barcode ~ '^[A-Z]+[1-9][0-9]*$'
                           ORDER BY barcode, snapshot_date DESC, pref""", b=b)
    return lab, sets


# ── saved by the nightly run ──────────────────────────────────────────────────
def saved_ideal(conn):
    """brain.ideal_stock at its latest date, branch rows (scope = a branch)."""
    return frame(conn, """SELECT * FROM brain.ideal_stock
                          WHERE as_of = (SELECT max(as_of) FROM brain.ideal_stock) AND scope <> 'Company'""")


def saved_turn(conn):
    """brain.brick_turn, brick-group rows, at its latest date."""
    return frame(conn, """SELECT * FROM brain.brick_turn
                          WHERE as_of = (SELECT max(as_of) FROM brain.brick_turn) AND level = 'group'""")


def month_ago(d, months):
    """Calendar arithmetic: the same day `months` earlier, clamped to the month's last day (31 May - 3 = 28/29 Feb)."""
    d = pd.Timestamp(d)
    y, m = divmod(d.month - 1 - months, 12)
    year, month = d.year + y, m + 1
    last = (pd.Timestamp(year=year, month=month, day=1) + pd.offsets.MonthEnd(0)).day
    return pd.Timestamp(year=year, month=month, day=min(d.day, last))


def as_date(x):
    return x.date() if isinstance(x, pd.Timestamp) else x if isinstance(x, date) else pd.Timestamp(x).date()


__all__ = ["read_only", "rules", "branches", "stock_params", "overrides", "stock_dates", "last_final_sales_day",
           "stock_rows", "sale_lines", "labels_of", "saved_ideal", "saved_turn", "month_ago", "timedelta"]
