-- Data-quality checks. Any 'fail' aborts the run and rolls the transaction back.
-- Tolerance is $2M and covers rounding only.

-- Freshly loaded tables have no planner statistics yet.
ANALYZE raw.reported_fact, raw.filing, core.financial_fact, core.fact_input, core.fiscal_period;

-- Statement identities, for every quarter, year-to-date period and fiscal year.
INSERT INTO core.dq_result
SELECT c.check_name, format('FY%s %s', w.fiscal_year, w.period_type), c.expected, c.actual, 2,
       CASE WHEN c.expected IS NULL OR c.actual IS NULL THEN
                CASE WHEN c.check_name = 'balance_sheet' AND w.period_type IN ('H1','9M') THEN 'not_testable' ELSE 'fail' END
            WHEN abs(c.expected - c.actual) <= 2 THEN 'pass' ELSE 'fail' END,
       c.detail
FROM core.fact_wide w
CROSS JOIN LATERAL (VALUES
    ('gross_profit', gross_profit, revenue - cost_of_revenue, NULL),
    ('operating_income', operating_income, gross_profit - total_operating_expenses, NULL),
    -- The fee is added only where a filing reports it; elsewhere the line does not exist.
    ('operating_expense_components', total_operating_expenses,
        research_development + sales_marketing + general_administrative + opex_amortization
        + CASE WHEN acquisition_termination_fee IS NULL THEN 0 ELSE acquisition_termination_fee END,
        CASE WHEN acquisition_termination_fee IS NULL THEN 'termination fee: no such line reported'
             ELSE 'termination fee included: ' || round(acquisition_termination_fee) END),
    ('balance_sheet', total_assets, total_liabilities + stockholders_equity, NULL)
) AS c (check_name, expected, actual, detail);

-- Quarters against year-to-date and full-year values, for each flow metric.
INSERT INTO core.dq_result
SELECT c.check_name, format('FY%s %s', q.fiscal_year, q.metric_code), c.expected, c.actual, 2,
       CASE WHEN c.expected IS NULL OR c.actual IS NULL THEN CASE WHEN q.is_required THEN 'fail' ELSE 'not_testable' END
            WHEN abs(c.expected - c.actual) <= 2 THEN 'pass' ELSE 'fail' END, NULL
FROM (
    SELECT f.metric_code, f.fiscal_year, m.is_required,
           max(value_usd_m) FILTER (WHERE period_type = 'Q1') AS q1, max(value_usd_m) FILTER (WHERE period_type = 'Q2') AS q2,
           max(value_usd_m) FILTER (WHERE period_type = 'Q3') AS q3, max(value_usd_m) FILTER (WHERE period_type = 'Q4') AS q4,
           max(value_usd_m) FILTER (WHERE period_type = '9M') AS m9, max(value_usd_m) FILTER (WHERE period_type = 'FY') AS fy
    FROM core.financial_fact f JOIN core.metric m USING (metric_code)
    WHERE m.kind = 'duration' GROUP BY 1, 2, 3
) q
CROSS JOIN LATERAL (VALUES
    ('quarters_to_nine_months', m9, q1 + q2 + q3), ('quarters_to_full_year', fy, q1 + q2 + q3 + q4)
) AS c (check_name, expected, actual);

-- Full year minus nine months against every Q4 value Adobe itself published. Once the audited 10-K
-- replaces a supplemental year's release, a difference is Adobe's own revision: a warning, not an error.
INSERT INTO core.dq_result
SELECT 'q4_against_published', format('FY%s %s %s', p.fiscal_year, t.metric_code, fl.accession),
       f.value * f.scale / 1000000, fy.value_usd_m - m9.value_usd_m, 2,
       CASE WHEN abs(f.value * f.scale / 1000000 - (fy.value_usd_m - m9.value_usd_m)) <= 2 THEN 'pass'
            WHEN fl.form = '8-K' AND fy.source_status = '10-K' AND p.data_role = 'supplemental' THEN 'warn'
            ELSE 'fail' END, fl.form
FROM raw.reported_fact f
JOIN raw.filing fl USING (accession)
JOIN core.metric_tag_map t ON t.taxonomy = f.taxonomy AND t.tag = f.tag
JOIN core.fiscal_period p ON p.period_type = 'Q4' AND p.period_start = f.period_start AND p.period_end = f.period_end
JOIN core.financial_fact fy ON (fy.metric_code, fy.fiscal_year, fy.period_type) = (t.metric_code, p.fiscal_year, 'FY')
JOIN core.financial_fact m9 ON (m9.metric_code, m9.fiscal_year, m9.period_type) = (t.metric_code, p.fiscal_year, '9M')
WHERE f.unit = 'USD' AND f.dimension = '{}' AND fy.value_usd_m IS NOT NULL AND m9.value_usd_m IS NOT NULL;

-- Segments sum to consolidated, and foot internally.
INSERT INTO core.dq_result
SELECT 'segments_to_consolidated', format('FY%s %s %s', s.fiscal_year, s.basis, s.metric_code), f.value_usd_m, sum(s.value_usd_m), 2,
       CASE WHEN count(*) = 3 AND abs(f.value_usd_m - sum(s.value_usd_m)) <= 2 THEN 'pass' ELSE 'fail' END, NULL
FROM core.segment_fact s
JOIN core.financial_fact f ON (f.metric_code, f.fiscal_year, f.period_type) = (s.metric_code, s.fiscal_year, 'FY')
GROUP BY s.fiscal_year, s.basis, s.metric_code, f.value_usd_m;

INSERT INTO core.dq_result
SELECT 'segment_gross_profit', format('FY%s %s %s', fiscal_year, basis, segment),
       max(value_usd_m) FILTER (WHERE metric_code = 'gross_profit'),
       sum(CASE metric_code WHEN 'revenue' THEN value_usd_m WHEN 'cost_of_revenue' THEN -value_usd_m END), 2,
       CASE WHEN count(*) = 3 AND abs(max(value_usd_m) FILTER (WHERE metric_code = 'gross_profit')
                 - sum(CASE metric_code WHEN 'revenue' THEN value_usd_m WHEN 'cost_of_revenue' THEN -value_usd_m END)) <= 2
            THEN 'pass' ELSE 'fail' END, NULL
FROM core.segment_fact GROUP BY fiscal_year, basis, segment;

-- Completeness: 28 primary quarters, 7 primary years, 7 segment years on the later basis.
INSERT INTO core.dq_result
SELECT 'completeness', format('%s %s %s', m.metric_code, p.data_role, g.grain), count(*), count(f.value_usd_m), 0,
       CASE WHEN count(*) = count(f.value_usd_m) THEN 'pass' ELSE 'fail' END, NULL
FROM core.metric m
CROSS JOIN (VALUES ('quarter'), ('year')) g (grain)
JOIN core.fiscal_period p ON CASE g.grain WHEN 'quarter' THEN p.period_type LIKE 'Q_' ELSE p.period_type = 'FY' AND m.kind = 'duration' END
JOIN core.financial_fact f ON (f.metric_code, f.fiscal_year, f.period_type) = (m.metric_code, p.fiscal_year, p.period_type)
WHERE m.is_required GROUP BY m.metric_code, p.data_role, g.grain;

INSERT INTO core.dq_result
SELECT 'completeness', 'segments', 63, count(*), 0, CASE WHEN count(*) = 63 THEN 'pass' ELSE 'fail' END, NULL
FROM core.segment_fact WHERE basis = 'publishing_and_advertising';

-- Lineage: each value must equal the weighted sum of its raw inputs.
INSERT INTO core.dq_result
SELECT 'lineage', 'values not reproduced from raw facts', 0, count(*), 0, CASE WHEN count(*) = 0 THEN 'pass' ELSE 'fail' END, NULL
FROM core.financial_fact f
LEFT JOIN (
    SELECT i.metric_code, i.fiscal_year, i.period_type, sum(i.weight * r.value * r.scale) / 1000000 AS v
    FROM core.fact_input i JOIN raw.reported_fact r USING (fact_id) GROUP BY 1, 2, 3
) x USING (metric_code, fiscal_year, period_type)
WHERE f.value_usd_m IS DISTINCT FROM x.v;

-- Two tags mapped to one metric must agree when they appear in the same filing.
INSERT INTO core.dq_result
SELECT 'one_value_per_filing', 'conflicting facts within a filing', 0, count(*), 0, CASE WHEN count(*) = 0 THEN 'pass' ELSE 'fail' END, NULL
FROM (
    SELECT 1 FROM raw.reported_fact f
    JOIN core.metric_tag_map t ON t.taxonomy = f.taxonomy AND t.tag = f.tag
    JOIN core.fiscal_period p ON p.period_end = f.period_end
    WHERE f.dimension = '{}' AND f.unit = 'USD'
    GROUP BY f.accession, t.metric_code, f.period_start, f.period_end
    HAVING max(f.value * f.scale) - min(f.value * f.scale) > 1000000
) x;

-- Revisions beyond rounding are surfaced for review, not hidden and not fatal.
INSERT INTO core.dq_result
SELECT 'material_revision', format('FY%s %s %s', fiscal_year, period_type, metric_code), 0, version_spread_usd_m, 1, 'warn', selection_reason
FROM core.financial_fact WHERE version_spread_usd_m > 1;

-- The same review for full-year and year-end release values replaced by the 10-K.
INSERT INTO core.dq_result
SELECT 'release_replaced_by_10k', format('FY%s %s %s', p.fiscal_year, p.period_type, t.metric_code),
       f.value * f.scale / 1000000, s.value_usd_m, 1, 'warn', '10-K differs from the earnings release'
FROM raw.reported_fact f
JOIN raw.filing fl ON fl.accession = f.accession AND fl.form = '8-K'
JOIN core.metric_tag_map t ON t.taxonomy = f.taxonomy AND t.tag = f.tag
JOIN core.fiscal_period p ON p.period_end = f.period_end AND p.data_role = 'supplemental'
 AND (p.period_start = f.period_start OR (f.period_start IS NULL AND p.period_type = 'Q4'))
JOIN core.financial_fact s ON (s.metric_code, s.fiscal_year, s.period_type) = (t.metric_code, p.fiscal_year, p.period_type)
WHERE f.dimension = '{}' AND s.source_status = '10-K' AND abs(f.value * f.scale / 1000000 - s.value_usd_m) > 1;

-- The API cannot supply this line, so say so while the 10-K value is still to be transcribed.
INSERT INTO core.dq_result
SELECT 'amortization_to_transcribe', format('FY%s', a.fiscal_year), NULL, a.value_usd_m, 0, 'warn',
       'total operating expenses come from the 10-K, but amortization still comes from the earnings release'
FROM core.financial_fact a
JOIN core.financial_fact o ON (o.metric_code, o.fiscal_year, o.period_type) = ('total_operating_expenses', a.fiscal_year, 'FY')
WHERE a.metric_code = 'opex_amortization' AND a.period_type = 'FY'
  AND a.source_status = 'earnings_release' AND o.source_status = '10-K';
