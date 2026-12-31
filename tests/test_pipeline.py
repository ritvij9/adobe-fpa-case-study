"""The built database: known figures, repeatability, and checks that really fail."""

from decimal import Decimal

import pytest

from adobe_fpa import ingest, pipeline


def test_figures_match_statements_read_directly_from_filings(cur):
    """Expected values were read from Adobe's 10-K statements and release, not from the SEC API."""
    cur.execute("""SELECT fiscal_year, round(revenue), round(operating_income), round(net_income)
                   FROM mart.annual WHERE fiscal_year IN (2019, 2022, 2024, 2025, 2026) ORDER BY 1""")
    assert cur.fetchall() == [
        (2019, 11171, 3268, 2951), (2022, 17606, 6098, 4756), (2024, 21505, 6741, 5560),
        (2025, 23769, 8706, 7130), (2026, 26642, 9428, 7293)]
    cur.execute("SELECT round(operating_cash_flow) FROM mart.annual WHERE fiscal_year = 2026")
    assert abs(cur.fetchone()[0] - 10450) <= 5  # release states "$10.45 billion"


def test_opex_amortization_is_not_the_total_amortization_tag(cur):
    cur.execute("SELECT round(opex_amortization), round(total_intangible_amortization) FROM mart.annual WHERE fiscal_year = 2019")
    assert cur.fetchone() == (175, 402)


def test_termination_fee_only_where_reported(cur):
    cur.execute("SELECT * FROM mart.operating_income_ex_termination_fee WHERE period_type = 'FY'")
    assert cur.fetchall() == [(2024, "FY", 6741, 1000, 7741)]


def test_reported_zero_and_missing_stay_distinct(cur):
    """Adobe files an explicit zero fee for FY2025, but has no such line in FY2019."""
    cur.execute("SELECT acquisition_termination_fee FROM mart.annual WHERE fiscal_year IN (2019, 2025) ORDER BY fiscal_year")
    assert cur.fetchall() == [(None,), (0,)]


def test_audit_and_source_status(cur):
    cur.execute("""SELECT DISTINCT audit_status FROM mart.financial_fact
                   WHERE data_role = 'supplemental' AND value_usd_m IS NOT NULL""")
    assert cur.fetchall() == [("unaudited",)]
    cur.execute("""SELECT count(*) FROM mart.financial_fact
                   WHERE audit_status = 'audited' AND (source_status <> '10-K' OR period_type NOT IN ('Q4', 'FY'))""")
    assert cur.fetchone() == (0,)
    cur.execute("SELECT count(*) FROM mart.financial_fact WHERE value_usd_m IS NOT NULL AND sources IS NULL")
    assert cur.fetchone() == (0,)


def test_no_segments_from_fy2026(cur):
    cur.execute("SELECT max(fiscal_year) FROM mart.segment_annual")
    assert cur.fetchone() == (2025,)


def test_rerun_adds_nothing_and_results_are_identical(conn, cur, payload):
    before = pipeline.fingerprint(conn)
    cur.execute("SELECT count(*) FROM raw.reported_fact")
    rows = cur.fetchone()
    assert pipeline.run(conn, payload) == 0
    cur.execute("SELECT count(*) FROM raw.reported_fact")
    assert cur.fetchone() == rows
    assert pipeline.fingerprint(conn) == before


def test_rebuild_from_empty_is_identical(conn, payload):
    before = pipeline.fingerprint(conn)
    assert pipeline.run(conn, payload, rebuild=True) > 4000
    assert pipeline.fingerprint(conn) == before


@pytest.mark.parametrize("corruption, check", [
    ("UPDATE raw.reported_fact SET value = value + 5000000 WHERE tag = 'CostOfRevenue' AND duration_days > 360", "gross_profit"),
    ("UPDATE raw.reported_fact SET value = value + 5000000 WHERE tag = 'Liabilities'", "balance_sheet"),
    ("UPDATE raw.reported_fact SET value = value + 5 WHERE tag = 'opex_amortization' AND scale = 1000000", "operating_expense_components"),
    ("DELETE FROM raw.reported_fact WHERE tag = 'OtherNonrecurringExpense'", "operating_expense_components"),
    ("UPDATE raw.reported_fact SET value = value + 5000 WHERE dimension <> '{}' AND scale = 1000", "segments_to_consolidated"),
    ("DELETE FROM raw.reported_fact WHERE tag = 'ShareBasedCompensation' AND period_end = '2023-06-02'", "completeness"),
])
def test_checks_catch_corrupted_data(cur, corruption, check):
    cur.execute("TRUNCATE core.fact_input, core.segment_fact")
    cur.execute(corruption)
    assert cur.rowcount > 0
    pipeline.execute_file(cur, "02_core.sql")
    with pytest.raises(pipeline.DataQualityError, match=check):
        pipeline.transform(cur)


def test_contradictory_version_of_a_filed_fact_is_rejected(cur):
    cur.execute("""SELECT accession, taxonomy, tag, period_start::text, period_end::text, unit, value FROM raw.reported_fact
                   WHERE tag = 'Revenues' AND source_channel = 'companyfacts' LIMIT 1""")
    accession, taxonomy, tag, start, end, unit, value = cur.fetchone()
    cur.execute("SELECT accession, form, filing_date::text, url FROM raw.filing WHERE accession = %s", (accession,))
    changed = (accession, taxonomy, tag, ingest.Json({}), start, end, unit, 1, value + Decimal(1), "companyfacts", "test")
    with pytest.raises(ingest.IngestionError, match="two values"):
        ingest.load(cur, cur.fetchall(), [changed])


def file_fy2026_10k(cur, opex_change=0, asset_change=0, amortization=None):
    """File a made-up FY2026 10-K repeating the release, apart from the given changes. Rolled back afterwards."""
    accession = "0000796343-27-999999"
    cur.execute("INSERT INTO raw.filing VALUES (%s, '10-K', '2027-01-15', 'test')", (accession,))
    cur.execute("""SELECT t.tag, m.kind, f.value_usd_m FROM core.financial_fact f
                   JOIN core.metric m USING (metric_code)
                   JOIN core.metric_tag_map t ON t.metric_code = f.metric_code AND t.taxonomy = 'us-gaap'
                   WHERE f.fiscal_year = 2026 AND f.value_usd_m IS NOT NULL AND t.tag <> 'DeferredRevenueCurrent'
                     AND f.period_type = CASE m.kind WHEN 'duration' THEN 'FY' ELSE 'Q4' END""")
    changes = {"GeneralAndAdministrativeExpense": opex_change, "OperatingExpenses": opex_change,
               "OperatingIncomeLoss": -opex_change, "Assets": asset_change, "Liabilities": asset_change}
    facts = [("us-gaap", tag, kind, value + changes.get(tag, 0)) for tag, kind, value in cur.fetchall()]
    if amortization is not None:
        facts.append(("curated", "opex_amortization", "duration", amortization))
    for taxonomy, tag, kind, value in facts:
        cur.execute("""INSERT INTO raw.reported_fact (accession, taxonomy, tag, period_start, period_end, unit, scale,
                                                      value, source_channel, source_url)
                       VALUES (%s, %s, %s, %s, '2026-11-27', 'USD', 1000000, %s, 'curated', 'test')""",
                    (accession, taxonomy, tag, "2025-11-29" if kind == "duration" else None, value))
    pipeline.execute_file(cur, "02_core.sql")
    pipeline.transform(cur)
    cur.execute("SELECT check_name, subject FROM core.dq_result WHERE status = 'warn' ORDER BY 1, 2")
    return cur.fetchall()


def test_10k_warns_until_amortization_is_transcribed(cur):
    assert file_fy2026_10k(cur) == [("amortization_to_transcribe", "FY2026")]


def test_10k_with_amortization_is_complete_and_audited(cur):
    assert file_fy2026_10k(cur, amortization=150) == []
    cur.execute("""SELECT DISTINCT source_status, audit_status FROM mart.financial_fact
                   WHERE fiscal_year = 2026 AND period_type = 'FY' AND metric_code IN ('revenue', 'opex_amortization')""")
    assert cur.fetchall() == [("10-K", "audited")]


def test_10k_differences_from_the_release_are_flagged_not_fatal(cur):
    warnings = file_fy2026_10k(cur, opex_change=5, asset_change=50, amortization=150)
    assert ("release_replaced_by_10k", "FY2026 FY general_administrative") in warnings
    assert ("release_replaced_by_10k", "FY2026 Q4 total_assets") in warnings
    assert {name for name, _ in warnings} == {"release_replaced_by_10k", "q4_against_published"}
