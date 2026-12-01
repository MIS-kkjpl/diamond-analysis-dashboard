"""
Item forecast for the Forecast page (kkj.metrics.item_forecast), saved per stock date in brain.item_forecast*.

Runs at the end of every refresh (kkj.brain.run), in its own transaction: a failure is logged and never fails the
refresh, since nothing else depends on it. Manual run:

    python -m kkj.brain.item_forecast
"""
import argparse
import logging
import threading

import numpy as np
import pandas as pd
from sqlalchemy import Integer, Text, text
from sqlalchemy.dialects.postgresql import ARRAY

from kkj import rules as rules_mod
from kkj import settings
from kkj.metrics import item_forecast as ifc

log = logging.getLogger(__name__)
TABLES = ["item_forecast", "item_forecast_month", "item_forecast_split", "item_forecast_test", "item_forecast_other"]


def compute(conn, rules):
    sold, held, festivals = ifc.inputs(conn, rules)
    out = ifc.run(sold, held, festivals, rules)
    out["as_of"] = pd.Timestamp(held["snapshot_date"].iloc[0]).date() if len(held) else None
    return out


def _period_date(s):
    return s.map(lambda p: p.start_time.date())


def frames(out, run_id=None):
    """The result as the rows of each table."""
    as_of = out["as_of"]
    last = out["last_month"].start_time.date()
    items = out["items"].assign(as_of=as_of, run_id=run_id, last_month=last)
    months = out["months"].assign(as_of=as_of, month=lambda d: _period_date(d["month"]))
    split = out["split"].assign(as_of=as_of)
    tests = out["tests"][["item", "method", "origin", "forecast", "actual"]].assign(
        as_of=as_of, origin=lambda d: _period_date(d["origin"]))
    others = out["others"].rename_axis("item_name").reset_index()[["item_name", "sold_12m", "stock_pcs",
                                                                     "stock_value"]].assign(as_of=as_of)
    return dict(zip(TABLES, [items, months, split, tests, others]))


def save(conn, out, run_id=None):
    """Replace this stock date's rows."""
    for t in TABLES:
        conn.execute(text(f"DELETE FROM brain.{t} WHERE as_of = :a"), {"a": out["as_of"]})
    types = {"members": ARRAY(Text), "run_id": Integer}
    for t, df in frames(out, run_id).items():
        if len(df):
            df.replace([np.inf, -np.inf], np.nan).to_sql(t, conn, schema="brain", if_exists="append", index=False,
                                                          method="multi", chunksize=1000,
                                                          dtype={k: v for k, v in types.items() if k in df})


def refresh(run_id=None):
    """Compute and save; returns (stock date, number of items forecast)."""
    with settings.app_engine().begin() as conn:
        out = compute(conn, rules_mod.load(conn))
        if out["as_of"] is None:
            return None, 0
        save(conn, out, run_id)
    return out["as_of"], len(out["items"])


def refresh_quietly(run_id=None):
    try:
        as_of, n = refresh(run_id)
        log.info("Item forecast: %s items for %s", n, as_of)
    except Exception as e:                       # display only: never fails the refresh
        log.warning("Item forecast could not run: %s: %s", type(e).__name__, e)


_RUNNING = threading.Lock()


def recalculate_in_background():
    """Recompute after a settings change, in a background thread (about a minute). Returns a short message."""
    if not _RUNNING.acquire(blocking=False):
        return " · the forecast is already being recalculated"

    def go():
        try:
            refresh_quietly()
        finally:
            _RUNNING.release()
    threading.Thread(target=go, daemon=True).start()
    return " · the forecast is being recalculated, about a minute"


def main(argv=None):
    argparse.ArgumentParser(description="Compute and save the item forecast.").parse_args(argv)
    as_of, n = refresh()
    print(f"Item forecast: {n} items saved for stock date {as_of}")


if __name__ == "__main__":
    main()
