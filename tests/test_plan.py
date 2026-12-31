"""The modelled baseline: no hindsight, independent recalculation, and variance rules."""

import json
from decimal import Decimal

import pytest

from adobe_fpa import pipeline

SHARES = {
    "cost_of_revenue": "CostOfRevenue",
    "research_development": "ResearchAndDevelopmentExpenseSoftwareExcludingAcquiredInProcessCost",
    "sales_marketing": "SellingAndMarketingExpense",
    "general_administrative": "GeneralAndAdministrativeExpense",
}


def baseline(cur, year):
    cur.execute("""SELECT period_type, metric_code, round(value_usd_m, 6) FROM plan.baseline_line
                   WHERE fiscal_year = %s ORDER BY 1, 2""", (year,))
    return cur.fetchall()


def test_foundation_results_are_unchanged_by_planning(conn, cur):
    before = pipeline.fingerprint(conn)
    pipeline.plan(cur)
    assert pipeline.fingerprint(conn) == before


def test_fy2024_baseline_recalculated_independently(cur, payload):
    """Rebuild the full-year baseline from the SEC payload in Python, sharing no code with the SQL."""
    cutoff = "2023-12-01"
    facts = json.loads(payload.read_bytes())["facts"]["us-gaap"]

    def filed(tag, start, end):
        rows = [r for r in facts[tag]["units"]["USD"]
                if r["start"] == start and r["end"] == end and r["filed"] <= cutoff]
        return Decimal(min(rows, key=lambda r: r["filed"])["val"]) / 1_000_000

    y22 = [("2021-12-04", "2022-03-04"), ("2022-03-05", "2022-06-03"), ("2022-06-04", "2022-09-02")]
    y23 = [("2022-12-03", "2023-03-03"), ("2023-03-04", "2023-06-02"), ("2023-06-03", "2023-09-01")]

    def q4_2022(tag):
        return filed(tag, "2021-12-04", "2022-12-02") - filed(tag, "2021-12-04", "2022-09-02")

    revenue = [filed("Revenues", *q) for q in y23]
    growth = 1 + sum(revenue) / sum(filed("Revenues", *q) for q in y22) - 1  # all quarters have 13 weeks
    planned_revenue = sum(revenue) * growth + q4_2022("Revenues") * growth * growth
    trailing_revenue = sum(revenue) + q4_2022("Revenues")
    planned = {m: planned_revenue * (sum(filed(tag, *q) for q in y23) + q4_2022(tag)) / trailing_revenue
               for m, tag in SHARES.items()}
    income = planned_revenue - sum(planned.values()) - 4 * 42  # Q3 FY2023 amortization, read from the 10-Q

    actual = {m: v for p, m, v in baseline(cur, 2024) if p == "FY"}
    for metric, value in {**planned, "revenue": planned_revenue, "operating_income": income}.items():
        assert abs(actual[metric] - value) < Decimal("0.001"), metric


def test_expense_quarters_exclude_the_unfiled_q4(cur):
    """At each cutoff the prior-year Q4 is not public, so the latest four quarters start with the Q4 before it."""
    cur.execute("""SELECT DISTINCT budget_year, fiscal_year, period_type FROM plan.baseline_input
                   WHERE input_role = 'latest_four_quarters' ORDER BY 1, 2, 3""")
    assert cur.fetchall() == [row for y in range(2021, 2027) for row in
                              [(y, y - 2, "Q4"), (y, y - 1, "Q1"), (y, y - 1, "Q2"), (y, y - 1, "Q3")]]


def file_annual_report(cur, filing_date):
    """File a made-up FY2022 10-K with doubled values on the given date, then rebuild the plan."""
    accession = "0000796343-22-999999"
    cur.execute("INSERT INTO raw.filing VALUES (%s, '10-K', %s, 'test')", (accession, filing_date))
    cur.execute("""INSERT INTO raw.reported_fact (accession, taxonomy, tag, period_start, period_end, unit, scale,
                                                  value, source_channel, source_url)
                   SELECT DISTINCT ON (taxonomy, tag) %s, taxonomy, tag, period_start, period_end, unit, scale,
                          value * 2, source_channel, 'test'
                   FROM raw.reported_fact
                   WHERE period_start = '2021-12-04' AND period_end = '2022-12-02' AND dimension = '{}'""", (accession,))
    assert cur.rowcount > 10
    pipeline.plan(cur)


def test_a_filing_one_day_after_the_cutoff_changes_nothing(cur):
    before = baseline(cur, 2023)
    file_annual_report(cur, "2022-12-03")
    assert baseline(cur, 2023) == before


def test_a_filing_on_the_cutoff_is_used(cur):
    """Shows the test above can detect a leak: the same filing one day earlier does change the baseline."""
    before = baseline(cur, 2023)
    file_annual_report(cur, "2022-12-02")
    assert baseline(cur, 2023) != before
    cur.execute("""SELECT count(*) FROM plan.baseline_input WHERE budget_year = 2023
                   AND input_role = 'latest_four_quarters' AND (fiscal_year, period_type) = (2022, 'Q4')""")
    assert cur.fetchone()[0] == 7


def test_missing_input_stops_the_build(cur):
    cur.execute("TRUNCATE core.fact_input, core.segment_fact")
    cur.execute("""DELETE FROM raw.reported_fact WHERE tag = 'PaymentsToAcquirePropertyPlantAndEquipment'
                   AND period_end = '2022-09-02'""")
    assert cur.rowcount > 0
    with pytest.raises(pipeline.DataQualityError, match="baseline input is missing"):
        pipeline.plan(cur)


def test_termination_fee_is_flagged_without_a_percentage(cur):
    cur.execute("""SELECT fiscal_year, baseline_usd_m, actual_usd_m, variance_usd_m, variance_pct, variance_status, direction, review_flag
                   FROM mart.budget_vs_actual
                   WHERE metric_code = 'acquisition_termination_fee' AND period_type = 'FY' AND fiscal_year IN (2021, 2024, 2025)
                   ORDER BY 1""")
    assert cur.fetchall() == [
        (2021, 0, None, None, None, "actual_not_reported", None, "not_assessed"),
        (2024, 0, 1000, 1000, None, "unplanned_item", "unfavourable", "unplanned_item"),
        (2025, 0, 0, 0, None, "zero_both", "none", "not_assessed")]


def test_review_flag_needs_both_thresholds_and_hides_nothing(cur):
    cur.execute("SELECT baseline_usd_m, variance_usd_m, review_flag FROM mart.budget_vs_actual WHERE variance_status = 'measured'")
    rows = cur.fetchall()
    for planned, variance, flag in rows:
        expected = abs(variance) > 25 and abs(variance / planned) > Decimal("0.05")
        assert (flag == "review") == expected
    assert {flag for *_, flag in rows} == {"review", "below_threshold"}
    cur.execute("SELECT count(*) FROM mart.budget_vs_actual")
    assert cur.fetchone()[0] == 6 * 7 * 12


def test_direction_of_costs_and_income(cur):
    cur.execute("""SELECT count(*) FROM mart.budget_vs_actual WHERE variance_usd_m <> 0 AND (direction = 'favourable') <>
                   CASE WHEN metric_code IN ('revenue','gross_profit','operating_income','operating_cash_flow')
                        THEN variance_usd_m > 0 ELSE variance_usd_m < 0 END""")
    assert cur.fetchone()[0] == 0


def test_bridge_signs_and_exact_close(cur):
    cur.execute("""SELECT step, amount_usd_m FROM mart.operating_income_bridge
                   WHERE fiscal_year = 2024 AND period_type = 'FY' ORDER BY step_order""")
    steps = cur.fetchall()
    amounts = dict(steps)
    assert amounts["Acquisition termination fee (unplanned)"] == -1000
    assert amounts["Revenue volume"] > 0  # actual revenue was above the baseline
    assert abs(sum(v for _, v in steps[:-1]) - steps[-1][1]) < Decimal("0.000001")
    assert steps[-1] == ("Actual operating income", 6741)


def test_baseline_is_always_labelled_as_modelled(cur):
    cur.execute("SELECT DISTINCT label FROM mart.budget_vs_actual UNION SELECT DISTINCT label FROM mart.operating_income_bridge")
    assert cur.fetchall() == [("Modelled planning baseline - not an Adobe budget",)]
    cur.execute("SELECT DISTINCT source_status, audit_status FROM plan.baseline_line")
    assert cur.fetchall() == [("modelled", "not_applicable")]
    cur.execute("SELECT count(*) FROM core.financial_fact WHERE source_status = 'modelled'")
    assert cur.fetchone()[0] == 0


def test_planning_forecasts_and_scenarios_are_identical_after_a_rebuild_from_empty(conn, payload):
    before = pipeline.plan_fingerprint(conn), pipeline.forecast_fingerprint(conn), pipeline.scenario_fingerprint(conn)
    pipeline.run(conn, payload, rebuild=True)
    assert (pipeline.plan_fingerprint(conn), pipeline.forecast_fingerprint(conn), pipeline.scenario_fingerprint(conn)) == before
