"""Selection and derivation rules, on synthetic facts for a period with no other data."""

from decimal import Decimal

import pytest

START, Q1, H1, M9, FY = "2025-11-29", "2026-02-27", "2026-05-29", "2026-08-28", "2026-11-27"


@pytest.fixture
def add(cur):
    """Empty the raw layer (rolled back afterwards) and return a helper that files one fact."""
    cur.execute("TRUNCATE raw.reported_fact, raw.filing CASCADE")
    count = 0

    def _add(value, end, start=START, tag="Revenues", form="10-Q", filed="2026-03-01", unit="USD",
             dimension="{}", scale=1_000_000, taxonomy="us-gaap"):
        nonlocal count
        count += 1
        accession = f"0000000000-26-{count:06d}"
        cur.execute("INSERT INTO raw.filing VALUES (%s, %s, %s, 'test')", (accession, form, filed))
        cur.execute("""INSERT INTO raw.reported_fact (accession, taxonomy, tag, dimension, period_start, period_end,
                                                      unit, scale, value, source_channel, source_url)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'curated', 'test')""",
                    (accession, taxonomy, tag, dimension, start, end, unit, scale, value))
    return _add


def fact(cur, period, metric="revenue", as_of="infinity"):
    cur.execute("""SELECT value_usd_m, source_status, audit_status, selection_reason FROM core.facts_as_of(%s)
                   WHERE metric_code = %s AND fiscal_year = 2026 AND period_type = %s""", (as_of, metric, period))
    return cur.fetchone()


def test_rounded_comparative_does_not_replace_the_original(cur, add):
    add(100_400, Q1, scale=1000)
    add(100, Q1, filed="2027-03-01")
    assert fact(cur, "Q1")[0] == Decimal("100.4")


def test_material_revision_uses_latest_but_history_is_queryable(cur, add):
    add(100, Q1)
    add(110, Q1, filed="2027-03-01")
    value, _, _, reason = fact(cur, "Q1")
    assert value == 110 and reason.startswith("revised")
    assert fact(cur, "Q1", as_of="2026-12-31")[0] == 100


@pytest.mark.parametrize("wrong", [
    {"unit": "EUR"},
    {"dimension": '{"segment": "Digital Media"}'},
    {"start": "2025-12-06"},
    {"end": "2026-02-28"},
    {"tag": "SalesRevenueNet"},
])
def test_later_fact_with_a_different_context_is_never_selected(cur, add, wrong):
    add(100, Q1)
    add(**{"value": 999, "end": Q1, "filed": "2027-03-01", **wrong})
    assert fact(cur, "Q1")[0] == 100


def test_cash_flow_quarters_are_derived_from_year_to_date(cur, add):
    tag = "NetCashProvidedByUsedInOperatingActivities"
    for value, end, form in [(10, Q1, "10-Q"), (25, H1, "10-Q"), (45, M9, "10-Q"), (70, FY, "10-K")]:
        add(value, end, tag=tag, form=form)
    values = [fact(cur, p, "operating_cash_flow") for p in ("Q1", "Q2", "Q3", "Q4", "FY")]
    assert [v[0] for v in values] == [10, 15, 20, 25, 70]
    assert [v[1] for v in values] == ["10-Q", "derived", "derived", "derived", "10-K"]
    assert [v[2] for v in values] == ["unaudited"] * 4 + ["audited"]


def test_missing_input_leaves_the_quarter_missing_not_zero(cur, add):
    add(70, FY, form="10-K")
    assert fact(cur, "Q4")[:3] == (None, "not_reported", "not_applicable")


def test_annual_report_supersedes_earnings_release(cur, add):
    add(75, M9)
    add(100, FY, form="8-K", filed="2026-12-09")
    add(25, FY, start="2026-08-29", form="8-K", filed="2026-12-09")
    assert fact(cur, "FY")[:3] == (100, "earnings_release", "unaudited")
    assert fact(cur, "Q4")[:2] == (25, "earnings_release")
    add(103, FY, form="10-K", filed="2027-01-15")
    assert fact(cur, "FY")[:3] == (103, "10-K", "audited")
    assert fact(cur, "Q4")[:2] == (28, "derived")
    assert fact(cur, "FY", as_of="2026-12-31")[0] == 100


def test_balance_sheet_items_are_never_subtracted(cur, add):
    add(500, M9, start=None, tag="Assets")
    assert fact(cur, "Q3", "total_assets")[0] == 500
    assert fact(cur, "Q4", "total_assets")[0] is None
