"""
Read queries shared by the web app (cached in kkj.web.common) and the recommendation
engine (kkj.brain.run). Each takes an open SQLAlchemy connection and returns a DataFrame.
"""
import pandas as pd
from sqlalchemy import text

from kkj.scope import DIAMOND_GROUPS, excluded, in_stock, own_goods

STOCK_COLUMNS = """snapshot_date, barcode, label_no, branch, location, set_item_barcode, item_class_group, item_name,
    category, supplier, pcs, gross_wt, net_wt, dia_wt, dia_amt, rate, item_amt, taxable_amount, age_days,
    days_from_branch_in, branch_in_date, coalesce(label_dt, labeling_date) AS label_date"""


def read(conn, sql, **params):
    """A query as a DataFrame. Queries using kkj.scope.own_goods() get the current exclusions as parameters."""
    if ":x_groups" in sql:
        params["x_groups"], params["x_products"] = excluded(conn)
    return pd.read_sql(text(sql), conn, params=params)


def stock_latest(conn):
    """Every label that counts in the latest production snapshot (erp.stock_snapshot): exclusions left out."""
    return read(conn, f"""SELECT {STOCK_COLUMNS} FROM erp.stock_snapshot
                         WHERE snapshot_date = (SELECT max(snapshot_date) FROM erp.stock_snapshot) AND {own_goods()}
                           AND {in_stock()}""")


def stock_bs_latest(conn):
    """The latest day of erp.stock_snapshot_bs: every label in Business Studio's 7 categories (no exclusions,
    as in Business Studio)."""
    return read(conn, """SELECT * FROM erp.stock_snapshot_bs
                         WHERE snapshot_date = (SELECT max(snapshot_date) FROM erp.stock_snapshot_bs)""")


def stock_bs_counted(conn):
    """Latest day of erp.stock_snapshot_bs (all 7 categories, Business Studio's values) with Stockwise's
    exclusions (excluded groups/products, locations that are not stock) left out: Stock on hand."""
    return read(conn, f"""SELECT {STOCK_COLUMNS}, stock_category, stock_value FROM erp.stock_snapshot_bs
                         WHERE snapshot_date = (SELECT max(snapshot_date) FROM erp.stock_snapshot_bs) AND {own_goods()}
                           AND {in_stock()}""")


def stock_on(conn, snapshot_date):
    return read(conn, f"SELECT {STOCK_COLUMNS} FROM erp.stock_snapshot WHERE snapshot_date = :d AND {own_goods()} AND {in_stock()}",
                d=snapshot_date)


def stock_series(conn):
    """Company stock totals per date, best source per date (ERP daily > ERP as-on > legacy file)."""
    df = read(conn, f"""
        SELECT snapshot_date, 'ERP daily' AS source, 1 AS rank,
               sum(coalesce(taxable_amount, item_amt)) AS value, sum(pcs) AS pcs, count(*) AS labels
        FROM erp.stock_snapshot WHERE {own_goods()} AND {in_stock()} GROUP BY 1
        UNION ALL
        SELECT snapshot_date, CASE source WHEN 'erp_asof' THEN 'ERP as-on' ELSE 'Legacy file' END,
               CASE source WHEN 'erp_asof' THEN 2 ELSE 3 END,
               sum(coalesce(taxable_amount, item_amt)), sum(pcs), count(*)
        FROM stock_hist.snapshot WHERE {own_goods()} AND {in_stock()} GROUP BY 1, 2, 3""")
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    df = df.sort_values(["snapshot_date", "rank"]).drop_duplicates("snapshot_date")
    return df.drop(columns="rank").reset_index(drop=True)


def stock_history(conn, date_from):
    """Piece-level company stock on every snapshot date since date_from, best source per date.

    value is on the common basis (taxable, else item_amt); age = snapshot date - label date.
    """
    df = read(conn, f"""
        WITH all_rows AS (
            SELECT snapshot_date, 1 AS rank, barcode, branch, location, item_class_group, item_name, supplier, pcs,
                   coalesce(taxable_amount, item_amt) AS value, coalesce(label_dt, labeling_date) AS label_date
            FROM erp.stock_snapshot WHERE snapshot_date >= :d
            UNION ALL
            SELECT snapshot_date, CASE source WHEN 'erp_asof' THEN 2 ELSE 3 END, barcode, branch, location,
                   item_class_group, item_name, supplier, pcs, coalesce(taxable_amount, item_amt),
                   coalesce(label_dt, labeling_date)
            FROM stock_hist.snapshot WHERE snapshot_date >= :d),
        best AS (SELECT snapshot_date, min(rank) AS rank FROM all_rows GROUP BY 1)
        SELECT a.* FROM all_rows a JOIN best USING (snapshot_date, rank)
        WHERE {own_goods('a')} AND {in_stock('a')}""", d=date_from)
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    df["age"] = (df["snapshot_date"] - pd.to_datetime(df["label_date"])).dt.days
    df["source"] = df.pop("rank").map({1: "ERP daily", 2: "ERP as-on", 3: "Legacy file"})
    return df


def stock_dates(conn):
    """Every date with usable stock and its best source: rank 1 ERP daily, 2 ERP as-on, 3 legacy file."""
    df = read(conn, """
        SELECT snapshot_date, min(rank) AS rank FROM (
            SELECT DISTINCT snapshot_date, 1 AS rank FROM erp.stock_snapshot
            UNION ALL
            SELECT snapshot_date, CASE source WHEN 'erp_asof' THEN 2 ELSE 3 END
            FROM stock_hist.snapshot_status WHERE status = 'loaded') d
        GROUP BY 1 ORDER BY 1""")
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    return df


# each labelled piece's set id (multi-label sets only), from its latest stock label
LABEL_SET = """SELECT DISTINCT ON (barcode) barcode, set_item_barcode
               FROM (SELECT snapshot_date, barcode, set_item_barcode FROM erp.stock_snapshot
                     WHERE set_item_barcode ~ '^[A-Z]+[1-9][0-9]*$'
                     UNION ALL
                     SELECT snapshot_date, barcode, set_item_barcode FROM stock_hist.snapshot
                     WHERE set_item_barcode ~ '^[A-Z]+[1-9][0-9]*$') s
               ORDER BY barcode, snapshot_date DESC"""


BRICK_STOCK = """snapshot_date, branch, location, barcode, set_item_barcode, item_class_group, purity, item_name,
    category, sub_category, dia_wt, gross_wt, pcs, coalesce(taxable_amount, item_amt) AS value"""


def brick_stock(conn, dates):
    """Company stock rows (brick columns) on the given snapshot dates, each date from its best source."""
    best = stock_dates(conn)
    best = best[best["snapshot_date"].isin(pd.to_datetime(pd.Series(list(dates))))]
    erp = [d.date() for d in best.loc[best["rank"] == 1, "snapshot_date"]]
    asof = [d.date() for d in best.loc[best["rank"] == 2, "snapshot_date"]]
    legacy = [d.date() for d in best.loc[best["rank"] == 3, "snapshot_date"]]
    df = read(conn, f"""
        SELECT {BRICK_STOCK} FROM erp.stock_snapshot WHERE snapshot_date = ANY(:erp) AND {own_goods()} AND {in_stock()}
        UNION ALL
        SELECT {BRICK_STOCK} FROM stock_hist.snapshot
        WHERE ((source = 'erp_asof' AND snapshot_date = ANY(:asof)) OR (source = 'csv_legacy' AND snapshot_date = ANY(:legacy)))
          AND {own_goods()} AND {in_stock()}""",
              erp=erp, asof=asof, legacy=legacy)
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    return df


def set_history(conn, set_ids):
    """Every label ever stocked under these set ids (ERP daily and stock history), and how each left stock if it was
    sold: (snapshot_date, barcode, set_item_barcode, item_name) and (barcode, sale_date, bill_no, sale_branch).
    Sales are matched by barcode: the sales report writes set numbers with each item's own prefix."""
    hist = read(conn, """
        SELECT snapshot_date, barcode, set_item_barcode, item_name FROM erp.stock_snapshot WHERE set_item_barcode = ANY(:ids)
        UNION
        SELECT snapshot_date, barcode, set_item_barcode, item_name FROM stock_hist.snapshot WHERE set_item_barcode = ANY(:ids)""",
                ids=list(set_ids))
    hist["snapshot_date"] = pd.to_datetime(hist["snapshot_date"])
    sold = read(conn, """SELECT DISTINCT ON (barcode) barcode, sale_date, bill_no, branch AS sale_branch
                         FROM sales.v_sales_line WHERE pcs > 0 AND barcode = ANY(:b) ORDER BY barcode, sale_date DESC""",
                b=hist["barcode"].dropna().unique().tolist())
    return hist, sold


def brick_sales(conn, date_from):
    """Net sale lines (returns negative) with the brick columns, since date_from.

    A sold piece belongs to the brick it was stocked in, so its brick columns come from its own
    label in stock history (matched by barcode; a return by the sale it reverses) and from the sale
    line only when there is no match. Legacy sale lines often lack the diamond weight.
    """
    df = read(conn, f"""
        WITH line AS (
            SELECT v.*, coalesce(v.barcode, o.barcode) AS label_barcode
            FROM sales.v_sales_line v
            LEFT JOIN sales.v_sales_line o ON v.pcs < 0 AND o.bill_no = v.orig_bill_no
                 AND o.inventory_ref_code = v.inventory_ref_code AND o.pcs > 0
            WHERE v.sale_date >= :d AND {own_goods('v')}),
        sold_barcodes AS (SELECT DISTINCT label_barcode AS barcode FROM line WHERE label_barcode IS NOT NULL),
        -- only the sold pieces' labels are looked up (the same result as over every label, much quicker)
        label_set AS (SELECT * FROM ({LABEL_SET}) z WHERE barcode IN (SELECT barcode FROM sold_barcodes)),
        label AS (
            SELECT DISTINCT ON (barcode) barcode, set_item_barcode, item_class_group, purity, item_name, category,
                   sub_category, dia_wt, gross_wt
            FROM (SELECT snapshot_date, barcode, set_item_barcode, item_class_group, purity, item_name, category,
                         sub_category, dia_wt, gross_wt FROM erp.stock_snapshot
                  WHERE barcode IN (SELECT barcode FROM sold_barcodes)
                  UNION ALL
                  SELECT snapshot_date, barcode, set_item_barcode, item_class_group, purity, item_name, category,
                         sub_category, dia_wt, gross_wt FROM stock_hist.snapshot
                  WHERE barcode IN (SELECT barcode FROM sold_barcodes)) s
            WHERE barcode IS NOT NULL
            ORDER BY barcode, snapshot_date DESC)
        SELECT l.sale_date, l.branch, l.bill_no, l.label_barcode AS barcode,
               coalesce(ls.set_item_barcode, l.set_item_barcode) AS set_item_barcode,
               coalesce(s.item_class_group, l.item_class_group) AS item_class_group,
               coalesce(s.purity, l.purity) AS purity, coalesce(s.item_name, l.item_name) AS item_name,
               CASE WHEN s.barcode IS NOT NULL THEN s.category ELSE l.category END AS category,
               CASE WHEN s.barcode IS NOT NULL THEN s.sub_category ELSE l.sub_category END AS sub_category,
               CASE WHEN s.barcode IS NOT NULL THEN s.dia_wt ELSE l.dia_wt END AS dia_wt,
               CASE WHEN s.barcode IS NOT NULL THEN s.gross_wt ELSE l.gross_wt END AS gross_wt,
               l.pcs, coalesce(l.taxable_amount, l.item_amt) AS value, s.barcode IS NOT NULL AS from_label,
               coalesce(l.order_booked, false) AS order_booked
        FROM line l LEFT JOIN label s ON s.barcode = l.label_barcode
             LEFT JOIN label_set ls ON ls.barcode = l.label_barcode""", d=date_from)
    df["sale_date"] = pd.to_datetime(df["sale_date"])
    return df


def sales_lines(conn, date_from):
    """Sales lines from sales.v_sales_line (ERP where loaded, legacy before) since date_from.

    set_item_barcode comes from the piece's stock label: the sales report writes the set number with the item's own
    prefix ('DPD1644' for the pendant of set 'DPS1644'), which does not tie the set's pieces together.
    """
    df = read(conn, f"""
        WITH label_set AS ({LABEL_SET})
        SELECT v.source, v.sale_date, v.bill_no, v.barcode, v.label_no,
               coalesce(ls.set_item_barcode, v.set_item_barcode) AS set_item_barcode, v.item_name, v.category,
               v.item_class_group, v.branch, v.location, v.salesman, v.supplier, v.pcs, v.dia_wt, v.item_amt,
               v.taxable_amount, v.age_days_at_sale, v.inventory_ref_code, v.orig_bill_no, v.orig_sale_date,
               v.sales_return_done
        FROM sales.v_sales_line v LEFT JOIN label_set ls ON ls.barcode = v.barcode
        WHERE v.sale_date >= :d AND {own_goods('v')}""", d=date_from)
    df["sale_date"] = pd.to_datetime(df["sale_date"])
    return df


BIG_DISCOUNT = 0.30          # a discount above this on one line is worth a second look


def odd_bills(conn, date_from):
    """ERP sale lines worth a second look: billed above the label value, discounted more than BIG_DISCOUNT, or
    billed at zero. Returns excluded (they mirror a sale)."""
    df = read(conn, f"""
        SELECT sale_date, bill_no, branch, salesman, barcode, item_name, item_amt AS label_value,
               taxable_amount AS billed, 1 - taxable_amount / nullif(item_amt, 0) AS discount,
               CASE WHEN taxable_amount = 0 THEN 'billed at zero'
                    WHEN taxable_amount > item_amt * 1.001 THEN 'billed above the label'
                    ELSE 'discount over {BIG_DISCOUNT:.0%}' END AS issue
        FROM sales.v_sales_line
        WHERE source = 'erp' AND pcs > 0 AND sale_date >= :d AND {own_goods()} AND taxable_amount IS NOT NULL
          AND (taxable_amount = 0 OR taxable_amount > item_amt * 1.001 OR taxable_amount < item_amt * (1 - :big))
        ORDER BY sale_date DESC""", d=date_from, big=BIG_DISCOUNT)
    df["sale_date"] = pd.to_datetime(df["sale_date"])
    return df


def sales_loads(conn):
    """Successful ERP sales loads: (date_from, date_to, finished_at in IST, naive). A day's sales are final once a load
    covering it finished after the day ended (kkj.metrics.movement.final_sales_day)."""
    df = read(conn, """SELECT date_from, date_to, finished_at AT TIME ZONE 'Asia/Kolkata' AS finished_at
                       FROM sales.load_log WHERE source = 'erp' AND status = 'success' AND finished_at IS NOT NULL""")
    for c in ("date_from", "date_to", "finished_at"):
        df[c] = pd.to_datetime(df[c])
    return df


def new_labels(conn, date_from):
    """Pieces labelled for the first time since date_from: the barcode's first voucher in the ERP history
    (erp.label_voucher) is a Labeling. Labelling again after a repair (HO Repair) or on the same document as a Stock
    Outward comes after earlier vouchers, so it is not new. A barcode whose history was never fetched counts as new
    when its label date is in the period (basis 'label date').

    What it is, where it is and its value come from its first stock row since date_from, else from its sale line;
    pieces in neither (or of an excluded group) are left out. sold_on = its first sale date, if sold."""
    df = read(conn, f"""
        WITH first_voucher AS (
            SELECT DISTINCT ON (l.barcode) l.barcode, l.doc_date AS label_date, l.doc_no, l.location AS labelled_at,
                   'voucher' AS basis
            FROM erp.label_voucher l
            WHERE l.voucher = 'Labeling' AND l.doc_date >= :d AND NOT coalesce(l.cancelled, false)
              AND NOT EXISTS (SELECT 1 FROM erp.label_voucher e
                              WHERE e.barcode = l.barcode AND (e.fy, e.seq) < (l.fy, l.seq))
            ORDER BY l.barcode, l.fy, l.seq),
        stock_rows AS (
            SELECT snapshot_date, barcode, branch, item_class_group, item_name, supplier, pcs, set_item_barcode,
                   dia_wt, gross_wt, coalesce(taxable_amount, item_amt) AS value,
                   coalesce(label_dt, labeling_date) AS label_date
            FROM erp.stock_snapshot WHERE snapshot_date >= :d AND {own_goods()} AND {in_stock()}
            UNION ALL
            SELECT snapshot_date, barcode, branch, item_class_group, item_name, supplier, pcs, set_item_barcode,
                   dia_wt, gross_wt, coalesce(taxable_amount, item_amt), coalesce(label_dt, labeling_date)
            FROM stock_hist.snapshot WHERE source = 'erp_asof' AND snapshot_date >= :d AND {own_goods()} AND {in_stock()}),
        first_stock AS (
            SELECT DISTINCT ON (barcode) * FROM stock_rows ORDER BY barcode, snapshot_date),
        no_history AS (
            SELECT s.barcode, s.label_date, NULL::text AS doc_no, NULL::text AS labelled_at, 'label date' AS basis
            FROM first_stock s
            WHERE s.label_date >= :d
              AND NOT EXISTS (SELECT 1 FROM erp.label_voucher_fetch f WHERE f.barcode = s.barcode)),
        new AS (SELECT * FROM first_voucher UNION ALL SELECT * FROM no_history),
        sold AS (
            SELECT DISTINCT ON (barcode) barcode, sale_date, branch, item_class_group, item_name, supplier, pcs,
                   set_item_barcode, dia_wt, gross_wt, coalesce(taxable_amount, item_amt) AS value
            FROM sales.v_sales_line WHERE pcs > 0 AND sale_date >= :d AND {own_goods()}
            ORDER BY barcode, sale_date)
        SELECT n.barcode, n.label_date, n.doc_no, n.labelled_at, n.basis, s.snapshot_date AS first_in_stock,
               coalesce(s.branch, x.branch) AS branch, coalesce(s.item_class_group, x.item_class_group) AS item_class_group,
               coalesce(s.item_name, x.item_name) AS item_name, coalesce(s.supplier, x.supplier) AS supplier,
               coalesce(s.pcs, x.pcs) AS pcs, coalesce(s.set_item_barcode, x.set_item_barcode) AS set_item_barcode,
               coalesce(s.dia_wt, x.dia_wt) AS dia_wt, coalesce(s.gross_wt, x.gross_wt) AS gross_wt,
               coalesce(s.value, x.value) AS value, x.sale_date AS sold_on
        FROM new n LEFT JOIN first_stock s USING (barcode) LEFT JOIN sold x USING (barcode)
        WHERE s.barcode IS NOT NULL OR x.barcode IS NOT NULL""", d=date_from)
    for c in ("label_date", "first_in_stock", "sold_on"):
        df[c] = pd.to_datetime(df[c])
    return df


def hist_daily(conn):
    """Pieces sold per day, item group and product over the five-year history (sales.hist_line), diamond groups
    only (kkj.scope): the history holds gold and silver too."""
    df = read(conn, f"""SELECT sale_date, item_class_group, item_name, sum(pcs) AS pcs, sum(item_amt) AS value
                       FROM sales.hist_line WHERE item_class_group = ANY(:g) AND {own_goods()} GROUP BY 1, 2, 3""",
              g=DIAMOND_GROUPS)
    df["sale_date"] = pd.to_datetime(df["sale_date"])
    # the exports spell some names differently by year ('GOLD' / 'Gold'): one spelling per name, the commonest
    for col in ("item_class_group", "item_name"):
        key = df[col].fillna("").str.strip().str.casefold()
        commonest = df.assign(k=key).groupby(["k", col])["pcs"].sum().reset_index() \
            .sort_values("pcs", ascending=False).drop_duplicates("k").set_index("k")[col]
        df[col] = key.map(commonest)
    return df.groupby(["sale_date", "item_class_group", "item_name"], as_index=False)[["pcs", "value"]].sum()


def festivals(conn):
    df = read(conn, "SELECT name, day, note FROM config.festival ORDER BY day")
    df["day"] = pd.to_datetime(df["day"])
    return df


def ideal_turns(conn):
    """config.ideal_turn: (level, key, ideal); no longer edited in the app (the reference turn rule is used)."""
    return read(conn, "SELECT level, key, ideal::float AS ideal, note, updated_at, updated_by FROM config.ideal_turn")


def branches(conn):
    return read(conn, "SELECT erp_branch, short_name, kind, active FROM config.branch")


def salespeople(conn):
    return read(conn, "SELECT sales_code, name, branch, kind, active FROM config.salesperson")


def stock_params(conn):
    """config.stock_param: (param, level, key, value) set in Settings -> Ideal stock by group."""
    return read(conn, "SELECT param, level, key, value, note, updated_at, updated_by FROM config.stock_param")


def ideal_overrides(conn):
    """config.ideal_stock_override: a fixed ideal for a brick group or product (level, key) at a branch or all ('*')."""
    return read(conn, """SELECT level, key, branch, pcs, reason, updated_at, updated_by
                         FROM config.ideal_stock_override""")


def _best_dates(conn, dates):
    """(erp, asof, legacy) lists of the given stock dates, each from its best source."""
    best = stock_dates(conn)
    best = best[best["snapshot_date"].isin(pd.to_datetime(pd.Series(list(dates))))]
    return tuple([d.date() for d in best.loc[best["rank"] == r, "snapshot_date"]] for r in (1, 2, 3))


def _counter_rows(columns):
    return f"""
        WITH r AS (
            SELECT {columns}, location FROM erp.stock_snapshot
            WHERE snapshot_date = ANY(:erp) AND {own_goods()} AND {in_stock()}
            UNION ALL
            SELECT {columns}, location FROM stock_hist.snapshot
            WHERE ((source = 'erp_asof' AND snapshot_date = ANY(:asof)) OR (source = 'csv_legacy' AND snapshot_date = ANY(:legacy)))
              AND {own_goods()} AND {in_stock()})
        SELECT r.* FROM r JOIN config.location l USING (location) WHERE l.kind = 'counter'"""


def counter_products(conn, dates):
    """Labels on a showroom counter (location kind 'counter') per stock date, branch, product and category."""
    erp, asof, legacy = _best_dates(conn, dates)
    df = read(conn, f"""SELECT snapshot_date, branch, item_class_group, item_name, category, count(*) AS labels
                       FROM ({_counter_rows('snapshot_date, branch, item_class_group, item_name, category')}) c
                       GROUP BY 1, 2, 3, 4, 5""",
              erp=erp, asof=asof, legacy=legacy)
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    return df


def counter_labels(conn, dates):
    """Each label on a showroom counter on the given stock dates, with the brick columns."""
    erp, asof, legacy = _best_dates(conn, dates)
    df = read(conn, _counter_rows("""snapshot_date, branch, item_class_group, purity, item_name, category, sub_category,
                                     dia_wt, gross_wt"""), erp=erp, asof=asof, legacy=legacy)
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"])
    return df.drop(columns="location")


def sale_labels(conn, date_from, date_to):
    """Sale lines as labels (+1 sold, -1 returned) per day, branch, product and category, ERP names as sold.
    Customer orders flagged so they can be left out."""
    df = read(conn, f"""SELECT sale_date, branch, item_class_group, item_name, category,
                              coalesce(order_booked, false) AS order_booked, sum(sign(pcs)) AS labels,
                              sum(coalesce(dia_wt, 0)) AS carats
                       FROM sales.v_sales_line
                       WHERE sale_date >= :a AND sale_date <= :b AND pcs <> 0 AND {own_goods()}
                       GROUP BY 1, 2, 3, 4, 5, 6""", a=date_from, b=date_to)
    df["sale_date"] = pd.to_datetime(df["sale_date"])
    return df


def gold_grams_per_piece(conn, date_from, products):
    """Median gold grams per piece sold, per quarter and product (net weight as recorded, as 18K: × purity / 75)."""
    df = read(conn, """SELECT date_trunc('quarter', sale_date)::date AS quarter, item_name,
                              percentile_cont(0.5) WITHIN GROUP (ORDER BY net_wt * coalesce(purity::numeric, 75) / 75) AS grams,
                              count(*) AS lines
                       FROM sales.v_sales_line
                       WHERE pcs > 0 AND net_wt > 0 AND sale_date >= :d AND item_name = ANY(:p)
                         AND NOT coalesce(order_booked, false)
                       GROUP BY 1, 2 ORDER BY 1, 2""", d=date_from, p=list(products))
    df["quarter"] = pd.to_datetime(df["quarter"])
    return df
