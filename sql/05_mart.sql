-- Mart layer: read-only views, USD millions. Missing values stay NULL.
CREATE SCHEMA mart;

-- Every selected value with its status; the place to check audit and source status.
CREATE VIEW mart.financial_fact AS
SELECT f.metric_code, f.fiscal_year, f.period_type, p.period_start, p.period_end, p.weeks, p.data_role,
       f.value_usd_m, f.source_status, f.audit_status, f.selection_reason, f.version_count, src.sources
FROM core.financial_fact f
JOIN core.fiscal_period p USING (fiscal_year, period_type)
LEFT JOIN (
    SELECT i.metric_code, i.fiscal_year, i.period_type,
           string_agg(format('%s %s filed %s', fl.form, fl.accession, fl.filing_date), '; ' ORDER BY i.weight DESC, r.period_end DESC) AS sources
    FROM core.fact_input i JOIN raw.reported_fact r USING (fact_id) JOIN raw.filing fl USING (accession)
    GROUP BY 1, 2, 3
) src USING (metric_code, fiscal_year, period_type);

CREATE VIEW mart.quarterly AS
SELECT w.*, operating_cash_flow - capital_expenditure AS free_cash_flow,
       gross_profit / revenue AS gross_margin, operating_income / revenue AS operating_margin
FROM core.fact_wide w WHERE period_type LIKE 'Q_';

CREATE VIEW mart.annual AS
SELECT w.*, operating_cash_flow - capital_expenditure AS free_cash_flow,
       gross_profit / revenue AS gross_margin, operating_income / revenue AS operating_margin
FROM core.fact_wide w WHERE period_type = 'FY';

-- Do not chain the two bases: FY2019 exists on both because Adobe regrouped its segments.
CREATE VIEW mart.segment_annual AS
SELECT basis, fiscal_year, segment,
       max(value_usd_m) FILTER (WHERE metric_code = 'revenue') AS revenue,
       max(value_usd_m) FILTER (WHERE metric_code = 'cost_of_revenue') AS cost_of_revenue,
       max(value_usd_m) FILTER (WHERE metric_code = 'gross_profit') AS gross_profit
FROM core.segment_fact GROUP BY basis, fiscal_year, segment;

-- Project adjustment, not an Adobe non-GAAP measure: excludes only the Figma termination fee.
CREATE VIEW mart.operating_income_ex_termination_fee AS
SELECT fiscal_year, period_type, operating_income AS operating_income_reported, acquisition_termination_fee,
       operating_income + acquisition_termination_fee AS operating_income_adjusted
FROM core.fact_wide
WHERE acquisition_termination_fee <> 0 AND (period_type LIKE 'Q_' OR period_type = 'FY');
