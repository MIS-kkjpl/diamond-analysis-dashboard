"""The audit's Excel workbook, one per run, under data/audit/ (results and history are also in schema audit)."""
import math
from datetime import datetime

import pandas as pd

from kkj import settings
from kkj.audit import AUDIT_VERSION
from kkj.audit import compare as cmp

AUDIT_DIR = settings.PROJECT_DIR / "data" / "audit"
FILL = {"PASS": "D9F2E3", "FAIL": "F8D7DA", "REVIEW": "FFF3CD"}
COMP_COLS = ["metric", "product", "branch", "current_stock", "dashboard", "audit", "abs_diff", "pct_diff", "tolerance",
             "unit", "status", "reason", "info"]


def _clean(df):
    """Infinite values as '∞' so Excel keeps them readable."""
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == object or pd.api.types.is_float_dtype(out[c]):
            if out[c].map(lambda v: isinstance(v, float) and math.isinf(v)).any():
                out[c] = out[c].map(lambda v: "∞" if isinstance(v, float) and math.isinf(v) else v)
    return out


def _format(ws, df):
    from openpyxl.styles import Font, PatternFill
    ws.freeze_panes = "A2"
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for i, c in enumerate(df.columns, start=1):
        width = max([len(str(c))] + [len(str(v)) for v in df[c].head(300)]) + 2
        ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(width, 8), 70)
    for name in ("status", "case_status"):
        if name in df.columns:
            col = list(df.columns).index(name) + 1
            for r in range(2, len(df) + 2):
                v = ws.cell(r, col).value
                if v in FILL:
                    ws.cell(r, col).fill = PatternFill("solid", fgColor=FILL[v])
    if len(df):
        ws.auto_filter.ref = ws.dimensions


def write(run_id, L, comp, trace, rec, monthly, edges, review, summ):
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    path = AUDIT_DIR / f"calc_audit_run{run_id}_{now:%Y%m%d_%H%M}.xlsx"
    scope = " · ".join(x for x in L.get("scope", (None, None)) if x) or "all branches and products"
    head = pd.DataFrame([
        ("Audit run", f"#{run_id}, {now:%d %b %Y %H:%M}"),
        ("Audit version", AUDIT_VERSION),
        ("Scope", scope),
        ("As of (last day with final sales and stock)", f"{L['as_of']:%d %b %Y}"),
        ("Stock date (pieces now)", f"{L['stock_date']:%d %b %Y}"),
        ("Saved ideal stock date", f"{pd.Timestamp(L['ideal']['as_of'].iloc[0]):%d %b %Y}" if len(L["ideal"]) else "–"),
        ("Saved stock turn date", f"{L['turn_as_of']:%d %b %Y}" if L["turn_as_of"] is not None else "–"),
        ("Sales read", f"{L['sales_from']:%d %b %Y} onwards (sales.v_sales_line)"),
        ("Database access", "powerbi_reader, READ ONLY transaction"),
        ("Edge cases", f"audit {int(edges['audit_ok'].sum())}/{len(edges)} match the hand-worked answers; dashboard "
                       f"{int(edges['dashboard_ok'].fillna(False).sum())}/{int(edges['dashboard_ok'].notna().sum())}"),
    ], columns=["", "value"])
    tol = pd.DataFrame([(m, t, u) for m, (t, u) in cmp.TOLERANCE.items()], columns=["metric", "tolerance (±)", "unit"])
    comp = comp.reindex(columns=COMP_COLS)
    open_items = comp[comp["status"] != "PASS"].sort_values(["status", "metric", "branch", "product"])
    sheets = [("Failed and incomplete", open_items), ("Review", review), ("Comparison", comp), ("Trace", trace),
              ("Reconciliation", rec), ("Monthly sales", monthly), ("Edge cases", edges)]
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        head.to_excel(xw, sheet_name="Summary", index=False)
        summ.to_excel(xw, sheet_name="Summary", index=False, startrow=len(head) + 2)
        tol.to_excel(xw, sheet_name="Summary", index=False, startrow=len(head) + len(summ) + 5)
        ws = xw.sheets["Summary"]
        ws.column_dimensions["A"].width = 44
        ws.column_dimensions["B"].width = 40
        for name, df in sheets:
            df = _clean(df)
            df.to_excel(xw, sheet_name=name, index=False)
            _format(xw.sheets[name], df)
    return path
