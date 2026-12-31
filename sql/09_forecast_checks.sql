-- Forecast checks. 'fail' aborts the run; 'warn' marks an invalid holdout or future forecast, left blank and reported.
CREATE TABLE forecast.dq_result (
    check_name text NOT NULL,
    subject    text NOT NULL,
    expected   numeric,
    actual     numeric,
    status     text NOT NULL CHECK (status IN ('pass','fail','warn')),
    PRIMARY KEY (check_name, subject)
);

INSERT INTO forecast.dq_result
SELECT c.check_name, format('%s from FY%s %s', o.purpose, o.origin_year, o.origin_period), c.expected, c.actual,
       CASE WHEN c.expected = c.actual THEN 'pass' ELSE 'fail' END
FROM forecast.run_origin o
CROSS JOIN LATERAL (
    SELECT count(*) AS n, count(*) FILTER (WHERE t.latest_filing_date > o.as_of_date) AS late,
           count(*) FILTER (WHERE (t.fiscal_year, t.period_type) > (o.origin_year, o.origin_period)) AS future
    FROM forecast.training_series t WHERE t.origin_id = o.origin_id
) t
CROSS JOIN LATERAL (VALUES
    ('training_filed_by_origin_date', 0, t.late), ('training_ends_at_origin', 0, t.future),
    ('training_has_no_gaps', (o.origin_year - 2019) * 4 + right(o.origin_period, 1)::integer, t.n)
) c (check_name, expected, actual);

INSERT INTO forecast.dq_result
SELECT 'backtest_excludes_fy2026', 'targets and training', 0, count(*), CASE WHEN count(*) = 0 THEN 'pass' ELSE 'fail' END
FROM forecast.run_origin o
WHERE o.purpose = 'backtest' AND (EXISTS (SELECT 1 FROM forecast.prediction p WHERE p.origin_id = o.origin_id AND p.fiscal_year >= 2026)
                               OR EXISTS (SELECT 1 FROM forecast.training_series t WHERE t.origin_id = o.origin_id AND t.fiscal_year >= 2026));

INSERT INTO forecast.dq_result
SELECT 'backtest_origins', 'count', 13, count(*), CASE WHEN count(*) = 13 THEN 'pass' ELSE 'fail' END
FROM forecast.run_origin WHERE purpose = 'backtest';

INSERT INTO forecast.dq_result
SELECT 'one_method_selected', target, 1, count(*) FILTER (WHERE selected), CASE WHEN count(*) FILTER (WHERE selected) = 1 THEN 'pass' ELSE 'fail' END
FROM forecast.selection GROUP BY target;

-- After selection, only the chosen method and the benchmark may be used.
INSERT INTO forecast.dq_result
SELECT 'only_selected_or_benchmark_after_selection', 'holdout and forecast', 0, count(*), CASE WHEN count(*) = 0 THEN 'pass' ELSE 'fail' END
FROM forecast.prediction p JOIN forecast.run_origin o USING (origin_id) JOIN forecast.selection s USING (target, method)
WHERE o.purpose <> 'backtest' AND NOT s.selected AND NOT (o.purpose = 'holdout' AND p.method = 'seasonal_naive');

INSERT INTO forecast.dq_result
SELECT 'forecast_is_valid', format('%s %s %s', o.purpose, p.target, p.method), 4, count(p.forecast_usd_m),
       CASE WHEN count(p.forecast_usd_m) = 4 THEN 'pass' ELSE 'warn' END
FROM forecast.prediction p JOIN forecast.run_origin o USING (origin_id) WHERE o.purpose <> 'backtest'
GROUP BY o.purpose, p.target, p.method;

INSERT INTO forecast.dq_result
SELECT 'fy2027_calendar', 'weeks', 53, sum(weeks), CASE WHEN sum(weeks) = 53 AND max(weeks) FILTER (WHERE period_type = 'Q1') = 14
       AND max(period_end) - min(period_start) + 1 = 53 * 7
       AND min(period_start) = (SELECT max(period_end) + 1 FROM core.fiscal_period) THEN 'pass' ELSE 'fail' END
FROM forecast.calendar WHERE fiscal_year = 2027;
