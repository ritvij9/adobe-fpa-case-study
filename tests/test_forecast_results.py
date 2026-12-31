"""Stored backtest, selection, FY2026 test and FY2027 forecast."""

import pytest

from adobe_fpa import forecast, pipeline


def rows(cur, query, *args):
    cur.execute(query, args or None)
    return cur.fetchall()


BACKTEST = """SELECT origin_id, target, method, horizon, round(forecast_usd_m, 3), invalid_reason
              FROM forecast.prediction JOIN forecast.run_origin USING (origin_id) WHERE purpose = 'backtest' ORDER BY 1, 2, 3, 4"""
SELECTED = "SELECT target, method, selected, round(backtest_wape, 8) FROM forecast.selection ORDER BY 1, 2"
FY2027 = "SELECT target, period_type, round(forecast_usd_m, 3) FROM forecast.fy2027_forecast ORDER BY 1, 2"


def test_accuracy_recalculated_independently(cur):
    actual = {(fy, q): (float(r), float(o) + float(fee or 0)) for fy, q, r, o, fee in rows(
        cur, "SELECT fiscal_year, period_type, revenue, operating_income, acquisition_termination_fee FROM mart.quarterly")}
    groups, annual = {}, {}
    for purpose, origin, target, method, h, fy, q, f in rows(cur, """
            SELECT purpose, origin_id, target, method, horizon, fiscal_year, period_type, forecast_usd_m
            FROM forecast.prediction JOIN forecast.run_origin USING (origin_id) WHERE purpose <> 'forecast'"""):
        pair = (float(f), actual[fy, q][target != "revenue"])
        for scope in ("all_horizons", f"horizon_{h}"):
            groups.setdefault((purpose, target, method, scope), []).append(pair)
        annual.setdefault((purpose, target, method, origin), []).append(pair)
    for (purpose, target, method, _), pairs in annual.items():
        groups.setdefault((purpose, target, method, "four_quarter"), []).append(tuple(map(sum, zip(*pairs))))
    stored = rows(cur, "SELECT purpose, target, method, scope, n, wape, signed_bias FROM forecast.accuracy")
    assert len(stored) == len(groups)
    for *key, n, wape, bias in stored:
        pairs = groups[tuple(key)]
        total = sum(abs(a) for _, a in pairs)
        assert n == len(pairs)
        assert float(wape) == pytest.approx(sum(abs(f - a) for f, a in pairs) / total)
        assert float(bias) == pytest.approx(sum(f - a for f, a in pairs) / total)


def test_fee_is_excluded_but_reported_income_is_kept(cur):
    assert rows(cur, """SELECT DISTINCT operating_income_reported, termination_fee, operating_income_adjusted
                        FROM forecast.training_series WHERE (fiscal_year, period_type) = (2024, 'Q1')""") == [(907, 1000, 1907)]
    assert rows(cur, """SELECT DISTINCT actual_usd_m, operating_income_reported FROM forecast.evaluation
                        WHERE target = 'operating_income_adjusted' AND (fiscal_year, period_type) = (2024, 'Q1')""") == [(1907, 907)]
    assert rows(cur, """SELECT count(*) FROM forecast.training_series
                        WHERE operating_income_adjusted <> operating_income_reported AND (fiscal_year, period_type) <> (2024, 'Q1')""") == [(0,)]


def test_53_week_years_are_scaled_by_weeks(cur):
    """FY2022 Q1 (13 weeks) from FY2021 Q1 (14 weeks), then the FY2027 calendar and cutoff."""
    value = rows(cur, """SELECT forecast_usd_m FROM forecast.evaluation WHERE (origin_year, origin_period) = (2021, 'Q4')
                         AND target = 'revenue' AND method = 'seasonal_naive' AND horizon = 1""")[0][0]
    assert float(value) == pytest.approx(3905 / 14 * 13, abs=1e-5)
    assert rows(cur, """SELECT period_type, weeks, training_information_cutoff::text FROM forecast.fy2027_forecast
                        WHERE target = 'revenue' ORDER BY 1""") == [
        ("FY", 53, "2026-12-09"), ("Q1", 14, "2026-12-09"), ("Q2", 13, "2026-12-09"), ("Q3", 13, "2026-12-09"), ("Q4", 13, "2026-12-09")]


def test_fy2026_results_cannot_influence_selection(cur):
    """Inflate every FY2026 figure: the backtest and choice must not move, the FY2027 forecast must."""
    before = rows(cur, BACKTEST), rows(cur, SELECTED)
    future = rows(cur, FY2027)
    cur.execute("UPDATE raw.reported_fact SET value = value * 1.3 WHERE period_end > '2025-11-28' AND dimension = '{}'")
    cur.execute("UPDATE core.financial_fact SET value_usd_m = value_usd_m * 1.3 WHERE fiscal_year = 2026 AND value_usd_m IS NOT NULL")
    pipeline.make_forecasts(cur)
    assert (rows(cur, BACKTEST), rows(cur, SELECTED)) == before
    assert rows(cur, FY2027) != future


def test_later_filings_do_not_reach_earlier_origins(cur):
    before = rows(cur, BACKTEST)
    accession = "0000796343-24-999999"
    cur.execute("INSERT INTO raw.filing VALUES (%s, '10-Q', '2024-06-27', 'test')", (accession,))
    cur.execute("""INSERT INTO raw.reported_fact (accession, taxonomy, tag, period_start, period_end, unit, scale, value,
                                                  source_channel, source_url)
                   SELECT DISTINCT ON (tag) %s, taxonomy, tag, period_start, period_end, unit, scale, value * 1.2, source_channel, 'test'
                   FROM raw.reported_fact WHERE tag = 'Revenues' AND (period_start, period_end) = ('2023-12-02', '2024-03-01')""", (accession,))
    assert cur.rowcount == 1
    pipeline.make_forecasts(cur)
    after = rows(cur, BACKTEST)
    cutoff = 2024 * 4 + 1  # origin FY2024 Q2, public on 2024-06-26
    assert [r for r in after if r[0] <= cutoff] == [r for r in before if r[0] <= cutoff]
    assert [r for r in after if r[0] > cutoff] != [r for r in before if r[0] > cutoff]


def test_invalid_ets_is_recorded_and_never_replaced(cur, monkeypatch):
    def refuse(y):
        raise forecast.InvalidForecast("ETS did not converge: test")

    monkeypatch.setitem(forecast.DIRECT, "damped_ets", refuse)
    pipeline.make_forecasts(cur)
    assert rows(cur, "SELECT DISTINCT forecast_usd_m, invalid_reason FROM forecast.prediction WHERE method = 'damped_ets'") == [
        (None, "ETS did not converge: test")]
    assert rows(cur, "SELECT invalid, selected, decision FROM forecast.selection WHERE target = 'revenue' AND method = 'damped_ets'") == [
        (52, False, "disqualified: 52 invalid backtest forecasts")]
    assert rows(cur, "SELECT method FROM forecast.selection WHERE target = 'revenue' AND selected") == [("seasonal_growth",)]


def test_an_invalid_future_forecast_is_blank_and_warned(cur, monkeypatch):
    original = forecast.damped_ets

    def refuse_latest(y):
        if len(y) == 32:
            raise forecast.InvalidForecast("ETS seasonal estimates unstable: test")
        return original(y)

    monkeypatch.setitem(forecast.DIRECT, "damped_ets", refuse_latest)
    pipeline.make_forecasts(cur)
    assert rows(cur, "SELECT DISTINCT forecast_usd_m FROM forecast.fy2027_forecast") == [(None,)]
    assert rows(cur, "SELECT count(*) FROM forecast.dq_result WHERE status = 'warn'") == [(2,)]


def test_guidance_is_only_compared(cur):
    before = rows(cur, FY2027)
    cur.execute("UPDATE plan.external_guidance SET low_usd_m = 1, high_usd_m = 2 WHERE fiscal_year = 2027")
    assert rows(cur, FY2027) == before
    assert rows(cur, "SELECT count(*) FROM forecast.fy2027_guidance_comparison") == [(1,)]
