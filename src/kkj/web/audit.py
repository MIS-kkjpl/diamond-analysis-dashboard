"""Audit section: the independent calculation audit (kkj.audit) — overview, run, results, product working, history.

Runs start in a background thread in this process; progress is read back from audit.run. The audit reads production
data read-only (powerbi_reader) and writes only to schema audit."""
import math
import threading
from datetime import datetime, timedelta

import pandas as pd
from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from kkj.audit import compare as cmp
from kkj.audit import report, store
from kkj.web.common import render, who

router = APIRouter()
_LOCK = threading.Lock()
STALE = timedelta(minutes=20)          # a 'running' row older than this was cut off (server restart)
RESULT_LIMIT = 500
STATUSES = ("FAIL", "REVIEW", "PASS")


def _running():
    """The run in progress (dict) or None."""
    r = store.runs(5)
    r = r[r["status"] == "running"]
    if r.empty:
        return None
    row = r.iloc[0].to_dict()
    if datetime.now() - pd.Timestamp(row["started"]).to_pydatetime() > STALE:
        return None
    return row


def _start(branch, product, by):
    from kkj.audit.run import execute

    def go():
        try:
            execute(branch or None, product or None, by=by)
        except Exception:
            pass                                   # recorded on the run row by execute()
        finally:
            _LOCK.release()
    threading.Thread(target=go, daemon=True).start()


def _fmt(v, unit=""):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "–"
    if isinstance(v, float) and math.isinf(v):
        return "no sale"
    if unit in ("pcs",) and float(v).is_integer():
        return f"{v:,.0f}"
    return f"{v:,.4g}" if abs(v) < 1000 else f"{v:,.0f}"


def _rows(df):
    return [{**r, "dashboard_t": _fmt(r["dashboard"], r["unit"]), "audit_t": _fmt(r["audit"], r["unit"]),
             "diff_t": _fmt(r["abs_diff"]), "pct_t": "–" if r["pct_diff"] is None or pd.isna(r["pct_diff"]) or math.isinf(r["pct_diff"])
             else f"{r['pct_diff']:.2%}", "stock_t": _fmt(r["current_stock"], "pcs")}
            for r in df.to_dict("records")]


def _options(run_id):
    o = store.read("""SELECT DISTINCT branch FROM audit.result WHERE run_id = :r AND branch <> 'Company'
                      UNION SELECT erp_branch FROM config.branch ORDER BY 1""", r=run_id or 0)["branch"].tolist()
    p = store.read("""SELECT DISTINCT product FROM audit.result WHERE run_id = :r AND metric <> 'Stock turn (weighted, brick group)'
                      ORDER BY 1""", r=run_id or 0)["product"].tolist()
    return o, p


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, status: str = "", metric: str = "", branch: str = "", product: str = "", run: int = 0):
    run_id = run or store.latest_done()
    info = store.run(run_id) if run_id else None
    res = store.results(run_id, status if status in STATUSES else None, metric or None, branch or None, product or None)\
        if run_id else pd.DataFrame()
    branches, products = _options(run_id)
    return render(request, "audit.html", "audit", info=info, running=_running(), rows=_rows(res.head(RESULT_LIMIT)),
                  total=len(res), limit=RESULT_LIMIT, metrics=cmp.METRICS, branches=branches, products=products,
                  f={"status": status, "metric": metric, "branch": branch, "product": product}, statuses=STATUSES,
                  summary=(info or {}).get("summary") or [])


@router.post("/audit/run")
def audit_run(request: Request, branch: str = Form(""), product: str = Form("")):
    if _running() is None and _LOCK.acquire(blocking=False):
        _start(branch.strip(), product.strip(), who(request) or "web")
    return RedirectResponse("/audit", status_code=303)


@router.get("/audit/progress", response_class=HTMLResponse)
def audit_progress(request: Request):
    """While a run is going: its step (polled). When it ends: tell the page to reload."""
    r = _running()
    if r is None:
        return Response("", headers={"HX-Refresh": "true"})
    return render(request, "_audit_progress.html", "audit", running=r)


@router.get("/audit/product", response_class=HTMLResponse)
def audit_product(request: Request, branch: str, product: str, run: int = 0):
    run_id = run or store.latest_done()
    if not run_id:
        return RedirectResponse("/audit", status_code=303)
    res = store.results(run_id, branch=branch)
    res = res[res["product"] == product]
    steps = store.trace(run_id, branch, product)
    by_metric = {}
    for r in steps.to_dict("records"):
        r["value_t"] = _fmt(r["value"])
        by_metric.setdefault(r["metric"], []).append(r)
    return render(request, "audit_product.html", "audit", info=store.run(run_id), branch=branch, product=product,
                  rows=_rows(res), trace=by_metric)


@router.get("/audit/history", response_class=HTMLResponse)
def audit_history(request: Request, a: int = 0, b: int = 0):
    runs = store.runs(100)
    done = runs[runs["status"] == "done"]["run_id"].tolist()
    a = a or (done[0] if done else 0)
    b = b or (done[1] if len(done) > 1 else 0)
    diff = store.compare(a, b) if a and b and a != b else None
    if diff is not None:
        diff["audit_before"] = diff["audit_before"].map(_fmt)
        diff["audit_now"] = diff["audit_now"].map(_fmt)
        diff["dashboard_now"] = diff["dashboard_now"].map(_fmt)
    return render(request, "audit_history.html", "audit", runs=runs.to_dict("records"), done=done, a=a, b=b,
                  diff=None if diff is None else diff.head(RESULT_LIMIT).to_dict("records"),
                  diff_total=0 if diff is None else len(diff), limit=RESULT_LIMIT)


@router.get("/audit/{run_id}.xlsx")
def audit_workbook(run_id: int):
    r = store.run(run_id)
    if not r or not r.get("workbook"):
        return Response("No workbook for this run", status_code=404)
    path = (report.AUDIT_DIR / r["workbook"]).resolve()
    if report.AUDIT_DIR.resolve() not in path.parents or not path.exists():
        return Response("Workbook not found", status_code=404)
    return FileResponse(path, filename=path.name,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
