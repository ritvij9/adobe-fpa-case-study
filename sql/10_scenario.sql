-- Modelled FY2027 scenarios - NOT Adobe forecasts or guidance. No probabilities are implied.
-- Definitions were fixed before the results were analysed.
--
-- Operating income is adjusted operating income throughout: reported (GAAP) operating income plus the Figma
-- termination fee. No fee exists in FY2026 or FY2027, so for those years it equals GAAP operating income.
--
-- Growth g is per week: FY2027 revenue = FY2026 revenue / 52 x (1 + g) x 53.
--
-- Cost behaviour. For any case let k = case revenue / base revenue and f = operating expense flex (0 to 1):
--   cost of revenue          base x k                   always follows revenue in full; f never applies to it
--   R&D, S&M, G&A            base x (1 + f x (k - 1))   f = 0: base dollars; f = 1: fully in step with revenue
--   opex amortization        base                       set by past acquisitions; never flexes
--   operating income         base + change in revenue - change in the costs above
-- At k = 1 every change is zero, so the base case is the committed forecast itself at any flex.
DROP SCHEMA IF EXISTS scenario CASCADE;
CREATE SCHEMA scenario;

-- Definitions ----------------------------------------------------------------------------------------------
CREATE TABLE scenario.definition (
    scenario      text PRIMARY KEY,
    display_order integer NOT NULL UNIQUE,
    opex_flex     numeric NOT NULL,
    growth_rule   text NOT NULL,
    rationale     text NOT NULL,
    label         text NOT NULL DEFAULT 'Modelled scenario - not an Adobe forecast or guidance'
);
INSERT INTO scenario.definition (scenario, display_order, opex_flex, growth_rule, rationale) VALUES
('Upside', 1, 0, 'FY2026 growth per week', 'Growth holds at its latest annual rate instead of slowing'),
('Base', 2, 0, 'Mission 04 forecast, unchanged', 'The selected forecasting method, never recalibrated to guidance'),
('Downside', 3, 0, 'FY2026 growth per week less the largest annual slowdown since FY2020', 'The worst slowdown in the data repeats'),
('Guidance-aligned', 4, 0, 'Growth implied by the midpoint of Adobe''s FY2027 revenue target', 'Revenue as Adobe itself expects; Adobe-based input, used only in this case');

CREATE TABLE scenario.flex_setting (opex_flex numeric PRIMARY KEY CHECK (opex_flex BETWEEN 0 AND 1));
INSERT INTO scenario.flex_setting VALUES (0), (0.25), (0.5), (1);

CREATE TABLE scenario.grid_growth (growth numeric PRIMARY KEY);
INSERT INTO scenario.grid_growth VALUES (0.02), (0.04), (0.06), (0.08), (0.10), (0.12);

-- Read from Adobe's December 9, 2026 release (SEC copy and Adobe's PDF). Comparison only.
CREATE TABLE scenario.adobe_reference (
    item       text PRIMARY KEY,
    value      numeric NOT NULL,
    unit       text NOT NULL CHECK (unit IN ('ratio','usd_m')),
    note       text NOT NULL,
    source_url text NOT NULL DEFAULT 'https://www.sec.gov/Archives/edgar/data/0000796343/000079634326000177/adbeex991q426.htm'
);
INSERT INTO scenario.adobe_reference (item, value, unit, note) VALUES
('fy2027_gaap_operating_margin_target', 0.355, 'ratio', 'GAAP operating margin in the FY2027 target reconciliation'),
('fy2026_goodwill_impairment', 70, 'usd_m', 'In FY2026 GAAP operating income; no line in the FY2027 target reconciliation'),
('fy2026_loss_contingency', 92, 'usd_m', 'In FY2026 GAAP operating income; no line in the FY2027 target reconciliation'),
('fy2026_restructuring', 44, 'usd_m', 'In FY2026 GAAP operating income; no line in the FY2027 target reconciliation');

-- Base -----------------------------------------------------------------------------------------------------
-- Revenue and operating income are the stored forecasts. Their difference, total cost, is split across the
-- lines in proportion to FY2026 costs, the same four quarters that set the forecast's margin.
CREATE TABLE scenario.base_line (
    period_type            text PRIMARY KEY,
    weeks                  integer NOT NULL,
    revenue                numeric NOT NULL,
    cost_of_revenue        numeric NOT NULL,
    research_development   numeric NOT NULL,
    sales_marketing        numeric NOT NULL,
    general_administrative numeric NOT NULL,
    opex_amortization      numeric NOT NULL,
    operating_income       numeric NOT NULL
);
INSERT INTO scenario.base_line
SELECT f.period_type, f.weeks, f.revenue, t.c * a.cost_of_revenue, t.c * a.research_development, t.c * a.sales_marketing,
       t.c * a.general_administrative, t.c * a.opex_amortization, f.income
FROM (
    SELECT p.period_type, c.weeks,
           max(p.forecast_usd_m) FILTER (WHERE p.target = 'revenue') AS revenue,
           max(p.forecast_usd_m) FILTER (WHERE p.target = 'operating_income_adjusted') AS income
    FROM forecast.prediction p
    JOIN forecast.run_origin o ON o.origin_id = p.origin_id AND o.purpose = 'forecast'
    JOIN forecast.calendar c ON c.fiscal_year = p.fiscal_year AND c.period_type = p.period_type
    GROUP BY p.period_type, c.weeks
) f
JOIN mart.annual a ON a.fiscal_year = 2026
CROSS JOIN LATERAL (SELECT (f.revenue - f.income) / (a.cost_of_revenue + a.research_development + a.sales_marketing
                           + a.general_administrative + a.opex_amortization) AS c) t;

-- Annual growth per week and cost shares, FY2020 on, for the history-based assumptions.
CREATE VIEW scenario.history AS
WITH y AS (
    SELECT fiscal_year, weeks, revenue, revenue / weeks / lag(revenue / weeks) OVER w - 1 AS growth,
           cost_of_revenue / revenue AS cost_of_revenue, research_development / revenue AS research_development,
           sales_marketing / revenue AS sales_marketing, general_administrative / revenue AS general_administrative,
           operating_income + CASE WHEN acquisition_termination_fee IS NULL THEN 0 ELSE acquisition_termination_fee END AS income
    FROM mart.annual WINDOW w AS (ORDER BY fiscal_year)
)
SELECT y.*, growth - lag(growth) OVER w AS growth_change, cost_of_revenue - lag(cost_of_revenue) OVER w AS cost_of_revenue_change,
       research_development - lag(research_development) OVER w AS research_development_change,
       sales_marketing - lag(sales_marketing) OVER w AS sales_marketing_change,
       general_administrative - lag(general_administrative) OVER w AS general_administrative_change
FROM y WINDOW w AS (ORDER BY fiscal_year);

CREATE TABLE scenario.driver AS
SELECT h.revenue AS revenue_2026, h.income AS income_2026, h.weeks AS weeks_2026, b.weeks AS weeks_2027,
       h.revenue / h.weeks * b.weeks AS revenue_2027_at_zero_growth,
       b.revenue / (h.revenue / h.weeks * b.weeks) - 1 AS base_growth, h.growth AS growth_2026,
       (SELECT -min(growth_change) FROM scenario.history) AS largest_slowdown,
       ((g.low_usd_m + g.high_usd_m) / 2) / (h.revenue / h.weeks * b.weeks) - 1 AS guidance_growth,
       b.revenue AS base_revenue, b.cogs AS base_cost_of_revenue, b.opex AS base_flexible_opex, b.amort AS base_amortization, b.income AS base_income
FROM (SELECT sum(weeks)::integer AS weeks, sum(revenue) AS revenue, sum(cost_of_revenue) AS cogs,
             sum(research_development + sales_marketing + general_administrative) AS opex,
             sum(opex_amortization) AS amort, sum(operating_income) AS income FROM scenario.base_line) b
JOIN scenario.history h ON h.fiscal_year = 2026
JOIN plan.external_guidance g ON g.fiscal_year = 2027 AND g.metric_code = 'revenue';

-- The annual model above as one function, used by every sensitivity and break-even.
CREATE FUNCTION scenario.outcome(p_growth numeric, p_flex numeric)
RETURNS TABLE (revenue numeric, cost_of_revenue numeric, flexible_opex numeric, amortization numeric, operating_income numeric)
LANGUAGE sql STABLE AS $$
    SELECT d.base_revenue * k, d.base_cost_of_revenue * k, d.base_flexible_opex * (1 + p_flex * (k - 1)), d.base_amortization,
           d.base_income + (k - 1) * (d.base_revenue - d.base_cost_of_revenue - p_flex * d.base_flexible_opex)
    FROM scenario.driver d
    CROSS JOIN LATERAL (SELECT 1 + (p_growth - d.base_growth) / (1 + d.base_growth) AS k) x
$$;

CREATE TABLE scenario.assumption (
    scenario      text PRIMARY KEY REFERENCES scenario.definition,
    growth        numeric NOT NULL,
    revenue_ratio numeric NOT NULL,
    opex_flex     numeric NOT NULL
);
INSERT INTO scenario.assumption
SELECT s.scenario, g.growth, 1 + (g.growth - d.base_growth) / (1 + d.base_growth), s.opex_flex
FROM scenario.definition s CROSS JOIN scenario.driver d
CROSS JOIN LATERAL (SELECT CASE s.scenario WHEN 'Upside' THEN d.growth_2026 WHEN 'Base' THEN d.base_growth
                           WHEN 'Downside' THEN d.growth_2026 - d.largest_slowdown WHEN 'Guidance-aligned' THEN d.guidance_growth END AS growth) g;

-- Results --------------------------------------------------------------------------------------------------
CREATE TABLE scenario.scenario_line (
    scenario               text NOT NULL REFERENCES scenario.definition,
    period_type            text NOT NULL,
    weeks                  integer NOT NULL,
    revenue                numeric NOT NULL,
    cost_of_revenue        numeric NOT NULL,
    research_development   numeric NOT NULL,
    sales_marketing        numeric NOT NULL,
    general_administrative numeric NOT NULL,
    opex_amortization      numeric NOT NULL,
    operating_income       numeric NOT NULL,
    source_status          text NOT NULL DEFAULT 'modelled' CHECK (source_status = 'modelled'),
    PRIMARY KEY (scenario, period_type)
);
INSERT INTO scenario.scenario_line
WITH quarter AS (
    SELECT a.scenario, b.period_type, b.weeks, b.revenue * k AS revenue, b.cost_of_revenue * k AS cogs,
           b.research_development * m AS rd, b.sales_marketing * m AS sm, b.general_administrative * m AS ga, b.opex_amortization AS am,
           b.operating_income + b.revenue * (k - 1) - b.cost_of_revenue * (k - 1)
             - (b.research_development + b.sales_marketing + b.general_administrative) * (m - 1) AS income
    FROM scenario.assumption a CROSS JOIN scenario.base_line b
    CROSS JOIN LATERAL (SELECT a.revenue_ratio AS k, 1 + a.opex_flex * (a.revenue_ratio - 1) AS m) x
)
SELECT * FROM quarter
UNION ALL
SELECT scenario, 'FY', sum(weeks), sum(revenue), sum(cogs), sum(rd), sum(sm), sum(ga), sum(am), sum(income) FROM quarter GROUP BY scenario;

CREATE VIEW scenario.summary AS
SELECT s.label, s.display_order, s.scenario, a.growth, l.revenue, l.operating_income, l.operating_income / l.revenue AS operating_margin,
       l.revenue - b.revenue AS revenue_vs_base, l.operating_income - b.operating_income AS income_vs_base, s.growth_rule, s.rationale
FROM scenario.definition s JOIN scenario.assumption a USING (scenario)
JOIN scenario.scenario_line l ON l.scenario = s.scenario AND l.period_type = 'FY'
JOIN scenario.scenario_line b ON b.scenario = 'Base' AND b.period_type = 'FY';

-- Each scenario at every flex setting.
CREATE VIEW scenario.flex_comparison AS
SELECT a.scenario, f.opex_flex, o.revenue, o.operating_income, o.operating_income / o.revenue AS operating_margin
FROM scenario.assumption a CROSS JOIN scenario.flex_setting f CROSS JOIN LATERAL scenario.outcome(a.growth, f.opex_flex) o;

-- One percentage point, one driver at a time, everything else at base and flex = 0:
--   growth      g becomes g +/- 0.01, e.g. 8.4% to 9.4%; revenue and cost of revenue move
--   cost share  line cost / revenue becomes share +/- 0.01, e.g. 27.4% to 28.4%; revenue stays at base
-- Equal shifts in any cost share have equal dollar effects, so they tie. largest_annual_move shows how far each
-- driver has actually moved in a year (FY2021-FY2026), which separates them.
CREATE TABLE scenario.sensitivity AS
WITH moves AS (
    SELECT max(abs(growth_change)) AS g, max(abs(cost_of_revenue_change)) FILTER (WHERE fiscal_year > 2020) AS cogs,
           max(abs(research_development_change)) FILTER (WHERE fiscal_year > 2020) AS rd,
           max(abs(sales_marketing_change)) FILTER (WHERE fiscal_year > 2020) AS sm,
           max(abs(general_administrative_change)) FILTER (WHERE fiscal_year > 2020) AS ga
    FROM scenario.history
), effect AS (
    SELECT 'Revenue growth per week' AS driver, c.change, o.revenue, o.operating_income, m.g AS largest_annual_move
    FROM scenario.driver d CROSS JOIN moves m CROSS JOIN (VALUES (0.01), (-0.01)) c (change)
    CROSS JOIN LATERAL scenario.outcome(d.base_growth + c.change, 0) o
    UNION ALL
    SELECT s.driver, c.change, d.base_revenue, d.base_income - c.change * d.base_revenue, s.move
    FROM scenario.driver d CROSS JOIN moves m CROSS JOIN (VALUES (0.01), (-0.01)) c (change)
    CROSS JOIN LATERAL (VALUES ('Cost of revenue share', m.cogs), ('R&D share', m.rd), ('Sales and marketing share', m.sm), ('G&A share', m.ga)) s (driver, move)
)
SELECT e.driver, e.change, e.revenue, e.operating_income, e.operating_income - d.base_income AS income_effect,
       e.operating_income / e.revenue AS operating_margin,
       rank() OVER (PARTITION BY e.change ORDER BY round(abs(e.operating_income - d.base_income), 2) DESC) AS effect_rank,
       e.largest_annual_move, abs(e.operating_income - d.base_income) * e.largest_annual_move / 0.01 AS effect_of_largest_move
FROM effect e CROSS JOIN scenario.driver d;

CREATE TABLE scenario.sensitivity_grid AS
SELECT g.growth, f.opex_flex, o.revenue, o.operating_income, o.operating_income / o.revenue AS operating_margin
FROM scenario.grid_growth g CROSS JOIN scenario.flex_setting f CROSS JOIN LATERAL scenario.outcome(g.growth, f.opex_flex) o;

-- Break-even growth, solved from the same model. c = change in income per dollar of revenue change.
--   income target T     revenue = base + (T - base income) / c
--   margin target m     revenue = (base income - c x base revenue) / (m - c)
-- FY2027 has 53 weeks, so matching FY2026's 52-week dollars and matching it per week are different questions.
CREATE TABLE scenario.break_even AS
SELECT t.target, f.opex_flex, t.target_income, t.target_margin, r.revenue AS break_even_revenue,
       r.revenue / d.revenue_2027_at_zero_growth - 1 AS break_even_growth
FROM scenario.driver d
CROSS JOIN scenario.flex_setting f
CROSS JOIN LATERAL (SELECT (d.base_revenue - d.base_cost_of_revenue - f.opex_flex * d.base_flexible_opex) / d.base_revenue AS c) x
CROSS JOIN LATERAL (VALUES
    ('FY2026 operating income, per week (53-week equivalent)', d.income_2026 / d.weeks_2026 * d.weeks_2027, NULL::numeric),
    ('FY2026 operating income, total dollars', d.income_2026, NULL),
    ('FY2026 operating margin', NULL, d.income_2026 / d.revenue_2026)
) t (target, target_income, target_margin)
CROSS JOIN LATERAL (SELECT CASE WHEN t.target_income IS NOT NULL THEN d.base_revenue + (t.target_income - d.base_income) / x.c
                                ELSE (d.base_income - x.c * d.base_revenue) / (t.target_margin - x.c) END AS revenue) r;

-- Adobe's target is GAAP. Adjusted operating income equals GAAP when there is no termination fee, so the
-- numerators match by definition. They differ in content: FY2026 charges that Adobe's target reconciliation has
-- no line for sit in the base cost shares, scaled up with base revenue.
CREATE VIEW scenario.guidance_margin_comparison AS
SELECT l.revenue, l.operating_income AS scenario_income, l.operating_income / l.revenue AS scenario_margin,
       t.value AS adobe_gaap_margin_target, t.value * l.revenue AS income_at_adobe_target,
       t.value * l.revenue - l.operating_income AS income_gap,
       o.charges AS fy2026_charges, o.charges * d.base_revenue / d.revenue_2026 AS charges_carried_in_base,
       t.value * l.revenue - l.operating_income - o.charges * d.base_revenue / d.revenue_2026 AS gap_after_charges,
       a.acquisition_termination_fee AS fy2026_termination_fee
FROM scenario.scenario_line l
CROSS JOIN scenario.driver d
JOIN scenario.adobe_reference t ON t.item = 'fy2027_gaap_operating_margin_target'
CROSS JOIN (SELECT sum(value) AS charges FROM scenario.adobe_reference WHERE unit = 'usd_m') o
JOIN mart.annual a ON a.fiscal_year = 2026
WHERE l.scenario = 'Guidance-aligned' AND l.period_type = 'FY';

-- Checks ---------------------------------------------------------------------------------------------------
CREATE TABLE scenario.dq_result (
    check_name text NOT NULL,
    subject    text NOT NULL,
    expected   numeric,
    actual     numeric,
    status     text NOT NULL CHECK (status IN ('pass','fail')),
    PRIMARY KEY (check_name, subject)
);

-- Exact equality with the committed forecast, no tolerance.
INSERT INTO scenario.dq_result
SELECT 'base_equals_forecast', format('%s %s', f.target, f.period_type), f.forecast_usd_m,
       CASE f.target WHEN 'revenue' THEN l.revenue ELSE l.operating_income END,
       CASE WHEN f.forecast_usd_m = CASE f.target WHEN 'revenue' THEN l.revenue ELSE l.operating_income END THEN 'pass' ELSE 'fail' END
FROM forecast.fy2027_forecast f LEFT JOIN scenario.scenario_line l ON l.scenario = 'Base' AND l.period_type = f.period_type;

INSERT INTO scenario.dq_result
SELECT 'income_statement_adds_up', format('%s %s', scenario, period_type), operating_income, x.v, CASE WHEN abs(operating_income - x.v) <= 0.0001 THEN 'pass' ELSE 'fail' END
FROM scenario.scenario_line
CROSS JOIN LATERAL (SELECT revenue - cost_of_revenue - research_development - sales_marketing - general_administrative - opex_amortization AS v) x;

INSERT INTO scenario.dq_result
SELECT 'scenario_matches_function', l.scenario, o.operating_income, l.operating_income, CASE WHEN abs(o.operating_income - l.operating_income) <= 0.0001 THEN 'pass' ELSE 'fail' END
FROM scenario.scenario_line l JOIN scenario.assumption a USING (scenario) CROSS JOIN LATERAL scenario.outcome(a.growth, a.opex_flex) o
WHERE l.period_type = 'FY';

INSERT INTO scenario.dq_result
SELECT 'no_change_no_effect', format('flex %s', f.opex_flex), d.base_income, o.operating_income, CASE WHEN o.operating_income = d.base_income THEN 'pass' ELSE 'fail' END
FROM scenario.driver d CROSS JOIN scenario.flex_setting f CROSS JOIN LATERAL scenario.outcome(d.base_growth, f.opex_flex) o;

INSERT INTO scenario.dq_result
SELECT 'break_even_returns_target', format('%s, flex %s', b.target, b.opex_flex), coalesce(b.target_income, b.target_margin), x.v,
       CASE WHEN abs(coalesce(b.target_income, b.target_margin) - x.v) <= 0.000001 THEN 'pass' ELSE 'fail' END
FROM scenario.break_even b CROSS JOIN LATERAL scenario.outcome(b.break_even_growth, b.opex_flex) o
CROSS JOIN LATERAL (SELECT CASE WHEN b.target_income IS NOT NULL THEN o.operating_income ELSE o.operating_income / o.revenue END AS v) x;

INSERT INTO scenario.dq_result
SELECT 'upside_above_base_above_downside', 'operating income', NULL, NULL,
       CASE WHEN max(operating_income) FILTER (WHERE scenario = 'Upside') > max(operating_income) FILTER (WHERE scenario = 'Base')
             AND max(operating_income) FILTER (WHERE scenario = 'Base') > max(operating_income) FILTER (WHERE scenario = 'Downside') THEN 'pass' ELSE 'fail' END
FROM scenario.scenario_line WHERE period_type = 'FY';

-- Same numerator definition as Adobe's GAAP target: no termination fee in FY2026.
INSERT INTO scenario.dq_result
SELECT 'adjusted_equals_gaap_in_fy2026', 'operating income', a.operating_income, d.income_2026, CASE WHEN a.operating_income = d.income_2026 THEN 'pass' ELSE 'fail' END
FROM mart.annual a CROSS JOIN scenario.driver d WHERE a.fiscal_year = 2026;
