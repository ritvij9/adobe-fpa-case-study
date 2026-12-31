-- Modelled forecasts - NOT Adobe forecasts or guidance. Rebuilt on each run; models are in forecast.py and
-- their frozen specification in forecast_spec.py.
--
-- Error definitions (F = forecast, A = actual, USD millions, over the stated origin-horizon pairs)
--   wape             sum |F - A| / sum |A|
--   signed_bias      sum (F - A) / sum |A|; positive = forecasts too high
--   horizon errors   the same two measures using only forecasts h quarters ahead
--   four_quarter     the same two measures on totals: each origin's four forecasts are summed first, so
--                    errors within a year can offset each other
DROP SCHEMA IF EXISTS forecast CASCADE;
CREATE SCHEMA forecast;

-- FY2027 has 53 weeks with the extra week in Q1 (stated by Adobe). Kept here so core is unchanged.
CREATE TABLE forecast.calendar (
    fiscal_year  integer NOT NULL,
    period_type  text NOT NULL,
    period_start date NOT NULL,
    period_end   date NOT NULL,
    weeks        integer GENERATED ALWAYS AS ((period_end - period_start + 1) / 7) STORED,
    PRIMARY KEY (fiscal_year, period_type)
);
INSERT INTO forecast.calendar
SELECT fiscal_year, period_type, period_start, period_end FROM core.fiscal_period WHERE period_type LIKE 'Q_'
UNION ALL VALUES
    (2027, 'Q1', date '2026-11-28', date '2027-03-05'), (2027, 'Q2', date '2027-03-06', date '2027-06-04'),
    (2027, 'Q3', date '2027-06-05', date '2027-09-03'), (2027, 'Q4', date '2027-09-04', date '2027-12-03');

-- as_of_date is when the origin quarter became public: its 10-K/10-Q filing date, or the earnings release
-- date while no such filing exists.
CREATE TABLE forecast.run_origin (
    origin_id     integer PRIMARY KEY,
    purpose       text NOT NULL CHECK (purpose IN ('backtest','holdout','forecast')),
    origin_year   integer NOT NULL,
    origin_period text NOT NULL,
    as_of_date    date NOT NULL,
    spec_sha256   text NOT NULL,
    UNIQUE (origin_year, origin_period)
);

-- Exactly what each origin could see. Reported operating income and the fee stay visible beside the adjusted series.
CREATE TABLE forecast.training_series (
    origin_id                 integer NOT NULL REFERENCES forecast.run_origin,
    fiscal_year               integer NOT NULL,
    period_type               text NOT NULL,
    weeks                     integer NOT NULL,
    revenue                   numeric NOT NULL,
    operating_income_reported numeric NOT NULL,
    termination_fee           numeric,          -- NULL where Adobe reported no such line
    operating_income_adjusted numeric NOT NULL,
    latest_filing_date        date NOT NULL,
    PRIMARY KEY (origin_id, fiscal_year, period_type),
    CHECK (operating_income_adjusted = operating_income_reported + CASE WHEN termination_fee IS NULL THEN 0 ELSE termination_fee END)
);

CREATE TABLE forecast.prediction (
    origin_id      integer NOT NULL REFERENCES forecast.run_origin,
    target         text NOT NULL CHECK (target IN ('revenue','operating_income_adjusted')),
    method         text NOT NULL,
    horizon        integer NOT NULL CHECK (horizon BETWEEN 1 AND 4),
    fiscal_year    integer NOT NULL,
    period_type    text NOT NULL,
    forecast_usd_m numeric,
    invalid_reason text,
    source_status  text NOT NULL DEFAULT 'modelled' CHECK (source_status = 'modelled'),
    PRIMARY KEY (origin_id, target, method, horizon),
    FOREIGN KEY (fiscal_year, period_type) REFERENCES forecast.calendar,
    CHECK ((forecast_usd_m IS NULL) = (invalid_reason IS NOT NULL))
);

CREATE VIEW forecast.evaluation AS
SELECT o.purpose, o.origin_id, o.origin_year, o.origin_period, o.as_of_date, p.target, p.method, p.horizon,
       p.fiscal_year, p.period_type, p.forecast_usd_m, a.actual_usd_m, a.operating_income_reported, a.audit_status,
       p.forecast_usd_m - a.actual_usd_m AS error_usd_m, p.invalid_reason
FROM forecast.prediction p
JOIN forecast.run_origin o USING (origin_id)
JOIN (
    SELECT r.fiscal_year, r.period_type, t.target, t.actual_usd_m, i.value_usd_m AS operating_income_reported, r.audit_status
    FROM core.financial_fact r
    JOIN core.financial_fact i ON (i.metric_code, i.fiscal_year, i.period_type) = ('operating_income', r.fiscal_year, r.period_type)
    JOIN core.financial_fact f ON (f.metric_code, f.fiscal_year, f.period_type) = ('acquisition_termination_fee', r.fiscal_year, r.period_type)
    CROSS JOIN LATERAL (VALUES ('revenue', r.value_usd_m),
        ('operating_income_adjusted', i.value_usd_m + CASE WHEN f.value_usd_m IS NULL THEN 0 ELSE f.value_usd_m END)) t (target, actual_usd_m)
    WHERE r.metric_code = 'revenue'
) a USING (target, fiscal_year, period_type);

CREATE VIEW forecast.accuracy AS
WITH annual AS (
    SELECT purpose, target, method, origin_id, sum(forecast_usd_m) AS f, sum(actual_usd_m) AS a
    FROM forecast.evaluation GROUP BY purpose, target, method, origin_id
    HAVING count(forecast_usd_m) = 4 AND count(actual_usd_m) = 4
)
SELECT purpose, target, method, 'all_horizons' AS scope, count(error_usd_m) AS n, count(invalid_reason) AS invalid,
       sum(abs(error_usd_m)) / sum(abs(actual_usd_m)) FILTER (WHERE error_usd_m IS NOT NULL) AS wape,
       sum(error_usd_m) / sum(abs(actual_usd_m)) FILTER (WHERE error_usd_m IS NOT NULL) AS signed_bias
FROM forecast.evaluation GROUP BY purpose, target, method
UNION ALL
SELECT purpose, target, method, 'horizon_' || horizon, count(error_usd_m), count(invalid_reason),
       sum(abs(error_usd_m)) / sum(abs(actual_usd_m)) FILTER (WHERE error_usd_m IS NOT NULL),
       sum(error_usd_m) / sum(abs(actual_usd_m)) FILTER (WHERE error_usd_m IS NOT NULL)
FROM forecast.evaluation GROUP BY purpose, target, method, horizon
UNION ALL
SELECT purpose, target, method, 'four_quarter', count(*), 0, sum(abs(f - a)) / sum(abs(a)), sum(f - a) / sum(abs(a))
FROM annual GROUP BY purpose, target, method;

CREATE TABLE forecast.selection (
    target        text NOT NULL,
    method        text NOT NULL,
    simplicity    integer NOT NULL,
    backtest_wape numeric,
    invalid       integer NOT NULL,
    selected      boolean NOT NULL,
    decision      text NOT NULL,
    PRIMARY KEY (target, method)
);
CREATE UNIQUE INDEX one_selected_method ON forecast.selection (target) WHERE selected;

-- Historical error range: smallest and largest actual / forecast over the backtest origins, applied to the
-- forecast. The origins overlap, so this is NOT a confidence interval.
CREATE VIEW forecast.fy2027_forecast AS
WITH ratio AS (
    SELECT target, method, 'h' || horizon AS scope, min(actual_usd_m / forecast_usd_m) AS lo, max(actual_usd_m / forecast_usd_m) AS hi
    FROM forecast.evaluation WHERE purpose = 'backtest' GROUP BY target, method, horizon
    UNION ALL
    SELECT target, method, 'year', min(a / f), max(a / f) FROM (
        SELECT target, method, origin_id, sum(actual_usd_m) AS a, sum(forecast_usd_m) AS f
        FROM forecast.evaluation WHERE purpose = 'backtest' GROUP BY 1, 2, 3 HAVING count(forecast_usd_m) = 4) t
    GROUP BY target, method
), future AS (
    SELECT p.target, p.method, p.fiscal_year, p.period_type, 'h' || p.horizon AS scope, c.weeks, p.forecast_usd_m, o.as_of_date
    FROM forecast.prediction p JOIN forecast.run_origin o USING (origin_id) JOIN forecast.calendar c USING (fiscal_year, period_type)
    WHERE o.purpose = 'forecast'
    UNION ALL
    SELECT p.target, p.method, p.fiscal_year, 'FY', 'year', sum(c.weeks), CASE WHEN count(p.forecast_usd_m) = 4 THEN sum(p.forecast_usd_m) END, o.as_of_date
    FROM forecast.prediction p JOIN forecast.run_origin o USING (origin_id) JOIN forecast.calendar c USING (fiscal_year, period_type)
    WHERE o.purpose = 'forecast' GROUP BY 1, 2, 3, o.as_of_date
)
SELECT 'Modelled forecast - not an Adobe forecast' AS label, f.target, f.method, f.fiscal_year, f.period_type, f.weeks,
       f.as_of_date AS training_information_cutoff, f.forecast_usd_m,
       f.forecast_usd_m * r.lo AS historical_error_range_low, f.forecast_usd_m * r.hi AS historical_error_range_high
FROM future f JOIN ratio r USING (target, method, scope);

CREATE VIEW forecast.fy2027_guidance_comparison AS
SELECT f.forecast_usd_m, g.low_usd_m AS adobe_target_low, g.high_usd_m AS adobe_target_high,
       f.forecast_usd_m - (g.low_usd_m + g.high_usd_m) / 2 AS difference_from_midpoint,
       f.forecast_usd_m / ((g.low_usd_m + g.high_usd_m) / 2) - 1 AS difference_pct, g.issued_date, g.accession, g.source_url
FROM forecast.fy2027_forecast f
JOIN plan.external_guidance g ON g.fiscal_year = f.fiscal_year AND g.metric_code = f.target
WHERE f.period_type = 'FY';
