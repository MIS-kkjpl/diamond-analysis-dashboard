"""
Independent calculation audit: re-derives what the dashboard shows from the raw tables, with its own SQL and its own
arithmetic, and compares the two (PASS / FAIL / REVIEW).

Independence rule (enforced by tests/test_calc_audit.py): no module in this package imports the app's calculation
code (kkj.metrics, kkj.brain, kkj.db.queries, kkj.scope, kkj.web), except dashboard_side.py, whose only job is to
capture the values the dashboard shows.

  extract.py         read-only SQL against the source tables (stock, sales, settings, saved ideal stock and turn)
  recalc.py          the metrics, recalculated from those rows
  dashboard_side.py  the dashboard's own figures (the Stock movement page's data path; brain tables as saved)
  compare.py         tolerances and PASS / FAIL / REVIEW
  edge.py            made-up cases with hand-worked answers, run through both sides
  report.py          the Excel workbook per run (data/audit/)
  store.py           history in schema audit (sql/audit.sql): runs, results, working; read by the Audit pages
  run.py             execute() (the Audit page's Run button) and python -m kkj.audit [--branch] [--product]
"""

AUDIT_VERSION = "1.0"          # raise when the audit's rules or arithmetic change (recorded on every run)
