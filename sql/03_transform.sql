-- Fact selection and derivation. The same logic serves the current view and any "as known on" date.
--
-- 1. A filed fact is a candidate only if tag, unit (USD), dimension (none = consolidated) and the
--    exact period start and end all match. The API's fy/fp labels describe the filing, so are unused.
-- 2. 10-K/10-Q versions outrank earnings-release versions of the same period.
-- 3. If the first and latest versions agree within $1M (rounding), the first is used: it is the
--    period's own filing and the most precise. A larger change means a revision: the latest is used
--    and the check layer raises a warning.
-- 4. A discrete quarter reported in a 10-K/10-Q is preferred; otherwise it is derived from
--    year-to-date values. A derivation needs both inputs: a missing input leaves the result missing.
CREATE FUNCTION core.facts_as_of(p_as_of date)
RETURNS TABLE (
    metric_code text, fiscal_year integer, period_type text, value_usd_m numeric,
    source_status text, audit_status text, selection_reason text,
    version_count integer, version_spread_usd_m numeric,
    fact_id_1 bigint, fact_id_2 bigint, weight_2 smallint
)
LANGUAGE sql STABLE
AS $$
WITH candidate AS (
    SELECT m.metric_code, m.kind, p.fiscal_year, p.period_type, f.fact_id,
           f.value * f.scale / 1000000 AS v, fl.form, fl.filing_date, fl.accession,
           fl.form IN ('10-K','10-K/A','10-Q','10-Q/A') AS periodic
    FROM raw.reported_fact f
    JOIN raw.filing fl USING (accession)
    JOIN core.metric_tag_map t ON t.taxonomy = f.taxonomy AND t.tag = f.tag
    JOIN core.metric m ON m.metric_code = t.metric_code
    JOIN core.fiscal_period p
      ON p.period_end = f.period_end
     AND ((m.kind = 'duration' AND f.period_start = p.period_start)
       OR (m.kind = 'instant' AND f.period_start IS NULL AND p.period_type LIKE 'Q_'))
    WHERE f.unit = 'USD' AND f.dimension = '{}' AND fl.filing_date <= p_as_of
), authoritative AS (
    SELECT * FROM (
        SELECT c.*, bool_or(periodic) OVER (PARTITION BY c.metric_code, c.fiscal_year, c.period_type) AS has_periodic
        FROM candidate c
    ) x WHERE periodic = has_periodic
), versioned AS (
    SELECT a.*,
           count(*) OVER g AS n, max(v) OVER g - min(v) OVER g AS spread,
           first_value(v) OVER (g ORDER BY filing_date, accession, fact_id) AS first_v,
           first_value(v) OVER (g ORDER BY filing_date DESC, accession DESC, fact_id DESC) AS last_v,
           row_number() OVER (g ORDER BY filing_date, accession, fact_id) AS first_rank,
           row_number() OVER (g ORDER BY filing_date DESC, accession DESC, fact_id DESC) AS last_rank
    FROM authoritative a
    WINDOW g AS (PARTITION BY metric_code, fiscal_year, period_type)
), selected AS (
    SELECT metric_code, kind, fiscal_year, period_type, fact_id, v, form, periodic, n, spread,
           CASE WHEN abs(last_v - first_v) > 1 THEN 'revised: latest filed version'
                WHEN n > 1 THEN 'original filing; later versions agree within rounding'
                ELSE 'only version held' END AS reason
    FROM versioned
    WHERE (abs(last_v - first_v) > 1 AND last_rank = 1) OR (abs(last_v - first_v) <= 1 AND first_rank = 1)
), rule (target, base, other, weight) AS (
    VALUES ('Q2','H1','Q1',-1), ('Q3','9M','H1',-1), ('Q4','FY','9M',-1), ('FY','9M','Q4',1)
), derived AS (
    SELECT a.metric_code, a.fiscal_year, r.target AS period_type, a.v + r.weight * b.v AS v,
           a.fact_id AS id1, b.fact_id AS id2, r.weight, a.periodic AND b.periodic AS periodic,
           format('derived: %s %s %s', r.base, CASE r.weight WHEN 1 THEN '+' ELSE '-' END, r.other) AS reason
    FROM rule r
    JOIN selected a ON a.period_type = r.base AND a.kind = 'duration'
    JOIN selected b ON b.metric_code = a.metric_code AND b.fiscal_year = a.fiscal_year AND b.period_type = r.other
), resolved AS (
    SELECT m.metric_code, m.kind, p.fiscal_year, p.period_type, s.fact_id, s.v AS sv, s.form, s.reason AS s_reason,
           s.n, s.spread, d.v AS dv, d.id1, d.id2, d.weight, d.reason AS d_reason,
           s.fact_id IS NOT NULL AND (s.periodic OR d.id1 IS NULL OR NOT d.periodic) AS use_reported
    FROM core.metric m
    JOIN core.fiscal_period p ON m.kind = 'duration' OR p.period_type LIKE 'Q_'
    LEFT JOIN selected s ON (s.metric_code, s.fiscal_year, s.period_type) = (m.metric_code, p.fiscal_year, p.period_type)
    LEFT JOIN derived d ON (d.metric_code, d.fiscal_year, d.period_type) = (m.metric_code, p.fiscal_year, p.period_type)
)
SELECT metric_code, fiscal_year, period_type,
       CASE WHEN use_reported THEN sv ELSE dv END,
       CASE WHEN use_reported THEN CASE WHEN form LIKE '10-%' THEN left(form, 4) ELSE 'earnings_release' END
            WHEN id1 IS NOT NULL THEN 'derived' ELSE 'not_reported' END,
       CASE WHEN use_reported AND form LIKE '10-K%'
                 AND (period_type = 'FY' OR (kind = 'instant' AND period_type = 'Q4')) THEN 'audited'
            WHEN use_reported OR id1 IS NOT NULL THEN 'unaudited' ELSE 'not_applicable' END,
       CASE WHEN use_reported THEN s_reason ELSE coalesce(d_reason, 'no filed value held') END,
       CASE WHEN use_reported THEN n::integer ELSE 0 END,
       CASE WHEN use_reported THEN spread END,
       CASE WHEN use_reported THEN fact_id ELSE id1 END,
       CASE WHEN NOT use_reported THEN id2 END,
       CASE WHEN NOT use_reported THEN weight::smallint END
FROM resolved
$$;

CREATE TEMP TABLE current_fact ON COMMIT DROP AS SELECT * FROM core.facts_as_of('infinity');

INSERT INTO core.financial_fact
SELECT metric_code, fiscal_year, period_type, value_usd_m, source_status, audit_status,
       selection_reason, version_count, version_spread_usd_m
FROM current_fact;

INSERT INTO core.fact_input
SELECT metric_code, fiscal_year, period_type, fact_id_1, 1 FROM current_fact WHERE fact_id_1 IS NOT NULL
UNION ALL
SELECT metric_code, fiscal_year, period_type, fact_id_2, weight_2 FROM current_fact WHERE fact_id_2 IS NOT NULL;

DROP TABLE current_fact;

-- Segments: within each basis, the first filing to report the year.
INSERT INTO core.segment_fact
SELECT DISTINCT ON (f.dimension, p.fiscal_year, t.metric_code)
       f.dimension ->> 'basis', p.fiscal_year, f.dimension ->> 'segment', t.metric_code,
       f.value * f.scale / 1000000, fl.form, 'audited', f.fact_id
FROM raw.reported_fact f
JOIN raw.filing fl USING (accession)
JOIN core.metric_tag_map t ON t.taxonomy = f.taxonomy AND t.tag = f.tag
JOIN core.fiscal_period p ON p.period_start = f.period_start AND p.period_end = f.period_end AND p.period_type = 'FY'
WHERE f.dimension ? 'segment' AND f.unit = 'USD' AND fl.form = '10-K'
ORDER BY f.dimension, p.fiscal_year, t.metric_code, fl.filing_date, fl.accession;

-- One row per fiscal period. Fiscal-year rows take balance sheet values from Q4 (same date).
CREATE VIEW core.fact_wide AS
SELECT p.fiscal_year, p.period_type, p.period_start, p.period_end, p.weeks, p.data_role,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'revenue') AS revenue,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'cost_of_revenue') AS cost_of_revenue,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'gross_profit') AS gross_profit,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'research_development') AS research_development,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'sales_marketing') AS sales_marketing,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'general_administrative') AS general_administrative,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'opex_amortization') AS opex_amortization,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'acquisition_termination_fee') AS acquisition_termination_fee,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'total_operating_expenses') AS total_operating_expenses,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'operating_income') AS operating_income,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'net_income') AS net_income,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'operating_cash_flow') AS operating_cash_flow,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'capital_expenditure') AS capital_expenditure,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'stock_based_compensation') AS stock_based_compensation,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'total_intangible_amortization') AS total_intangible_amortization,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'total_assets') AS total_assets,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'total_liabilities') AS total_liabilities,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'stockholders_equity') AS stockholders_equity,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'deferred_revenue_current') AS deferred_revenue_current,
       max(f.value_usd_m) FILTER (WHERE f.metric_code = 'remaining_performance_obligations') AS remaining_performance_obligations
FROM core.fiscal_period p
JOIN core.financial_fact f ON f.fiscal_year = p.fiscal_year
JOIN core.metric m ON m.metric_code = f.metric_code
WHERE f.period_type = CASE WHEN m.kind = 'instant' AND p.period_type = 'FY' THEN 'Q4' ELSE p.period_type END
GROUP BY p.fiscal_year, p.period_type;
