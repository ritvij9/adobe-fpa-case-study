"""FY2027 scenarios, sensitivities and break-evens, recalculated outside SQL."""

import hashlib
from pathlib import Path

import pytest

from adobe_fpa import forecast, pipeline

SQL = Path(__file__).parents[1] / "sql" / "10_scenario.sql"
RESULTS = "SELECT scenario, period_type, revenue, operating_income FROM scenario.scenario_line WHERE scenario {} 'Guidance-aligned' ORDER BY 1, 2"


def rows(cur, query, *args):
    cur.execute(query, args or None)
    return cur.fetchall()


@pytest.fixture
def base(cur):
    """Base figures taken from the forecast and reported results, not from the scenario schema."""
    cur.execute("""SELECT target, forecast_usd_m FROM forecast.fy2027_forecast WHERE period_type = 'FY'""")
    f = {k: float(v) for k, v in cur.fetchall()}
    cur.execute("""SELECT revenue, operating_income, cost_of_revenue, research_development + sales_marketing + general_administrative,
                          opex_amortization FROM mart.annual WHERE fiscal_year = 2026""")
    revenue, income, cogs, opex, amort = map(float, cur.fetchone())
    scale = (f["revenue"] - f["operating_income_adjusted"]) / (cogs + opex + amort)
    return {"revenue": f["revenue"], "income": f["operating_income_adjusted"], "cogs": cogs * scale, "opex": opex * scale,
            "amort": amort * scale, "zero_growth": revenue / 52 * 53, "revenue_2026": revenue, "income_2026": income}


def income_at(base, growth, flex):
    """Full income statement: no shortcut through changes from base."""
    revenue = base["zero_growth"] * (1 + growth)
    k = revenue / base["revenue"]
    return revenue, revenue - base["cogs"] * k - base["opex"] * (1 + flex * (k - 1)) - base["amort"]


def test_definitions_are_frozen():
    text = SQL.read_text(encoding="utf-8")
    start, end = text.index("-- Definitions"), text.index("\n", text.index("-- Base ---")) + 1
    assert hashlib.sha256(text[start:end].encode()).hexdigest() == "6e001cacee7d6c9898fe325b94ac6259a748a83d8277bcc1296220c1865f1823"


def test_base_is_the_committed_forecast_exactly(cur):
    assert rows(cur, """SELECT period_type, revenue, operating_income FROM scenario.scenario_line WHERE scenario = 'Base' ORDER BY 1""") == rows(
        cur, """SELECT period_type, max(forecast_usd_m) FILTER (WHERE target = 'revenue'),
                       max(forecast_usd_m) FILTER (WHERE target = 'operating_income_adjusted')
                FROM forecast.fy2027_forecast GROUP BY 1 ORDER BY 1""")


def test_scenario_growth_comes_from_reported_history(cur):
    weekly = {fy: float(r) / w for fy, r, w in rows(cur, "SELECT fiscal_year, revenue, weeks FROM mart.annual")}
    growth = {fy: weekly[fy] / weekly[fy - 1] - 1 for fy in range(2020, 2027)}
    slowdown = max(growth[fy - 1] - growth[fy] for fy in range(2021, 2027))
    stored = {s: float(g) for s, g in rows(cur, "SELECT scenario, growth FROM scenario.assumption")}
    assert stored["Upside"] == pytest.approx(growth[2026])
    assert stored["Downside"] == pytest.approx(growth[2026] - slowdown)
    assert stored["Guidance-aligned"] == pytest.approx(28000 / 53 / weekly[2026] - 1)


def test_scenarios_and_every_flex_setting_recalculated(cur, base):
    stored = rows(cur, "SELECT growth, f.opex_flex, revenue, operating_income FROM scenario.flex_comparison f JOIN scenario.assumption USING (scenario)")
    stored += rows(cur, "SELECT growth, opex_flex, revenue, operating_income FROM scenario.sensitivity_grid")
    assert len(stored) == 16 + 24
    for growth, flex, revenue, income in stored:
        assert (float(revenue), float(income)) == pytest.approx(income_at(base, float(growth), float(flex)))


def test_cost_of_revenue_moves_once_and_amortization_never(cur):
    """Same growth, different flex: only flexible operating expenses may differ."""
    out = rows(cur, "SELECT o.* FROM scenario.flex_setting f CROSS JOIN LATERAL scenario.outcome(0.03, f.opex_flex) o ORDER BY f.opex_flex")
    assert len({(r[0], r[1], r[3]) for r in out}) == 1
    assert out[0][1] / out[0][0] == pytest.approx(rows(cur, "SELECT base_cost_of_revenue / base_revenue FROM scenario.driver")[0][0])
    for revenue, cogs, opex, amort, income in out:
        assert float(revenue - cogs - opex - amort) == pytest.approx(float(income))


def test_one_point_sensitivities_and_ranking(cur, base):
    stored = {(d, float(c)): (float(e), r) for d, c, e, r in rows(cur, "SELECT driver, change, income_effect, effect_rank FROM scenario.sensitivity")}
    growth = base["revenue"] / base["zero_growth"] - 1
    for change in (0.01, -0.01):
        effect, rank = stored["Revenue growth per week", change]
        assert effect == pytest.approx(income_at(base, growth + change, 0)[1] - base["income"])
        assert rank == 5
        for driver in ("Cost of revenue share", "R&D share", "Sales and marketing share", "G&A share"):
            assert stored[driver, change] == (pytest.approx(-change * base["revenue"]), 1)


def test_break_even_growth_returns_its_target(cur, base):
    targets = {"FY2026 operating income, per week (53-week equivalent)": base["income_2026"] / 52 * 53,
               "FY2026 operating income, total dollars": base["income_2026"],
               "FY2026 operating margin": base["income_2026"] / base["revenue_2026"]}
    stored = rows(cur, "SELECT target, opex_flex, break_even_growth FROM scenario.break_even")
    assert len(stored) == 12
    for target, flex, growth in stored:
        revenue, income = income_at(base, float(growth), float(flex))
        assert (income / revenue if target.endswith("margin") else income) == pytest.approx(targets[target])


def test_adobe_targets_only_reach_the_guidance_case(cur):
    others, aligned = rows(cur, RESULTS.format("<>")), rows(cur, RESULTS.format("="))
    cur.execute("UPDATE plan.external_guidance SET low_usd_m = 25000, high_usd_m = 25000 WHERE fiscal_year = 2027")
    pipeline.make_scenarios(cur)
    assert rows(cur, RESULTS.format("<>")) == others
    assert rows(cur, RESULTS.format("=")) != aligned


def test_scenarios_are_not_built_on_an_invalid_forecast(cur, monkeypatch):
    original = forecast.damped_ets

    def refuse_latest(y):
        if len(y) == 32:
            raise forecast.InvalidForecast("test")
        return original(y)

    monkeypatch.setitem(forecast.DIRECT, "damped_ets", refuse_latest)
    pipeline.make_forecasts(cur)
    pipeline.make_scenarios(cur)
    assert rows(cur, "SELECT to_regclass('scenario.scenario_line')") == [(None,)]
