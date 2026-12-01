"""
What the dashboard shows. The ONLY audit module allowed to call the app's code, and it does nothing but collect the
figures as the pages produce them:

  Stock movement page   kkj.web.movement.movement_data (the page's own loader) + kkj.metrics.movement.movement_table,
                        exactly as the route calls them with no branch or product filter
  Ideal stock           brain.ideal_stock as saved by the nightly run (the pages read it from there), and the
                        product status as kkj.metrics.ideal_stock.by_product makes it for the Ideal stock page
  Stock turn page       brain.brick_turn, brick-group rows, as saved
"""
import numpy as np
import pandas as pd

from kkj.db import queries as q
from kkj.metrics import ideal_stock as ist
from kkj.metrics import movement as mv
from kkj.web.movement import movement_data

KEYS = ["branch", "item_name"]


def movement(conn):
    """(table per branch × product, the loader's dict). Columns as the page has them before formatting."""
    d = movement_data(conn)
    if d is None:
        return None, None
    now = d["stock"][d["stock"]["snapshot_date"] == d["stock_date"]]
    held = mv.held_average(d["stock"], d["grid"], KEYS)
    t = mv.movement_table(now, d["sales"], held, mv.product_params(d["ideal"], d["rules"]), d["rules"], d["as_of"],
                          KEYS, d["showrooms"])
    t["turn"] = np.where(t["avg_held"] > 0, t["sold_12m"] / t["avg_held"].where(t["avg_held"] > 0),
                         np.where(t["sold_12m"] > 0, np.inf, np.nan))
    p = mv.defaults_for_missing(mv.product_params(d["ideal"], d["rules"]), t.index, d["rules"])
    t["cover_days"] = p["cover_days"]
    # safety stock is not on the page: derived from the page's reorder point and weighted demand (approved definition)
    t["safety"] = t["reorder_point"] - t["wd"] / mv.DAYS_PER_MONTH * t["cover_days"]
    return t, d


def ideal_products(conn, rules):
    """Per (scope, item_name): ideal and status as the Ideal stock page sums them, and excess (held − ideal when the
    status is 'reduce')."""
    rows = q.read(conn, """SELECT * FROM brain.ideal_stock
                           WHERE as_of = (SELECT max(as_of) FROM brain.ideal_stock) AND scope <> 'Company'""")
    if rows.empty:
        return pd.DataFrame()
    rows["item_name"] = rows["item_name"].fillna("")
    p = ist.by_product(rows, rules, keys=("scope", "item_name"))
    p["excess"] = np.where(p["status"] == "reduce", p["current_pcs"] - p["ideal_pcs"], 0.0)
    return p.rename(columns={"scope": "branch"}).set_index(KEYS)


def edge_values(case):
    """The app's own functions on one made-up case (kkj.audit.edge): WD, days of stock, holding days, reorder point."""
    w = mv.wd_weights(case["rules"])
    wd = float(mv.weighted_demand([case["s3"]], [case["s6"]], [case["s12"]], w)[0])
    return {"wd": wd,
            "days_of_stock": float(mv.days_of_stock([case["pcs"]], [wd])[0]),
            "holding_days": float(mv.holding_days([case["avg_held"]], [case["s12"]])[0]),
            "reorder_point": float(mv.reorder_point([wd], [case["cover_days"]], [case["dispersion"]],
                                                    [case["service_pct"]])[0])}
