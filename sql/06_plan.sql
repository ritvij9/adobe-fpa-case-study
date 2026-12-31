-- Modelled planning baseline - NOT an Adobe budget. Rebuilt in full on each run.
--
-- One fixed rule set for every year, using only facts filed on or before the cutoff (the last day of
-- the prior fiscal year):
--   growth        prior-year Q1-Q3 revenue per week / the same quarters a year earlier - 1
--   revenue       prior-year quarter per week x (1 + growth) x weeks in the quarter. The prior-year Q4 is
--                 not public at the cutoff, so it is estimated as the Q4 before it x (1 + growth)
--   expenses      share of revenue over the latest four quarters available at the cutoff
--   amortization  latest available quarter, held flat
--   cash flows    share of revenue over the same four quarters (low confidence)
--   termination fee  zero: no such item is planned
-- The rules were fixed before the variances were analysed and must not be tuned to reduce them.
DROP SCHEMA IF EXISTS plan CASCADE;
CREATE SCHEMA plan;

CREATE TABLE plan.baseline_version (
    fiscal_year   integer PRIMARY KEY,
    cutoff_date   date NOT NULL,
    data_role     text NOT NULL,
    label         text NOT NULL DEFAULT 'Modelled planning baseline - not an Adobe budget',
    source_status text NOT NULL DEFAULT 'modelled' CHECK (source_status = 'modelled'),
    audit_status  text NOT NULL DEFAULT 'not_applicable' CHECK (audit_status = 'not_applicable')
);

-- FY2021 is the first year with two prior years on the ASC 606 basis.
INSERT INTO plan.baseline_version (fiscal_year, cutoff_date, data_role)
SELECT fiscal_year, period_start - 1, data_role FROM core.fiscal_period
WHERE period_type = 'FY' AND fiscal_year >= 2021;

CREATE TEMP TABLE known ON COMMIT DROP AS
SELECT v.fiscal_year AS budget_year, f.metric_code, f.fiscal_year, f.period_type, p.period_end, p.weeks,
       f.value_usd_m, f.fact_id_1, f.fact_id_2, f.weight_2
FROM plan.baseline_version v
CROSS JOIN LATERAL core.facts_as_of(v.cutoff_date) f
JOIN core.fiscal_period p ON p.fiscal_year = f.fiscal_year AND p.period_type = f.period_type
WHERE f.period_type LIKE 'Q_' AND p.period_end <= v.cutoff_date;

-- Every number the baseline uses. NOT NULL makes a missing input stop the build.
-- Fact ids are checked against raw in 07_variance.sql instead of by foreign key, so raw stays independent of plan.
CREATE TABLE plan.baseline_input (
    budget_year integer NOT NULL REFERENCES plan.baseline_version,
    input_role  text NOT NULL CHECK (input_role IN
                ('growth_current','growth_prior','seasonal_q4','latest_four_quarters','latest_quarter')),
    metric_code text NOT NULL,
    fiscal_year integer NOT NULL,
    period_type text NOT NULL,
    weeks       integer NOT NULL,
    value_usd_m numeric NOT NULL,
    fact_id_1   bigint NOT NULL,
    fact_id_2   bigint,
    weight_2    smallint,
    PRIMARY KEY (budget_year, input_role, metric_code, fiscal_year, period_type)
);

INSERT INTO plan.baseline_input
WITH role (input_role, years_back, period_type) AS (
    VALUES ('growth_current',1,'Q1'), ('growth_current',1,'Q2'), ('growth_current',1,'Q3'),
           ('growth_prior',2,'Q1'), ('growth_prior',2,'Q2'), ('growth_prior',2,'Q3'), ('seasonal_q4',2,'Q4')
), latest AS (
    -- Quarters whose revenue was actually public at the cutoff. A Q4 qualifies only once its 10-K was filed.
    SELECT budget_year, fiscal_year, period_type, row_number() OVER (PARTITION BY budget_year ORDER BY period_end DESC) AS recency
    FROM known WHERE metric_code = 'revenue' AND value_usd_m IS NOT NULL
), wanted AS (
    SELECT v.fiscal_year AS budget_year, r.input_role, 'revenue' AS metric_code,
           v.fiscal_year - r.years_back AS fiscal_year, r.period_type
    FROM plan.baseline_version v CROSS JOIN role r
    UNION ALL
    SELECT l.budget_year, 'latest_four_quarters', m.metric_code, l.fiscal_year, l.period_type
    FROM latest l
    CROSS JOIN (VALUES ('revenue'),('cost_of_revenue'),('research_development'),('sales_marketing'),
                       ('general_administrative'),('operating_cash_flow'),('capital_expenditure')) m (metric_code)
    WHERE l.recency <= 4
    UNION ALL
    SELECT budget_year, 'latest_quarter', 'opex_amortization', fiscal_year, period_type FROM latest WHERE recency = 1
)
SELECT w.budget_year, w.input_role, w.metric_code, w.fiscal_year, w.period_type, k.weeks,
       k.value_usd_m, k.fact_id_1, k.fact_id_2, k.weight_2
FROM wanted w LEFT JOIN known k USING (budget_year, metric_code, fiscal_year, period_type);

DROP TABLE known;

CREATE TABLE plan.assumption (
    budget_year     integer NOT NULL REFERENCES plan.baseline_version,
    assumption_code text NOT NULL,
    value           numeric NOT NULL,
    unit            text NOT NULL CHECK (unit IN ('ratio','usd_m_per_quarter')),
    input_roles     text NOT NULL,
    low_confidence  boolean NOT NULL,
    rationale       text NOT NULL,
    PRIMARY KEY (budget_year, assumption_code)
);

INSERT INTO plan.assumption
SELECT budget_year, 'revenue_growth',
       sum(value_usd_m / weeks) FILTER (WHERE input_role = 'growth_current')
       / sum(value_usd_m / weeks) FILTER (WHERE input_role = 'growth_prior') - 1,
       'ratio', 'growth_current, growth_prior', false,
       'Latest three quarters against the same quarters a year earlier, per week so 53-week years do not distort growth'
FROM plan.baseline_input WHERE input_role IN ('growth_current','growth_prior') GROUP BY budget_year
UNION ALL
SELECT c.budget_year, c.metric_code || '_share', sum(c.value_usd_m) / sum(r.value_usd_m),
       'ratio', 'latest_four_quarters', c.metric_code IN ('operating_cash_flow','capital_expenditure'),
       CASE WHEN c.metric_code IN ('operating_cash_flow','capital_expenditure')
            THEN 'Share of revenue over the latest four public quarters. Low confidence: timing and investment choices dominate'
            ELSE 'Share of revenue over the latest four public quarters, covering one full seasonal cycle' END
FROM plan.baseline_input c
JOIN plan.baseline_input r ON (r.budget_year, r.input_role, r.metric_code, r.fiscal_year, r.period_type)
                            = (c.budget_year, c.input_role, 'revenue', c.fiscal_year, c.period_type)
WHERE c.input_role = 'latest_four_quarters' AND c.metric_code <> 'revenue'
GROUP BY c.budget_year, c.metric_code
UNION ALL
SELECT budget_year, 'opex_amortization', value_usd_m, 'usd_m_per_quarter', 'latest_quarter', false,
       'Latest public quarter held flat: future acquisitions are not known at the cutoff'
FROM plan.baseline_input WHERE input_role = 'latest_quarter'
UNION ALL
SELECT fiscal_year, 'acquisition_termination_fee', 0, 'usd_m_per_quarter', 'none', false,
       'No one-off termination fee is planned; any actual fee is reported as an unplanned item'
FROM plan.baseline_version;

CREATE TABLE plan.baseline_line (
    fiscal_year    integer NOT NULL REFERENCES plan.baseline_version,
    period_type    text NOT NULL CHECK (period_type IN ('Q1','Q2','Q3','Q4','H1','9M','FY')),
    metric_code    text NOT NULL,
    value_usd_m    numeric NOT NULL,
    low_confidence boolean NOT NULL,
    source_status  text NOT NULL DEFAULT 'modelled' CHECK (source_status = 'modelled'),
    audit_status   text NOT NULL DEFAULT 'not_applicable' CHECK (audit_status = 'not_applicable'),
    PRIMARY KEY (fiscal_year, period_type, metric_code)
);

INSERT INTO plan.baseline_line (fiscal_year, period_type, metric_code, value_usd_m, low_confidence)
WITH a AS (
    SELECT budget_year,
           max(value) FILTER (WHERE assumption_code = 'revenue_growth') AS growth,
           max(value) FILTER (WHERE assumption_code = 'cost_of_revenue_share') AS cost_of_revenue,
           max(value) FILTER (WHERE assumption_code = 'research_development_share') AS research_development,
           max(value) FILTER (WHERE assumption_code = 'sales_marketing_share') AS sales_marketing,
           max(value) FILTER (WHERE assumption_code = 'general_administrative_share') AS general_administrative,
           max(value) FILTER (WHERE assumption_code = 'operating_cash_flow_share') AS operating_cash_flow,
           max(value) FILTER (WHERE assumption_code = 'capital_expenditure_share') AS capital_expenditure,
           max(value) FILTER (WHERE assumption_code = 'opex_amortization') AS amortization,
           max(value) FILTER (WHERE assumption_code = 'acquisition_termination_fee') AS fee
    FROM plan.assumption GROUP BY budget_year
), quarter_revenue AS (
    SELECT i.period_type, a.*,
           i.value_usd_m / i.weeks * CASE i.input_role WHEN 'seasonal_q4' THEN 1 + a.growth ELSE 1 END
           * (1 + a.growth) * p.weeks AS revenue
    FROM plan.baseline_input i
    JOIN a USING (budget_year)
    JOIN core.fiscal_period p ON p.fiscal_year = i.budget_year AND p.period_type = i.period_type
    WHERE i.input_role IN ('growth_current','seasonal_q4')
), quarter_line AS (
    SELECT q.budget_year, q.period_type, l.metric_code, l.v, l.low_confidence
    FROM quarter_revenue q
    CROSS JOIN LATERAL (
        SELECT q.revenue * q.cost_of_revenue AS cogs, q.revenue * q.research_development AS rd,
               q.revenue * q.sales_marketing AS sm, q.revenue * q.general_administrative AS ga
    ) e
    CROSS JOIN LATERAL (VALUES
        ('revenue', q.revenue, false),
        ('cost_of_revenue', e.cogs, false),
        ('gross_profit', q.revenue - e.cogs, false),
        ('research_development', e.rd, false),
        ('sales_marketing', e.sm, false),
        ('general_administrative', e.ga, false),
        ('opex_amortization', q.amortization, false),
        ('acquisition_termination_fee', q.fee, false),
        ('total_operating_expenses', e.rd + e.sm + e.ga + q.amortization + q.fee, false),
        ('operating_income', q.revenue - e.cogs - (e.rd + e.sm + e.ga + q.amortization + q.fee), false),
        ('operating_cash_flow', q.revenue * q.operating_cash_flow, true),
        ('capital_expenditure', q.revenue * q.capital_expenditure, true)
    ) l (metric_code, v, low_confidence)
)
SELECT q.budget_year, c.period_type, q.metric_code, sum(q.v), q.low_confidence
FROM quarter_line q
JOIN (VALUES ('Q1','Q1'),('Q2','Q2'),('Q3','Q3'),('Q4','Q4'),('H1','Q1'),('H1','Q2'),
             ('9M','Q1'),('9M','Q2'),('9M','Q3'),('FY','Q1'),('FY','Q2'),('FY','Q3'),('FY','Q4')
     ) c (period_type, quarter) ON c.quarter = q.period_type
GROUP BY q.budget_year, c.period_type, q.metric_code, q.low_confidence;

-- Adobe's own public targets: comparison only, never an input. Filled from data/guidance.
CREATE TABLE plan.external_guidance (
    fiscal_year  integer NOT NULL,
    metric_code  text NOT NULL,
    low_usd_m    numeric NOT NULL,
    high_usd_m   numeric NOT NULL CHECK (high_usd_m >= low_usd_m),
    accession    text NOT NULL,
    issued_date  date NOT NULL,
    source_url   text NOT NULL,
    PRIMARY KEY (fiscal_year, metric_code)
);
