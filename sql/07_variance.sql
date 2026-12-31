-- Variance views and planning checks. Any 'fail' aborts the run.
--
-- Sign conventions
--   variance_usd_m   actual - baseline, for every line
--   variance_pct     variance / |baseline|, only where the baseline is not zero
--   direction        favourable = higher revenue, profit or cash flow; lower cost or capital expenditure
--   bridge amounts   positive raises operating income, negative lowers it

-- A project-defined management review threshold, not accounting materiality.
CREATE TABLE plan.review_threshold (
    pct        numeric NOT NULL,
    usd_m      numeric NOT NULL,
    definition text NOT NULL
);
INSERT INTO plan.review_threshold VALUES (0.05, 25,
    'Project-defined management review threshold: above 5% AND above $25M. Not accounting materiality; smaller variances stay visible');

CREATE VIEW mart.budget_vs_actual AS
SELECT b.fiscal_year, b.period_type, b.metric_code, v.label, v.cutoff_date, v.data_role,
       b.value_usd_m AS baseline_usd_m, a.value_usd_m AS actual_usd_m,
       a.source_status AS actual_source_status, a.audit_status AS actual_audit_status,
       d.variance_usd_m, s.variance_status,
       CASE s.variance_status WHEN 'measured' THEN d.variance_usd_m / abs(b.value_usd_m) END AS variance_pct,
       CASE WHEN d.variance_usd_m IS NULL THEN NULL
            WHEN d.variance_usd_m = 0 THEN 'none'
            WHEN (d.variance_usd_m > 0) = (b.metric_code IN ('revenue','gross_profit','operating_income','operating_cash_flow'))
            THEN 'favourable' ELSE 'unfavourable' END AS direction,
       CASE WHEN s.variance_status = 'unplanned_item' THEN 'unplanned_item'
            WHEN s.variance_status = 'measured' THEN
                CASE WHEN abs(d.variance_usd_m) > t.usd_m AND abs(d.variance_usd_m / b.value_usd_m) > t.pct
                     THEN 'review' ELSE 'below_threshold' END
            ELSE 'not_assessed' END AS review_flag,
       b.low_confidence
FROM plan.baseline_line b
JOIN plan.baseline_version v USING (fiscal_year)
CROSS JOIN plan.review_threshold t
LEFT JOIN core.financial_fact a USING (fiscal_year, period_type, metric_code)
CROSS JOIN LATERAL (SELECT a.value_usd_m - b.value_usd_m AS variance_usd_m) d
CROSS JOIN LATERAL (SELECT CASE
    WHEN a.value_usd_m IS NULL THEN 'actual_not_reported'   -- no variance is calculated
    WHEN b.value_usd_m <> 0 THEN 'measured'
    WHEN a.value_usd_m <> 0 THEN 'unplanned_item'           -- dollars only: a percentage of zero is undefined
    ELSE 'zero_both' END AS variance_status) s;

-- Baseline operating income to actual. With r = baseline cost / baseline revenue for each variable line:
--   revenue volume  (actual revenue - baseline revenue) x (1 - sum of r)
--   cost rate       r x actual revenue - actual cost, for each variable line
--   fixed lines     baseline cost - actual cost
-- These sum algebraically to actual less baseline operating income, so there is no residual step.
CREATE VIEW mart.operating_income_bridge AS
WITH w AS (
    SELECT fiscal_year, period_type, label, data_role,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'revenue') AS rb, max(actual_usd_m) FILTER (WHERE metric_code = 'revenue') AS ra,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'cost_of_revenue') AS cb, max(actual_usd_m) FILTER (WHERE metric_code = 'cost_of_revenue') AS ca,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'research_development') AS rdb, max(actual_usd_m) FILTER (WHERE metric_code = 'research_development') AS rda,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'sales_marketing') AS smb, max(actual_usd_m) FILTER (WHERE metric_code = 'sales_marketing') AS sma,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'general_administrative') AS gab, max(actual_usd_m) FILTER (WHERE metric_code = 'general_administrative') AS gaa,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'opex_amortization') AS amb, max(actual_usd_m) FILTER (WHERE metric_code = 'opex_amortization') AS ama,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'acquisition_termination_fee') AS fb, max(actual_usd_m) FILTER (WHERE metric_code = 'acquisition_termination_fee') AS fa,
           max(baseline_usd_m) FILTER (WHERE metric_code = 'operating_income') AS oib, max(actual_usd_m) FILTER (WHERE metric_code = 'operating_income') AS oia
    FROM mart.budget_vs_actual GROUP BY fiscal_year, period_type, label, data_role
)
SELECT w.fiscal_year, w.period_type, w.label, w.data_role, s.step_order, s.step, s.step_type, s.amount_usd_m
FROM w
CROSS JOIN LATERAL (VALUES
    (1, 'Baseline operating income', 'baseline', oib),
    (2, 'Revenue volume', 'effect', (ra - rb) * (1 - (cb + rdb + smb + gab) / rb)),
    (3, 'Cost of revenue rate', 'effect', cb / rb * ra - ca),
    (4, 'Research and development rate', 'effect', rdb / rb * ra - rda),
    (5, 'Sales and marketing rate', 'effect', smb / rb * ra - sma),
    (6, 'General and administrative rate', 'effect', gab / rb * ra - gaa),
    (7, 'Amortization', 'effect', amb - ama),
    -- Where Adobe files no such line there is no fee, so the step is explicitly zero.
    (8, 'Acquisition termination fee (unplanned)', 'effect', fb - CASE WHEN fa IS NULL THEN 0 ELSE fa END),
    (9, 'Actual operating income', 'actual', oia)
) s (step_order, step, step_type, amount_usd_m);

CREATE VIEW mart.guidance_comparison AS
SELECT g.fiscal_year, g.metric_code, g.issued_date, v.cutoff_date AS baseline_cutoff_date,
       g.low_usd_m AS adobe_target_low, g.high_usd_m AS adobe_target_high, b.baseline_usd_m, b.actual_usd_m, b.actual_audit_status,
       CASE WHEN b.actual_usd_m < g.low_usd_m THEN 'below' WHEN b.actual_usd_m > g.high_usd_m THEN 'above' ELSE 'within' END AS actual_vs_target,
       b.baseline_usd_m / ((g.low_usd_m + g.high_usd_m) / 2) - 1 AS baseline_vs_target_midpoint,
       g.accession, g.source_url
FROM plan.external_guidance g
JOIN plan.baseline_version v USING (fiscal_year)
JOIN mart.budget_vs_actual b ON b.fiscal_year = g.fiscal_year AND b.metric_code = g.metric_code AND b.period_type = 'FY';

-- Checks -------------------------------------------------------------------------------------------------
-- Kept apart from core.dq_result so the data foundation's results are independent of planning.
CREATE TABLE plan.dq_result (
    check_name text NOT NULL,
    subject    text NOT NULL,
    expected   numeric,
    actual     numeric,
    status     text NOT NULL CHECK (status IN ('pass','fail')),
    PRIMARY KEY (check_name, subject)
);

-- No hindsight, tested against filing dates in raw rather than trusting the selection function.
INSERT INTO plan.dq_result
SELECT 'inputs_filed_by_cutoff', format('FY%s', v.fiscal_year), 0, count(*) FILTER (WHERE fl.filing_date > v.cutoff_date OR r.period_end > v.cutoff_date),
       CASE WHEN count(fl.accession) = count(*) AND count(*) FILTER (WHERE fl.filing_date > v.cutoff_date OR r.period_end > v.cutoff_date) = 0
            THEN 'pass' ELSE 'fail' END
FROM plan.baseline_version v
JOIN plan.baseline_input i ON i.budget_year = v.fiscal_year
CROSS JOIN LATERAL (VALUES (i.fact_id_1), (i.fact_id_2)) x (fact_id)
LEFT JOIN raw.reported_fact r ON r.fact_id = x.fact_id
LEFT JOIN raw.filing fl ON fl.accession = r.accession
WHERE x.fact_id IS NOT NULL GROUP BY v.fiscal_year;

INSERT INTO plan.dq_result
SELECT 'input_lineage', format('FY%s', i.budget_year), 0,
       count(*) FILTER (WHERE i.value_usd_m IS DISTINCT FROM (a.value * a.scale + coalesce(i.weight_2 * b.value * b.scale, 0)) / 1000000),
       CASE WHEN count(*) FILTER (WHERE i.value_usd_m IS DISTINCT FROM (a.value * a.scale + coalesce(i.weight_2 * b.value * b.scale, 0)) / 1000000) = 0
            THEN 'pass' ELSE 'fail' END
FROM plan.baseline_input i
LEFT JOIN raw.reported_fact a ON a.fact_id = i.fact_id_1
LEFT JOIN raw.reported_fact b ON b.fact_id = i.fact_id_2
GROUP BY i.budget_year;

-- Expense shares rest on four consecutive quarters for all seven metrics.
INSERT INTO plan.dq_result
SELECT 'latest_four_quarters_consecutive', format('FY%s', budget_year), 28, count(*),
       CASE WHEN count(*) = 28 AND count(DISTINCT (fiscal_year, period_type)) = 4
             AND max(fiscal_year * 4 + right(period_type, 1)::integer) - min(fiscal_year * 4 + right(period_type, 1)::integer) = 3
            THEN 'pass' ELSE 'fail' END
FROM plan.baseline_input WHERE input_role = 'latest_four_quarters' GROUP BY budget_year;

INSERT INTO plan.dq_result
SELECT 'baseline_complete', format('FY%s', v.fiscal_year), 84, count(b.metric_code), CASE WHEN count(b.metric_code) = 84 THEN 'pass' ELSE 'fail' END
FROM plan.baseline_version v LEFT JOIN plan.baseline_line b USING (fiscal_year) GROUP BY v.fiscal_year;

INSERT INTO plan.dq_result
SELECT c.check_name, format('FY%s %s', w.fiscal_year, w.period_type), c.expected, c.actual,
       CASE WHEN abs(c.expected - c.actual) <= 0.01 THEN 'pass' ELSE 'fail' END
FROM (
    SELECT fiscal_year, period_type,
           max(value_usd_m) FILTER (WHERE metric_code = 'revenue') AS revenue, max(value_usd_m) FILTER (WHERE metric_code = 'cost_of_revenue') AS cogs,
           max(value_usd_m) FILTER (WHERE metric_code = 'gross_profit') AS gp, max(value_usd_m) FILTER (WHERE metric_code = 'total_operating_expenses') AS opex,
           max(value_usd_m) FILTER (WHERE metric_code = 'operating_income') AS oi,
           sum(value_usd_m) FILTER (WHERE metric_code IN ('research_development','sales_marketing','general_administrative','opex_amortization','acquisition_termination_fee')) AS parts
    FROM plan.baseline_line GROUP BY fiscal_year, period_type
) w
CROSS JOIN LATERAL (VALUES ('baseline_gross_profit', gp, revenue - cogs), ('baseline_operating_expenses', opex, parts),
                           ('baseline_operating_income', oi, gp - opex)) c (check_name, expected, actual);

INSERT INTO plan.dq_result
SELECT 'baseline_quarters_to_year', format('FY%s %s', fiscal_year, metric_code), max(value_usd_m) FILTER (WHERE period_type = 'FY'), sum(value_usd_m) FILTER (WHERE period_type LIKE 'Q_'),
       CASE WHEN abs(max(value_usd_m) FILTER (WHERE period_type = 'FY') - sum(value_usd_m) FILTER (WHERE period_type LIKE 'Q_')) <= 0.01 THEN 'pass' ELSE 'fail' END
FROM plan.baseline_line GROUP BY fiscal_year, metric_code;

-- Baseline plus all effects must equal reported operating income. A missing step fails.
INSERT INTO plan.dq_result
SELECT 'bridge_closes', format('FY%s %s', fiscal_year, period_type),
       max(amount_usd_m) FILTER (WHERE step_type = 'actual'), sum(amount_usd_m) FILTER (WHERE step_type <> 'actual'),
       CASE WHEN count(amount_usd_m) = 9
             AND abs(max(amount_usd_m) FILTER (WHERE step_type = 'actual') - sum(amount_usd_m) FILTER (WHERE step_type <> 'actual')) <= 0.01
            THEN 'pass' ELSE 'fail' END
FROM mart.operating_income_bridge GROUP BY fiscal_year, period_type;

INSERT INTO plan.dq_result
SELECT 'no_variance_suppressed', 'rows in budget_vs_actual', (SELECT count(*) FROM plan.baseline_line), count(*),
       CASE WHEN count(*) = (SELECT count(*) FROM plan.baseline_line) THEN 'pass' ELSE 'fail' END
FROM mart.budget_vs_actual;

INSERT INTO plan.dq_result
SELECT 'guidance_issued_after_cutoff', format('FY%s', v.fiscal_year), 1, count(g.fiscal_year),
       CASE WHEN count(g.fiscal_year) = 1 AND bool_and(g.issued_date > v.cutoff_date) THEN 'pass' ELSE 'fail' END
FROM plan.baseline_version v LEFT JOIN plan.external_guidance g ON g.fiscal_year = v.fiscal_year AND g.metric_code = 'revenue'
GROUP BY v.fiscal_year;
