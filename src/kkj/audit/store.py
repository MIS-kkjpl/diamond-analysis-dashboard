"""Audit history in schema audit (sql/audit.sql): runs, results, trace. Written as dashboard_app, which may write
only there and in config/brain; production stock and sales are never written."""
import json
import math
import subprocess

import pandas as pd
from sqlalchemy import text

from kkj import settings


def engine():
    return settings.app_engine()


def code_commit():
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=settings.PROJECT_DIR, capture_output=True,
                             text=True, timeout=5)
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src/kkj/audit"], cwd=settings.PROJECT_DIR,
                               capture_output=True, text=True, timeout=5).stdout.strip()
        return out.stdout.strip() + ("+changes" if dirty else "") if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def start(version, branch=None, product=None, by=None):
    with engine().begin() as c:
        return c.execute(text("""INSERT INTO audit.run (audit_version, code_commit, scope_branch, scope_product, started_by, step)
                                 VALUES (:v, :c, :b, :p, :by, 'starting') RETURNING run_id"""),
                         {"v": version, "c": code_commit(), "b": branch or None, "p": product or None, "by": by}).scalar()


def step(run_id, msg):
    with engine().begin() as c:
        c.execute(text("UPDATE audit.run SET step = :s WHERE run_id = :r"), {"s": msg, "r": run_id})


def fail(run_id, err):
    with engine().begin() as c:
        c.execute(text("""UPDATE audit.run SET status = 'failed', finished_at = now(), error = :e, step = 'failed'
                          WHERE run_id = :r"""), {"e": str(err)[:2000], "r": run_id})


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def finish(run_id, L, comp, trace, summary, review, rec, monthly, edges, workbook):
    """Results and trace in one transaction, then the run marked done."""
    res = [{"run_id": run_id, "metric": r["metric"], "branch": str(r["branch"]), "product": str(r["product"]),
            "current_stock": _num(r.get("current_stock")), "dashboard": _num(r["dashboard"]), "audit": _num(r["audit"]),
            "abs_diff": _num(r["abs_diff"]), "pct_diff": _num(r["pct_diff"]), "tolerance": _num(r["tolerance"]),
            "unit": r["unit"], "status": r["status"], "reason": r["reason"] or None, "info": r.get("info") or None}
           for r in comp.to_dict("records")]
    tr = [{"run_id": run_id, "branch": str(r["branch"]), "product": str(r["product"]), "seq": i, "metric": r["metric"],
           "step": r["step"], "formula": r["formula"], "value": _num(r["value"]), "source": r["source"] or None,
           "date_range": r["date_range"] or None}
          for i, r in enumerate(trace.to_dict("records"))]
    tot = summary[summary["metric"] == "All metrics"].iloc[0]
    products = comp.loc[comp["metric"] == "Current stock (pcs)", ["branch", "product"]].drop_duplicates().shape[0]
    d = lambda x: None if x is None or pd.isna(x) else pd.Timestamp(x).date()
    with engine().begin() as c:
        c.execute(text("DELETE FROM audit.result WHERE run_id = :r"), {"r": run_id})
        c.execute(text("DELETE FROM audit.trace WHERE run_id = :r"), {"r": run_id})
        if res:
            c.execute(text("""INSERT INTO audit.result VALUES (:run_id, :metric, :branch, :product, :current_stock,
                              :dashboard, :audit, :abs_diff, :pct_diff, :tolerance, :unit, :status, :reason, :info)
                              ON CONFLICT DO NOTHING"""), res)
        if tr:
            c.execute(text("""INSERT INTO audit.trace VALUES (:run_id, :branch, :product, :seq, :metric, :step, :formula,
                              :value, :source, :date_range)"""), tr)
        c.execute(text("""
            UPDATE audit.run SET status = 'done', finished_at = now(), step = 'done', as_of = :as_of, stock_date = :sd,
                   ideal_as_of = :ia, turn_as_of = :ta, products = :pr, pass_n = :p, fail_n = :f, review_n = :rv,
                   rows_n = :n, summary = CAST(:s AS jsonb), review_items = CAST(:ri AS jsonb),
                   reconciliation = CAST(:rc AS jsonb), edge_cases = CAST(:ec AS jsonb), workbook = :wb
            WHERE run_id = :r"""), {
            "r": run_id, "as_of": d(L["as_of"]), "sd": d(L["stock_date"]),
            "ia": d(L["ideal"]["as_of"].iloc[0]) if len(L["ideal"]) else None, "ta": d(L["turn_as_of"]),
            "pr": int(products), "p": int(tot["PASS"]), "f": int(tot["FAIL"]), "rv": int(tot["REVIEW"]), "n": int(tot["rows"]),
            "s": json.dumps(summary.to_dict("records"), default=int),
            "ri": json.dumps(review.to_dict("records"), default=str),
            "rc": json.dumps({"snapshots_and_months": rec["status"].value_counts().to_dict(),
                              "monthly_product_branch": monthly["status"].value_counts().to_dict()}, default=int),
            "ec": json.dumps({"rows": len(edges), "audit_ok": int(edges["audit_ok"].sum()),
                              "dashboard_ok": int(edges["dashboard_ok"].fillna(False).sum())}),
            "wb": workbook})


# ── reading (web pages) ───────────────────────────────────────────────────────
def read(sql, **p):
    with settings.reader_engine().connect() as c:
        return pd.read_sql(text(sql), c, params=p)


def runs(limit=50):
    return read("""SELECT run_id, started_at AT TIME ZONE 'Asia/Kolkata' AS started,
                          finished_at AT TIME ZONE 'Asia/Kolkata' AS finished, status, step, started_by, scope_branch,
                          scope_product, audit_version, code_commit, as_of, stock_date, products, pass_n, fail_n,
                          review_n, rows_n, workbook, error
                   FROM audit.run ORDER BY run_id DESC LIMIT :n""", n=limit)


def run(run_id):
    df = read("""SELECT *, started_at AT TIME ZONE 'Asia/Kolkata' AS started,
                        finished_at AT TIME ZONE 'Asia/Kolkata' AS finished FROM audit.run WHERE run_id = :r""", r=run_id)
    return None if df.empty else df.iloc[0].to_dict()


def latest_done():
    df = read("SELECT run_id FROM audit.run WHERE status = 'done' ORDER BY run_id DESC LIMIT 1")
    return None if df.empty else int(df["run_id"].iloc[0])


def results(run_id, status=None, metric=None, branch=None, product=None, limit=None):
    where, p = ["run_id = :r"], {"r": run_id}
    for col, val in (("status", status), ("metric", metric), ("branch", branch)):
        if val:
            where.append(f"{col} = :{col}")
            p[col] = val
    if product:
        where.append("product ILIKE :product")
        p["product"] = f"%{product}%"
    lim = f" LIMIT {int(limit)}" if limit else ""
    return read(f"""SELECT * FROM audit.result WHERE {' AND '.join(where)}
                    ORDER BY CASE status WHEN 'FAIL' THEN 0 WHEN 'REVIEW' THEN 1 ELSE 2 END, metric, branch, product{lim}""",
                **p)


def trace(run_id, branch, product):
    return read("""SELECT metric, step, formula, value, source, date_range FROM audit.trace
                   WHERE run_id = :r AND branch = :b AND product = :p ORDER BY seq""", r=run_id, b=branch, p=product)


def compare(new_id, old_id):
    """Results whose status changed between two runs (and rows only in one of them)."""
    return read("""SELECT coalesce(n.metric, o.metric) AS metric, coalesce(n.branch, o.branch) AS branch,
                          coalesce(n.product, o.product) AS product, o.status AS before, n.status AS now,
                          o.audit AS audit_before, n.audit AS audit_now, n.dashboard AS dashboard_now, n.reason
                   FROM (SELECT * FROM audit.result WHERE run_id = :n) n
                   FULL JOIN (SELECT * FROM audit.result WHERE run_id = :o) o USING (metric, branch, product)
                   WHERE n.status IS DISTINCT FROM o.status
                   ORDER BY CASE n.status WHEN 'FAIL' THEN 0 WHEN 'REVIEW' THEN 1 ELSE 2 END, 1, 2, 3""", n=new_id, o=old_id)
