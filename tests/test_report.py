"""The executive report: figures, labels, evidence, findings, reproducibility and the PDF copy."""

import copy
import csv
import re
import shutil
import subprocess
from collections import Counter
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import pytest

from adobe_fpa import pipeline, report


class Tables(HTMLParser):
    """Rows of cell text for every table, keyed by table id."""

    def __init__(self, page):
        super().__init__()
        self.tables, self.rows, self.cell = {}, None, None
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.rows = self.tables[dict(attrs)["id"]] = []
        elif tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            self.cell = ""

    def handle_data(self, data):
        if self.cell is not None:
            self.cell += data

    def handle_endtag(self, tag):
        if tag in ("td", "th"):
            self.rows[-1].append(self.cell.strip())
            self.cell = None


@pytest.fixture(scope="module")
def data():
    """Loaded once, and the connection closed, so no lock is held while other tests rebuild tables."""
    connection = pipeline.connect()
    try:
        return report.load(connection)
    finally:
        connection.rollback()
        connection.close()


@pytest.fixture(scope="module")
def page(data):
    return report.render(copy.deepcopy(data))


@pytest.fixture(scope="module")
def tables(page):
    return Tables(page).tables


def number(shown):
    value = float(re.sub(r"[^\d.]", "", shown))
    return -value if "−" in shown else value


def visible(page):
    body = page[page.index("<body>"):]
    return unescape(re.sub(r"<title>.*?</title>|<[^>]+>", " ", body, flags=re.S))


# Reproducibility and the committed files


def test_generation_is_deterministic_and_matches_the_committed_html(conn, page):
    assert report.render(report.load(conn)) == page
    assert report.HTML_PATH.read_text(encoding="utf-8") == page


def test_page_needs_nothing_from_the_network(page):
    assert not re.search(r"<script|<link|<img|<iframe|\bsrc=|@import|url\(", page)
    outside = re.sub(r'<a href="https://[^"]+">', "", page)
    assert "http" not in outside


def test_pdf_holds_the_same_content_as_the_html(page):
    tool = shutil.which("pdftotext") or next((str(p) for p in Path("C:/Program Files/Git").glob("*64/bin/pdftotext.exe")), None)
    if tool is None:
        pytest.skip("pdftotext is not installed")
    text = subprocess.run([tool, "-enc", "UTF-8", str(report.PDF_PATH), "-"], capture_output=True, check=True).stdout.decode("utf-8")
    assert re.search(r'id="report-id" class="code">(\w+)<', page)[1] in text

    def tokens(t):
        joined = re.sub(r"(?<=\w)-\s*(?=\w)", "", t)  # pdftotext drops a hyphen where a line breaks
        return Counter(re.findall(r"[A-Za-z]{3,}|[−+]?\$?\d[\d,.]*\d[M%B]?", joined))

    missing = tokens(visible(page)) - tokens(text)
    assert not missing


# Figures


def test_performance_figures_match_reported_facts(cur, tables):
    cur.execute("""SELECT metric_code, fiscal_year, value_usd_m FROM core.financial_fact WHERE period_type = 'FY'""")
    fact = {(c, y): float(v) for c, y, v in cur.fetchall() if v is not None}
    rows = {re.sub(r"\s*(Reported|Derived)$", "", r[0]): r[1:] for r in tables["performance-table"]}
    years = range(2019, 2027)
    for name, code in {"Revenue": "revenue", "Gross profit": "gross_profit", "Total operating expenses": "total_operating_expenses", "General and administrative": "general_administrative",
                       "Operating income, GAAP": "operating_income", "Operating cash flow": "operating_cash_flow", "Capital expenditure": "capital_expenditure"}.items():
        assert [number(v) for v in rows[name]] == [round(fact[code, y]) for y in years]
    fee = lambda y: fact.get(("acquisition_termination_fee", y), 0)  # noqa: E731
    assert [number(v) for v in rows["Adjusted operating income"]] == [round(fact["operating_income", y] + fee(y)) for y in years]
    assert [number(v) for v in rows["Free cash flow"]] == [round(fact["operating_cash_flow", y] - fact["capital_expenditure", y]) for y in years]
    assert [number(v) for v in rows["Operating margin, GAAP"]] == pytest.approx([fact["operating_income", y] / fact["revenue", y] * 100 for y in years], abs=0.051)
    week = {y: fact["revenue", y] / (53 if y == 2021 else 52) for y in years}
    assert [number(v) for v in rows["Growth per week"][1:]] == pytest.approx([(week[y] / week[y - 1] - 1) * 100 for y in years[1:]], abs=0.051)


def test_variances_forecast_and_scenarios_match_the_database(cur, tables):
    cur.execute("""SELECT b.metric_code, b.value_usd_m, a.value_usd_m FROM plan.baseline_line b JOIN core.financial_fact a USING (fiscal_year, period_type, metric_code)
                   WHERE b.fiscal_year = 2026 AND b.period_type = 'FY' AND a.value_usd_m IS NOT NULL""")
    expected = {report.METRICS[c]: (round(b), round(a), round(a - b)) for c, b, a in cur.fetchall()}
    assert {r[0]: tuple(number(v) for v in r[1:4]) for r in tables["variance-2026"][1:]} == expected
    cur.execute("""SELECT target, sum(forecast_usd_m) FROM forecast.prediction JOIN forecast.run_origin USING (origin_id) WHERE purpose = 'forecast' GROUP BY target""")
    totals = {t: round(v) for t, v in cur.fetchall()}
    year = tables["forecast-table"][-1]
    assert (number(year[2]), number(year[4])) == (totals["revenue"], totals["operating_income_adjusted"])
    cur.execute("SELECT scenario, sum(revenue), sum(operating_income) FROM scenario.scenario_line WHERE period_type <> 'FY' GROUP BY scenario")
    assert {r[0]: (number(r[2]), number(r[3])) for r in tables["scenario-table"][1:]} == {s: (round(r), round(i)) for s, r, i in cur.fetchall()}


@pytest.mark.parametrize("break_it", [
    lambda d: d["annual"][3].update(gross_profit=d["annual"][3]["gross_profit"] + 5),
    lambda d: d["annual"][5].update(growth=0.5),
    lambda d: d["bridge"][2].update(amount_usd_m=0.0),
    lambda d: d["fy2027"]["revenue", "Q2"].update(forecast_usd_m=1.0),
    lambda d: d["evidence"]["E02"].update(amount_usd_m=93.0),
    lambda d: d["failed_checks"].append({"check_name": "x", "subject": "y"}),
])
def test_figures_that_do_not_reconcile_stop_the_report(data, break_it):
    changed = copy.deepcopy(data)
    report.validate(changed)
    break_it(changed)
    with pytest.raises(report.ReportError):
        report.validate(changed)


# Labels


def test_every_figure_type_is_labelled(cur, page, tables):
    tags = set(re.findall(r'<span class="tag \w+">(.*?)</span>', page))
    assert tags == {"Reported", "Reported · unaudited", "Derived", "Modelled", "Adobe target"}
    for row in tables["performance-table"][3:]:
        assert row[0].endswith(("Reported", "Derived"))
    cur.execute("SELECT fiscal_year, string_agg(DISTINCT initcap(audit_status), ' / ') FROM core.financial_fact WHERE period_type = 'FY' AND audit_status <> 'not_applicable' GROUP BY 1 ORDER BY 1")
    assert tables["performance-table"][1][1:] == [status for _, status in cur.fetchall()]
    for table in ("forecast-table", "scenario-table", "flex-table", "sensitivity-table", "break-even-table"):
        block = page[page.index(f'<table id="{table}">'):].split("</table>")[0]
        assert ">Modelled</span>" in block.split("</caption>")[0]
        assert "audited" not in block.lower()
    for basis in ("Growth per week =", "Margins =", "Adjusted operating income =", "Free cash flow =", "Variance ="):
        assert basis in visible(page)


def test_baseline_is_never_called_adobes_budget(page):
    text = re.sub(r"\s+", " ", visible(page))
    assert "It is not Adobe’s budget" in text
    assert len(re.findall("budget", text, re.I)) == 2  # the denial and "publishes no such budget"
    assert "not confidence intervals" in text and "not a pre-year-start forecast" in text


# Evidence


@pytest.mark.parametrize("column", ["source_document", "publication_date", "section", "page", "period", "claim", "quote", "source_url"])
def test_incomplete_evidence_is_refused(tmp_path, column):
    with open(report.EVIDENCE_PATH, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    rows[4][column] = " "
    path = tmp_path / "evidence.csv"
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, rows[0])
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(report.ReportError, match=column):
        report.read_evidence(path)


def test_every_citation_and_source_is_traceable(data, page, tables):
    cited = set(re.findall(r'href="#(E\d+)"', page))
    listed = {r[0] for r in tables["evidence"][1:]}
    assert cited <= listed <= set(data["evidence"])
    assert cited == set(data["evidence"])  # nothing collected goes unused
    assert all(e["source_url"].startswith("https://www.adobe.com/") for e in data["evidence"].values())
    with pytest.raises(report.ReportError, match="E99"):
        report.cite(copy.deepcopy(data), "E99")


def test_explanations_follow_the_rule(data):
    """The same G&A variance is fully, partially or not explained depending only on the evidence."""
    d = copy.deepcopy(data)
    assert report.explain(d, 2026, "general_administrative") == ("Fully explained in amount", ["E01", "E02"])
    d["evidence"]["E02"]["amount_usd_m"] = 10.0
    assert report.explain(d, 2026, "general_administrative")[0] == "Partially explained"
    del d["evidence"]["E01"], d["evidence"]["E02"]
    assert report.explain(d, 2026, "general_administrative") == ("Not explained", [])
    assert report.explain(d, 2026, "operating_cash_flow") == ("Not explained", ["E13"])  # context is not an explanation
    d["evidence"]["E12"]["direction"] = "favourable"  # evidence pointing the other way explains nothing
    assert report.explain(d, 2026, "cost_of_revenue")[0] == "Not explained"


# Findings and recommendations


def test_all_findings_currently_hold(data):
    found = report.findings(copy.deepcopy(data))
    assert [f["id"] for f in found if f["supported"]] == ["F1", "F2", "F3", "F4", "F5", "F6"]
    assert all(f["conditions"] for f in found)


def test_a_false_finding_is_withheld_with_its_recommendation(data):
    d = copy.deepcopy(data)
    report.variance(d, 2026, "operating_income")["variance_usd_m"] = 50.0
    text = visible(report.render(d))
    assert "Separate one-off charges" not in text
    assert "Withheld because the current data does not support them: FY2026 operating income missed" in text
    assert "Tie growth in operating expenses" in text


def test_a_legitimate_data_change_flows_through(conn, cur):
    """Raise Adobe's target in the database: the report still builds, and drops what is no longer true."""
    cur.execute("UPDATE plan.external_guidance SET low_usd_m = 29500, high_usd_m = 29700 WHERE fiscal_year = 2027")
    pipeline.make_scenarios(cur)
    d = report.load(conn)
    assert {f["id"] for f in report.findings(d) if not f["supported"]} >= {"F1", "F5"}
    text = re.sub(r"\s+", " ", visible(report.render(d)))
    assert "much slower growth than recent years ." not in text and "Tie growth in operating expenses" not in text
    assert "below the midpoint" in text


def test_no_supported_recommendation_stops_the_report(data, monkeypatch):
    monkeypatch.setattr(report, "recommendations", lambda d, supported: [])
    with pytest.raises(report.ReportError, match="fresh analysis"):
        report.render(copy.deepcopy(data))


def test_recommendations_are_complete_and_external(data, page):
    recs = report.recommendations(copy.deepcopy(data), {"F1", "F2", "F3", "F4", "F5", "F6"})
    assert len(recs) == 4
    assert all(r["needs"] and r["evidence"] and re.search(r"\$\d", r["implication"]) and r["change"] for r in recs)
    assert "do not describe or assume Adobe’s internal plans" in visible(page)
