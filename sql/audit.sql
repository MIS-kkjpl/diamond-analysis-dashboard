-- Schema audit: the independent calculation audit's runs, results and working (kkj.audit).
-- Run by kkj.db.setup as a superuser connected to kkj_erp_stock. Safe to re-run.
-- The audit READS production data as powerbi_reader (read-only transaction) and WRITES only here, as dashboard_app.
-- No other schema is changed by the audit.

CREATE SCHEMA IF NOT EXISTS audit AUTHORIZATION erp_etl;
SET ROLE erp_etl;

-- One row per audit run.
CREATE TABLE IF NOT EXISTS audit.run (
    run_id         serial PRIMARY KEY,
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    status         text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    step           text,                          -- progress while running
    started_by     text,
    scope_branch   text,                          -- NULL = all branches
    scope_product  text,                          -- NULL = all products
    audit_version  text NOT NULL,                 -- kkj.audit.AUDIT_VERSION
    code_commit    text,                          -- git commit the run came from
    as_of          date,                          -- last day with final sales and stock
    stock_date     date,
    ideal_as_of    date,                          -- saved ideal stock audited
    turn_as_of     date,                          -- saved stock turn audited
    products       int,                           -- product × branch rows audited
    pass_n         int, fail_n int, review_n int, rows_n int,
    summary        jsonb,                         -- counts per metric
    review_items   jsonb,                         -- assumptions, settings not stored, data gaps
    reconciliation jsonb,                         -- snapshot and monthly-sales checks: counts by status
    edge_cases     jsonb,
    workbook       text,                          -- Excel file under data/audit/
    error          text
);

-- One row per compared value.
CREATE TABLE IF NOT EXISTS audit.result (
    run_id         int NOT NULL REFERENCES audit.run (run_id) ON DELETE CASCADE,
    metric         text NOT NULL,
    branch         text NOT NULL,
    product        text NOT NULL,                 -- product, or the brick group for the weighted turn
    current_stock  double precision,
    dashboard      double precision,              -- 'Infinity' = no sale (stock, no demand)
    audit          double precision,
    abs_diff       double precision,
    pct_diff       double precision,
    tolerance      double precision,
    unit           text,
    status         text NOT NULL CHECK (status IN ('PASS', 'FAIL', 'REVIEW')),
    reason         text,
    info           text,
    PRIMARY KEY (run_id, metric, branch, product)
);
CREATE INDEX IF NOT EXISTS result_status ON audit.result (run_id, status);

-- The working behind each result: inputs, sources, date ranges, formulas, intermediate values.
CREATE TABLE IF NOT EXISTS audit.trace (
    run_id         int NOT NULL REFERENCES audit.run (run_id) ON DELETE CASCADE,
    branch         text NOT NULL,
    product        text NOT NULL,
    seq            int NOT NULL,
    metric         text NOT NULL,
    step           text,
    formula        text,
    value          double precision,
    source         text,
    date_range     text,
    PRIMARY KEY (run_id, branch, product, seq)
);

GRANT USAGE ON SCHEMA audit TO powerbi_reader, dashboard_app;
GRANT SELECT ON ALL TABLES IN SCHEMA audit TO powerbi_reader, dashboard_app;
GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA audit TO dashboard_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA audit TO dashboard_app;
ALTER DEFAULT PRIVILEGES FOR ROLE erp_etl IN SCHEMA audit GRANT SELECT ON TABLES TO powerbi_reader, dashboard_app;

RESET ROLE;
