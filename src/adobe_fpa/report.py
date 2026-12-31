"""Write the executive report: reports/adobe_fpa_report.html (canonical) and a PDF copy.

    uv run python -m adobe_fpa.report          # HTML and PDF
    uv run python -m adobe_fpa.report --html   # HTML only

The report only reads the database. Every figure comes from a query or from data/evidence/report_evidence.csv.
Three rules keep it honest when the data changes:
  - Figures that do not reconcile, or evidence that is incomplete, stop the run (ReportError).
  - Words such as "above" and "below" are chosen from the sign of the number.
  - Each finding lists the conditions it depends on. If one is false the finding is withheld, named as withheld in the
    report, and so is every recommendation that rests on it.
"""

import argparse
import csv
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from datetime import date
from html import escape
from pathlib import Path

from adobe_fpa import pipeline
from adobe_fpa.forecast_spec import SPEC_HASH

ROOT = Path(__file__).parents[2]
HTML_PATH = ROOT / "reports" / "adobe_fpa_report.html"
PDF_PATH = ROOT / "reports" / "adobe_fpa_report.pdf"
EVIDENCE_PATH = ROOT / "data" / "evidence" / "report_evidence.csv"
EDGE_PATHS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]

METRICS = {
    "revenue": "Revenue", "cost_of_revenue": "Cost of revenue", "gross_profit": "Gross profit",
    "research_development": "Research and development", "sales_marketing": "Sales and marketing",
    "general_administrative": "General and administrative", "opex_amortization": "Amortization",
    "acquisition_termination_fee": "Acquisition termination fee", "total_operating_expenses": "Total operating expenses",
    "operating_income": "Operating income (GAAP)", "operating_cash_flow": "Operating cash flow", "capital_expenditure": "Capital expenditure",
}
TARGETS = {"revenue": "Revenue", "operating_income_adjusted": "Adjusted operating income"}
METHODS = {"seasonal_naive": "Seasonal naive (benchmark)", "seasonal_growth": "Seasonal with recent growth", "log_trend_seasonal": "Log trend with seasonality",
           "damped_ets": "Damped ETS", "revenue_x_margin": "Revenue forecast × margin"}
EVIDENCE_REQUIRED = ("evidence_id", "fiscal_year", "period", "metric_codes", "kind", "claim", "quote", "source_document",
                     "publication_date", "section", "page", "source_url")


class ReportError(Exception):
    """The report would be wrong or unsupported, so nothing is written."""


# Data ------------------------------------------------------------------------------------------------------


def read_evidence(path: Path = EVIDENCE_PATH) -> dict[str, dict]:
    """Primary-source evidence by id. Incomplete evidence is refused."""
    evidence = {}
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            missing = [c for c in EVIDENCE_REQUIRED if not (row.get(c) or "").strip()]
            if missing:
                raise ReportError(f"evidence {row.get('evidence_id')} has no {', '.join(missing)}")
            if row["kind"] not in ("charge", "driver", "context", "scope", "target"):
                raise ReportError(f"evidence {row['evidence_id']} has unknown kind {row['kind']}")
            if row["kind"] in ("charge", "driver") and row["direction"] not in ("favourable", "unfavourable"):
                raise ReportError(f"evidence {row['evidence_id']} needs a direction")
            if row["kind"] == "charge" and not row["amount_usd_m"]:
                raise ReportError(f"evidence {row['evidence_id']} needs an amount")
            if row["evidence_id"] in evidence:
                raise ReportError(f"evidence {row['evidence_id']} is repeated")
            date.fromisoformat(row["publication_date"])
            row["fiscal_year"] = int(row["fiscal_year"])
            row["metric_codes"] = row["metric_codes"].split(";")
            for column in ("amount_usd_m", "amount_high_usd_m"):
                row[column] = float(row[column]) if row[column] else None
            evidence[row["evidence_id"]] = row
    return evidence


def fetch(cur, query: str) -> list[dict]:
    cur.execute(query)
    names = [c[0] for c in cur.description]
    return [{n: float(v) if hasattr(v, "as_tuple") else v for n, v in zip(names, row)} for row in cur.fetchall()]


def load(conn) -> dict:
    """Read everything the report shows, then check that it reconciles."""
    d = {"evidence": read_evidence()}
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('scenario.scenario_line')")
        if cur.fetchone()[0] is None:
            raise ReportError("the scenarios are missing: run the pipeline first")
        d["failed_checks"] = fetch(cur, """SELECT check_name, subject FROM (
            SELECT check_name, subject, status FROM core.dq_result UNION ALL SELECT check_name, subject, status FROM plan.dq_result
            UNION ALL SELECT check_name, subject, status FROM forecast.dq_result UNION ALL SELECT check_name, subject, status FROM scenario.dq_result) c
            WHERE status = 'fail'""")
        d["annual"] = fetch(cur, """SELECT a.*, h.growth, h.income AS operating_income_adjusted FROM mart.annual a
                                    LEFT JOIN scenario.history h USING (fiscal_year) ORDER BY fiscal_year""")
        d["status"] = {(r["fiscal_year"], r["metric_code"]): r for r in fetch(cur, """SELECT fiscal_year, metric_code, source_status, audit_status
                                    FROM core.financial_fact WHERE period_type = 'FY'""")}
        d["variance"] = fetch(cur, "SELECT * FROM mart.budget_vs_actual WHERE period_type LIKE 'Q_' OR period_type = 'FY' ORDER BY fiscal_year, period_type, metric_code")
        d["bridge"] = fetch(cur, "SELECT * FROM mart.operating_income_bridge WHERE period_type = 'FY' ORDER BY fiscal_year, step_order")
        d["threshold"] = fetch(cur, "SELECT pct, usd_m FROM plan.review_threshold")[0]
        d["accuracy"] = {(r["purpose"], r["target"], r["method"], r["scope"]): r for r in fetch(cur, "SELECT * FROM forecast.accuracy")}
        d["selection"] = fetch(cur, "SELECT * FROM forecast.selection ORDER BY target DESC, simplicity")
        d["fy2027"] = {(r["target"], r["period_type"]): r for r in fetch(cur, "SELECT * FROM forecast.fy2027_forecast")}
        d["guidance_2027"] = fetch(cur, "SELECT * FROM forecast.fy2027_guidance_comparison")[0]
        d["guidance"] = fetch(cur, "SELECT * FROM mart.guidance_comparison ORDER BY fiscal_year")
        d["scenarios"] = fetch(cur, "SELECT * FROM scenario.summary ORDER BY display_order")
        d["scenario_lines"] = fetch(cur, "SELECT * FROM scenario.scenario_line")
        d["flex"] = {(r["scenario"], r["opex_flex"]): r for r in fetch(cur, "SELECT * FROM scenario.flex_comparison")}
        d["sensitivity"] = fetch(cur, "SELECT * FROM scenario.sensitivity WHERE change > 0 ORDER BY effect_of_largest_move DESC")
        d["break_even"] = {(r["target"], r["opex_flex"]): r for r in fetch(cur, "SELECT * FROM scenario.break_even")}
        d["margin"] = fetch(cur, "SELECT * FROM scenario.guidance_margin_comparison")[0]
        d["driver"] = fetch(cur, "SELECT * FROM scenario.driver")[0]
        d["reference"] = {r["item"]: r["value"] for r in fetch(cur, "SELECT item, value FROM scenario.adobe_reference")}
        d["latest_filing"] = fetch(cur, "SELECT max(filing_date) AS d FROM raw.filing")[0]["d"]
        cur.execute("SELECT count(DISTINCT origin_id) FROM forecast.run_origin WHERE purpose = 'backtest'")
        d["origins"] = cur.fetchone()[0]
    d["fingerprints"] = {"Data foundation": pipeline.fingerprint(conn), "Planning baseline": pipeline.plan_fingerprint(conn),
                         "Forecast": pipeline.forecast_fingerprint(conn), "Scenarios": pipeline.scenario_fingerprint(conn), "Forecast specification": SPEC_HASH}
    validate(d)
    return d


def validate(d: dict) -> None:
    """Stop on anything that does not reconcile. Totals are recalculated here, not taken from the database's own checks."""
    problems = [f"failed check {r['check_name']} {r['subject']}" for r in d["failed_checks"]]

    def same(name, a, b, tolerance=0.01):
        if a is None or b is None or abs(a - b) > tolerance:
            problems.append(f"{name}: {a} is not {b}")

    previous = None
    for y in d["annual"]:
        fy, fee = y["fiscal_year"], y["acquisition_termination_fee"] or 0
        same(f"FY{fy} gross profit", y["gross_profit"], y["revenue"] - y["cost_of_revenue"], 1)
        same(f"FY{fy} operating income", y["operating_income"], y["gross_profit"] - y["total_operating_expenses"], 1)
        same(f"FY{fy} adjusted operating income", y["operating_income_adjusted"], y["operating_income"] + fee)
        if previous:
            same(f"FY{fy} growth", y["growth"], y["revenue"] / y["weeks"] / (previous["revenue"] / previous["weeks"]) - 1, 1e-9)
        previous = y
    for fy in {r["fiscal_year"] for r in d["bridge"]}:
        steps = [r for r in d["bridge"] if r["fiscal_year"] == fy]
        same(f"FY{fy} bridge", sum(r["amount_usd_m"] for r in steps if r["step_type"] != "actual"), steps[-1]["amount_usd_m"])
    base = next(s for s in d["scenarios"] if s["scenario"] == "Base")
    for target, field in (("revenue", "revenue"), ("operating_income_adjusted", "operating_income")):
        same(f"FY2027 {target} quarters", sum(d["fy2027"][target, f"Q{q}"]["forecast_usd_m"] for q in range(1, 5)), d["fy2027"][target, "FY"]["forecast_usd_m"])
        same(f"base scenario {target}", base[field], d["fy2027"][target, "FY"]["forecast_usd_m"], 0)
    ev = d["evidence"]
    same("E01 against the scenario inputs", ev["E01"]["amount_usd_m"], d["reference"]["fy2026_goodwill_impairment"])
    same("E02 against the scenario inputs", ev["E02"]["amount_usd_m"], d["reference"]["fy2026_loss_contingency"])
    same("E03 against the scenario inputs", ev["E03"]["amount_usd_m"], d["reference"]["fy2026_restructuring"])
    original = next(g for g in d["guidance"] if g["fiscal_year"] == 2026)
    same("E07 against the stored target", ev["E07"]["amount_usd_m"], original["adobe_target_low"])
    same("E07 against the stored target", ev["E07"]["amount_high_usd_m"], original["adobe_target_high"])
    if problems:
        raise ReportError("The report does not reconcile; nothing was written:\n  " + "\n  ".join(problems))


def variance(d: dict, fy: int, metric: str, period: str = "FY") -> dict:
    return next(r for r in d["variance"] if (r["fiscal_year"], r["metric_code"], r["period_type"]) == (fy, metric, period))


def explain(d: dict, fy: int, metric: str) -> tuple[str, list[str]]:
    """How far the evidence goes for a full-year variance, decided by rule.

    Fully explained in amount: charges Adobe disclosed in that line and year, in the same direction, cover the variance.
    Partially explained: smaller charges, or drivers Adobe names. Drivers compare with the prior year, not with the baseline.
    Not explained: neither.
    """
    row = variance(d, fy, metric)
    if row["variance_usd_m"] is None or row["direction"] == "none":
        return "No variance", []
    hits = [e for e in d["evidence"].values() if e["fiscal_year"] == fy and metric in e["metric_codes"]
            and e["kind"] in ("charge", "driver") and e["direction"] == row["direction"]]
    charges = sum(e["amount_usd_m"] for e in hits if e["kind"] == "charge")
    context = [e["evidence_id"] for e in d["evidence"].values() if e["fiscal_year"] == fy and metric in e["metric_codes"] and e["kind"] == "context"]
    if charges >= abs(row["variance_usd_m"]):
        return "Fully explained in amount", [e["evidence_id"] for e in hits if e["kind"] == "charge"]
    if hits:
        return "Partially explained", [e["evidence_id"] for e in hits]
    return "Not explained", context


# Formatting ------------------------------------------------------------------------------------------------


def m(value, sign=False) -> str:
    if value is None:
        return "n/r"
    value = round(value) + 0
    text = f"${abs(value):,}M"
    return ("−" if value < 0 else "+" if sign and value > 0 else "") + text


def pct(value, digits=1, sign=False) -> str:
    if value is None:
        return "n/a"
    value = round(value * 100, digits) + 0
    return ("−" if value < 0 else "+" if sign and value > 0 else "") + f"{abs(value):.{digits}f}%"


def side(value) -> str:
    return "above" if value > 0 else "below" if value < 0 else "equal to"


def tag(kind: str) -> str:
    return f'<span class="tag {kind.split()[0].lower()}">{escape(kind)}</span>'


def cite(d: dict, *ids: str) -> str:
    """Links to the evidence table. An unknown id is an error, so no claim can cite evidence that does not exist."""
    for i in ids:
        if i not in d["evidence"]:
            raise ReportError(f"evidence {i} is cited but does not exist")
        d.setdefault("cited", set()).add(i)
    return " ".join(f'<a class="cite" href="#{i}">[{i}]</a>' for i in ids)


def table(id_: str, head: list[str], rows: list[list[str]], caption: str, wide=False, text_columns=(0,), extra_class="") -> str:
    def cell(tag_, i, value):
        css = ' class="t"' if i in text_columns else ""
        return f"<{tag_}{css}>{value}</{tag_}>"
    body = "\n".join("<tr>" + "".join(cell("th" if i == 0 else "td", i, v) for i, v in enumerate(r)) + "</tr>" for r in rows)
    header = "".join(cell("th", i, h) for i, h in enumerate(head))
    return (f'<div class="scroll{" wide" if wide else ""} {extra_class}" tabindex="0" role="region" aria-label="{escape(re.sub("<.*?>", "", caption))}"><table id="{id_}"><caption><span>{caption}</span></caption>'
            f"<thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>")


# Charts: plain SVG, drawn 480 units wide so text stays readable on a phone ---------------------------------


def figure(title: str, note: str, svg: str) -> str:
    return f"<figure><figcaption><b>{title}</b><span>{note}</span></figcaption>{svg}</figure>"


def svg(height: int, label: str, body: list[str]) -> str:
    return f'<svg viewBox="0 0 480 {height}" role="img" aria-label="{escape(label)}">' + "".join(body) + "</svg>"


def text(x, y, value, anchor="start", css="") -> str:
    return f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}"{f" class={chr(34)}{css}{chr(34)}" if css else ""}>{escape(str(value))}</text>'


def bar(x, y, w, h, css, tip, end="right") -> str:
    """A bar with rounded corners at the data end only."""
    r = min(4, w / 2, h / 2)
    path = {"right": f"M{x:.1f} {y:.1f}h{w - r:.1f}a{r:.1f} {r:.1f} 0 0 1 {r:.1f} {r:.1f}v{h - 2 * r:.1f}a{r:.1f} {r:.1f} 0 0 1 {-r:.1f} {r:.1f}h{r - w:.1f}z",
            "left": f"M{x + w:.1f} {y:.1f}h{r - w:.1f}a{r:.1f} {r:.1f} 0 0 0 {-r:.1f} {r:.1f}v{h - 2 * r:.1f}a{r:.1f} {r:.1f} 0 0 0 {r:.1f} {r:.1f}h{w - r:.1f}z",
            "top": f"M{x:.1f} {y + h:.1f}v{r - h:.1f}a{r:.1f} {r:.1f} 0 0 1 {r:.1f} {-r:.1f}h{w - 2 * r:.1f}a{r:.1f} {r:.1f} 0 0 1 {r:.1f} {r:.1f}v{h - r:.1f}z"}[end]
    return f'<path class="{css}" d="{path}"><title>{escape(tip)}</title></path>'


def columns(label: str, items: list[tuple[str, float, str, str]]) -> str:
    """items: axis label, value, printed value, css class."""
    top, base, step = 24, 196, 464 / len(items)
    peak = max(v for _, v, _, _ in items)
    out = [f'<line class="axis" x1="8" x2="472" y1="{base}" y2="{base}"/>']
    for i, (name, value, shown, css) in enumerate(items):
        h, cx = value / peak * (base - top), 8 + step * (i + 0.5)
        out += [bar(cx - 12, base - h, 24, h, css, f"{name.replace('|', ' ')}: {shown}", "top"), text(cx, base - h - 7, shown, "middle", "v")]
        out += [text(cx, base + 17 + 14 * k, part, "middle") for k, part in enumerate(name.split("|"))]
    return svg(236, label, out)


def diverging(label: str, items: list[tuple[str, float]]) -> str:
    """Horizontal effects either side of zero. Blue raises operating income, red lowers it."""
    span = max(abs(v) for _, v in items) or 1
    zero, scale, out = 326, 92 / span, []
    for i, (name, value) in enumerate(items):
        y = 8 + i * 30
        out.append(text(0, y + 13, name))
        w = abs(value) * scale
        if round(value):
            out.append(bar(zero if value > 0 else zero - w, y, w, 18, "pos" if value > 0 else "neg", f"{name}: {m(value, True)}", "right" if value > 0 else "left"))
        out.append(text(zero + w + 6 if value >= 0 else zero - w - 6, y + 13, m(value, True) if round(value) else "$0M", "start" if value >= 0 else "end", "v"))
    height = 8 + len(items) * 30
    out.insert(0, f'<line class="axis" x1="{zero}" x2="{zero}" y1="2" y2="{height - 4}"/>')
    return svg(height, label, out)


def ranges(label: str, items: list[tuple[str, float, float | None, float | None, str]]) -> str:
    """Dots with optional low-high lines on a shared dollar axis that does not start at zero, so no bars are used."""
    values = [v for _, v, low, high, _ in items for v in (v, low, high) if v is not None]
    low, high = min(values) // 1000 * 1000, -(-max(values) // 1000) * 1000
    x = lambda v: 176 + (v - low) / (high - low) * 280  # noqa: E731
    bottom, out = len(items) * 44 + 6, []
    for tick in range(int(low), int(high) + 1, 1000):
        out += [f'<line class="grid" x1="{x(tick):.1f}" x2="{x(tick):.1f}" y1="4" y2="{bottom}"/>', text(x(tick), bottom + 18, f"${tick / 1000:.0f}B", "middle")]
    for i, (name, value, lo, hi, css) in enumerate(items):
        y = 28 + i * 44
        out.append(text(0, y + 4, name))
        if lo is not None:
            out.append(f'<line class="range {css}" x1="{x(lo):.1f}" x2="{x(hi):.1f}" y1="{y}" y2="{y}"><title>{escape(name)}: {m(lo)} to {m(hi)}</title></line>')
        out += [f'<circle class="{css}" cx="{x(value):.1f}" cy="{y}" r="6"><title>{escape(name)}: {m(value)}</title></circle>', text(x(value), y - 11, m(value), "middle", "v")]
    return svg(bottom + 26, label, out)


def bars(label: str, items: list[tuple[str, float]]) -> str:
    peak, out = max(v for _, v in items), []
    for i, (name, value) in enumerate(items):
        y, w = 8 + i * 30, value / peak * 200
        out += [text(0, y + 13, name), bar(190, y, w, 18, "pos", f"{name}: {m(value)}"), text(196 + w, y + 13, m(value), "start", "v")]
    return svg(8 + len(items) * 30, label, out)


# Findings and recommendations ------------------------------------------------------------------------------


def findings(d: dict) -> list[dict]:
    """Hypotheses with the conditions each depends on. One false condition withholds the finding."""
    g, c = d["driver"]["guidance_growth"], lambda *ids: cite(d, *ids)
    recent = [y["growth"] for y in d["annual"][-4:]]
    first, last = d["annual"][-4]["fiscal_year"], d["annual"][-1]["fiscal_year"]
    rev, inc = variance(d, 2026, "revenue"), variance(d, 2026, "operating_income")
    charges = sum(d["evidence"][i]["amount_usd_m"] for i in ("E01", "E02", "E03"))
    s = d["sensitivity"]
    growth_row = next(r for r in s if r["driver"].startswith("Revenue growth"))
    others = [r for r in s if r is not growth_row]
    chosen = {r["target"]: r["method"] for r in d["selection"] if r["selected"]}
    acc = lambda purpose, target, method: d["accuracy"][purpose, target, method, "all_horizons"]["wape"]  # noqa: E731
    gm, gd, base = d["margin"], d["guidance_2027"], d["fy2027"]["revenue", "FY"]
    cost = [variance(d, 2026, "cost_of_revenue", f"Q{q}") for q in range(1, 5)]
    out = [
        dict(id="F1", title="Adobe’s FY2027 target implies much slower growth than recent years",
             body=f"Revenue per week grew by between {pct(min(recent))} and {pct(max(recent))} in each year from FY{first} to FY{last}. The midpoint of Adobe’s FY2027 revenue target implies {pct(g)}. "
                  f"Adobe also expects recurring revenue growth of approximately 3%. {c('E25')}",
             conditions=[("The target’s implied growth is less than half the slowest of the last four years", g < min(recent) / 2),
                         ("Growth was positive in each of the last four years", min(recent) > 0)]),
        dict(id="F2", title="FY2026 operating income missed the modelled baseline by less than its identified charges",
             body=f"Revenue was {m(abs(rev['variance_usd_m']))} {side(rev['variance_usd_m'])} the modelled baseline and GAAP operating income {m(abs(inc['variance_usd_m']))} {side(inc['variance_usd_m'])} it. "
                  f"Adobe disclosed {m(charges)} of goodwill impairment, loss contingency and restructuring charges. {c('E01', 'E02', 'E03')} "
                  f"Without them, operating income would have been {m(abs(inc['variance_usd_m'] + charges))} {side(inc['variance_usd_m'] + charges)} the baseline.",
             conditions=[("FY2026 revenue was above the baseline", rev["variance_usd_m"] > 0), ("FY2026 operating income was below the baseline", inc["variance_usd_m"] < 0),
                         ("Identified charges are at least as large as the shortfall", charges >= -inc["variance_usd_m"])]),
        dict(id="F3", title="Revenue growth has been the largest swing factor",
             body=f"One percentage point of growth is worth {m(growth_row['income_effect'])} of modelled FY2027 operating income, less than one point of any cost share ({m(abs(others[0]['income_effect']))}). "
                  f"But growth has moved up to {growth_row['largest_annual_move'] * 100:.1f} points in a year, worth {m(growth_row['effect_of_largest_move'])}. The largest move in any cost share was worth {m(max(r['effect_of_largest_move'] for r in others))}.",
             conditions=[("Growth’s largest yearly move is worth more than any cost share’s", growth_row["effect_of_largest_move"] > max(r["effect_of_largest_move"] for r in others)),
                         ("One point of growth is worth less than one point of any cost share", growth_row["income_effect"] < min(abs(r["income_effect"]) for r in others))]),
        dict(id="F4", title="At Adobe’s revenue target, its margin target needs lower costs than the model carries",
             body=f"With operating expenses held at base dollars, Adobe’s target revenue gives a modelled operating margin of {pct(gm['scenario_margin'])}. Adobe’s GAAP target is {pct(gm['adobe_gaap_margin_target'])}. {c('E26')} "
                  f"The gap is {m(gm['income_gap'])}, or {m(gm['gap_after_charges'])} after removing the FY2026 charges that the base carries forward.",
             conditions=[("The modelled margin is below Adobe’s target", gm["scenario_margin"] < gm["adobe_gaap_margin_target"]),
                         ("A gap remains after removing the carried charges", gm["gap_after_charges"] > 0)]),
        dict(id="F5", title="The forecasting methods beat the benchmark, but they extend past growth",
             body=f"The revenue method’s average error (WAPE) was {pct(acc('backtest', 'revenue', chosen['revenue']))} in the backtest and {pct(acc('holdout', 'revenue', chosen['revenue']))} in FY2026, against {pct(acc('backtest', 'revenue', 'seasonal_naive'))} and "
                  f"{pct(acc('holdout', 'revenue', 'seasonal_naive'))} for the benchmark. Its FY2027 forecast is {pct(gd['difference_pct'])} above the midpoint of Adobe’s target, and the whole target range sits below the historical error range.",
             conditions=[(f"The selected {TARGETS[t].lower()} method beats the benchmark in the {name}", acc(p, t, chosen[t]) < acc(p, t, "seasonal_naive"))
                         for t in TARGETS for p, name in (("backtest", "backtest"), ("holdout", "FY2026 test"))]
             + [("Adobe’s target range is below the forecast’s historical error range", gd["adobe_target_high"] < base["historical_error_range_low"])]),
        dict(id="F6", title="Cost of revenue moved above the modelled baseline during FY2026",
             body=f"The variance went from {pct(cost[0]['variance_pct'], sign=True)} in Q1 to {pct(cost[1]['variance_pct'], sign=True)}, {pct(cost[2]['variance_pct'], sign=True)} and {pct(cost[3]['variance_pct'], sign=True)} in Q4. "
                  f"Adobe names hosting and data center costs as the largest driver of higher subscription cost through Q3. {c('E12')} That compares with the prior year, not with this baseline.",
             conditions=[("The variance rose in every quarter", all(a["variance_pct"] < b["variance_pct"] for a, b in zip(cost, cost[1:]))),
                         ("The Q4 variance is over the review threshold and unfavourable", cost[3]["review_flag"] == "review" and cost[3]["direction"] == "unfavourable")]),
    ]
    for f in out:
        f["supported"] = all(ok for _, ok in f["conditions"])
    return out


def recommendations(d: dict, supported: set[str]) -> list[dict]:
    """Considerations from an external analyst, in priority order. Each needs all of its findings."""
    flex = lambda f: d["flex"]["Guidance-aligned", f]["operating_income"]  # noqa: E731
    gd, gm, base = d["guidance_2027"], d["margin"], next(s for s in d["scenarios"] if s["scenario"] == "Base")
    aligned = next(s for s in d["scenarios"] if s["scenario"] == "Guidance-aligned")
    q1, q1_target = d["fy2027"]["revenue", "Q1"]["forecast_usd_m"], d["evidence"]["E24"]
    cogs = next(r for r in d["sensitivity"] if r["driver"].startswith("Cost of revenue"))
    out = [
        dict(needs=("F1", "F3", "F4"), title="Tie growth in operating expenses to revenue checkpoints",
             evidence="Adobe’s target implies a sharp slowdown, growth has been the largest swing factor, and costs held at base dollars leave the margin below target.",
             implication=f"At Adobe’s target revenue, letting operating expenses flex by 25% of the revenue shortfall adds about {m(flex(0.25) - flex(0))} to modelled operating income. Full flex adds {m(flex(1) - flex(0))}.",
             change=f"Q1 FY2027 revenue near the modelled {m(q1)}, rather than Adobe’s Q1 target of {m(q1_target['amount_usd_m'])} to {m(q1_target['amount_high_usd_m'])}, would weaken the case for restraint. {cite(d, 'E24')}"),
        dict(needs=("F1", "F5"), title="Plan with a range, and treat the base forecast as the “growth continues” case",
             evidence="The methods were accurate while growth was steady. They cannot see a change in trend that Adobe’s own target signals.",
             implication=f"Between the base and guidance-aligned cases lie {m(base['revenue'] - aligned['revenue'])} of revenue and {m(base['operating_income'] - aligned['operating_income'])} of modelled operating income.",
             change="A change in Adobe’s annual target, or two consecutive quarters close to either case, would justify narrowing the range."),
        dict(needs=("F2",), title="Separate one-off charges from run-rate costs before setting an FY2027 cost base",
             evidence=f"The FY2026 charges total {m(gm['fy2026_charges'])}, and Adobe’s FY2027 margin reconciliation has no line for these items. {cite(d, 'E26')}",
             implication=f"Carrying them forward puts about {m(gm['charges_carried_in_base'])} of cost into the modelled FY2027 base. This is a modelled effect, not an amount Adobe reported.",
             change="Similar charges in FY2027, or 10-K disclosure that some of them recur, would support leaving them in."),
        dict(needs=("F6",), title="Watch cost of revenue as a share of revenue each quarter",
             evidence="The variance from the baseline widened through FY2026, and Adobe points to hosting and data center costs.",
             implication=f"One point of cost of revenue share is worth {m(abs(cogs['income_effect']))} of modelled FY2027 operating income.",
             change="Two quarters with the share back at or below its FY2025 level would lower the priority."),
    ]
    return [r for r in out if set(r["needs"]) <= supported]


# Page ------------------------------------------------------------------------------------------------------

CSS = """
:root{color-scheme:light;--ink:#191919;--soft:#5c5c5c;--line:#dcdcdc;--grid:#ececec;--wash:#f6f7f9;--blue:#257de0;--deep:#0e3d7e;--pale:#9dc8f7;--red:#dc3c3d;--orange:#f47230}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:#fff;color:var(--ink);font:16px/1.55 "Segoe UI",system-ui,-apple-system,Roboto,Arial,sans-serif}
main{max-width:1040px;margin:0 auto;padding:40px 24px 64px}
h1{font-size:34px;line-height:1.15;margin:0 0 10px;letter-spacing:-.01em}h2{font-size:24px;line-height:1.25;margin:56px 0 12px;padding-top:20px;border-top:2px solid var(--deep)}
h3{font-size:18px;line-height:1.35;margin:30px 0 8px}p{margin:0 0 12px;max-width:76ch}ul{margin:0 0 14px;padding-left:20px;max-width:76ch}li{margin:4px 0}
a{color:#1b64be}.lede{font-size:18px;color:var(--soft)}.note{font-size:14px;color:var(--soft)}
.notice{background:var(--wash);border-left:4px solid var(--deep);padding:12px 16px;margin:18px 0;font-size:15px}.notice p:last-child{margin:0}
.tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:22px 0}.tile{border:1px solid var(--line);border-radius:8px;padding:14px 16px}
.tile b{display:block;font-size:26px;line-height:1.25;font-variant-numeric:tabular-nums}.tile span{display:block;font-size:14px;color:var(--soft)}.tile .tag{display:inline-block;margin-top:8px}
.tag{font-size:12px;line-height:1.5;padding:1px 7px;border-radius:9px;border:1px solid var(--line);color:var(--ink);background:var(--wash);white-space:nowrap;font-weight:400}
.tag.modelled{background:#e8f1fc;border-color:var(--pale)}.tag.derived{background:#fff}.tag.adobe{background:#fdeee5;border-color:#f5b896}
.cite{font-size:12px;text-decoration:none;white-space:nowrap}
.finding{padding:14px 0;border-bottom:1px solid var(--line)}.finding h3{margin:0 0 4px}.finding p{margin:0}
.rec{border:1px solid var(--line);border-radius:8px;padding:16px 18px;margin:14px 0}.rec h3{margin:0 0 8px}.rec dl{margin:0;display:grid;grid-template-columns:170px 1fr;gap:6px 14px}.rec dt{color:var(--soft)}.rec dd{margin:0}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:28px;margin:18px 0}figure{margin:0;min-width:0}figcaption b{display:block}figcaption span{display:block;font-size:14px;color:var(--soft);margin-bottom:8px}
svg{display:block;width:100%;height:auto}svg text{font-size:14px;fill:var(--soft)}svg text.v{fill:var(--ink);font-weight:600;font-size:13px}
.axis{stroke:#9a9a9a;stroke-width:1}.grid line.grid,line.grid{stroke:var(--grid);stroke-width:1}
path.pos,path.act{fill:var(--blue)}path.neg{fill:var(--red)}path.mod{fill:var(--pale)}path.tgt{fill:var(--orange)}
circle{stroke:#fff;stroke-width:2}circle.mod{fill:var(--blue)}circle.tgt{fill:var(--orange)}.range{stroke-width:4;stroke-linecap:round}.range.mod{stroke:var(--pale)}.range.tgt{stroke:#f5b896}
.scroll{overflow-x:auto;margin:18px 0}table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}
caption{text-align:left;font-weight:600;font-size:15px;padding-bottom:6px}th,td{text-align:right;padding:6px 9px;border-bottom:1px solid var(--line);vertical-align:top}td:not(.t){white-space:nowrap}
thead th{border-bottom:2px solid var(--ink);font-weight:600;vertical-align:bottom}tbody th{font-weight:400}th.t,td.t{text-align:left}tr.strong th,tr.strong td{font-weight:600}
.code{font-family:Consolas,monospace;font-size:12px;overflow-wrap:anywhere}
@media screen and (max-width:760px){main{padding:24px 16px 48px}h1{font-size:27px}h2{font-size:21px}.tiles{grid-template-columns:1fr 1fr}.tile{padding:12px}.tile b{font-size:21px}.grid{grid-template-columns:1fr}
.rec dl{grid-template-columns:1fr;gap:2px}.rec dd{margin-bottom:8px}.wide table{min-width:820px}.wide td.t:last-child{min-width:200px}caption span:first-child{display:inline-block;position:sticky;left:0;max-width:calc(100vw - 32px)}.scroll table{min-width:520px}#evidence{min-width:760px}
.wide tbody th:first-child,.wide thead th:first-child{position:sticky;left:0;background:#fff;max-width:150px}}
@page{size:A4;margin:12mm 13mm}
@media print{body{font-size:10.5pt}main{max-width:none;padding:0}h1{font-size:21pt}p,ul{max-width:none}h2{font-size:16pt;margin-top:18pt;padding-top:10pt}.new{margin-top:0}h3{font-size:12pt}h2,h3,figcaption,caption{break-after:avoid}
figure,.rec,.finding,.tile,.notice,tr{break-inside:avoid}thead{display:table-header-group}table{font-size:8.5pt;break-inside:avoid}#evidence,#variance-flagged,#conditions{break-inside:auto}th,td{padding:2.6pt 4pt}.scroll{overflow:visible;margin:10pt 0}.notice{margin:10pt 0;font-size:10pt}.rec{margin:8pt 0;padding:9pt 12pt}.finding{padding:9pt 0}.tag{font-size:7.5pt;padding:0 5px}.lede{font-size:12pt}
.tile b{font-size:17pt}.tile span,.note,figcaption span{font-size:9pt}.new{break-before:page}#evidence{font-size:7.5pt}a{color:inherit}.cite{color:#1b64be;font-size:8pt}}
"""


def year_status(d: dict, fy: int) -> str:
    """One audit status per year for the reported figures shown, or both if they differ."""
    found = {d["status"][fy, c]["audit_status"] for c in METRICS} - {"not_applicable"}
    return " / ".join(sorted(s.capitalize() for s in found))


def reported(d: dict, fy: int) -> str:
    return tag(f"Reported · {year_status(d, fy).lower()}")


def performance(d: dict) -> str:
    years = d["annual"]
    now, before = years[-1], years[-2]
    fy = now["fiscal_year"]
    head = ["$M"] + [f"FY{y['fiscal_year']}" for y in years]
    mark = lambda y, key: "†" if d["status"].get((y["fiscal_year"], key), {}).get("source_status") == "derived" else ""  # noqa: E731
    num = lambda key: [f"{y[key]:,.0f}{mark(y, key)}" if y[key] is not None else "n/r" for y in years]  # noqa: E731
    share = lambda f: [pct(f(y)) for y in years]  # noqa: E731
    rep, der = tag("Reported"), tag("Derived")
    rows = [
        ["Audit status of reported figures"] + [year_status(d, y["fiscal_year"]) for y in years],
        ["Weeks in the year"] + [str(y["weeks"]) for y in years],
        [f"Revenue {rep}"] + num("revenue"), [f"Growth per week {der}"] + share(lambda y: y["growth"]),
        [f"Gross profit {rep}"] + num("gross_profit"), [f"Gross margin {der}"] + share(lambda y: y["gross_margin"]),
        [f"Research and development {rep}"] + num("research_development"), [f"Sales and marketing {rep}"] + num("sales_marketing"),
        [f"General and administrative {rep}"] + num("general_administrative"), [f"Total operating expenses {rep}"] + num("total_operating_expenses"),
        [f"Operating income, GAAP {rep}"] + num("operating_income"), [f"Figma termination fee {rep}"] + num("acquisition_termination_fee"),
        [f"Adjusted operating income {der}"] + num("operating_income_adjusted"),
        [f"Operating margin, GAAP {der}"] + share(lambda y: y["operating_margin"]), [f"Adjusted operating margin {der}"] + share(lambda y: y["operating_income_adjusted"] / y["revenue"]),
        [f"Operating cash flow {rep}"] + num("operating_cash_flow"), [f"Capital expenditure {rep}"] + num("capital_expenditure"), [f"Free cash flow {der}"] + num("free_cash_flow"),
    ]
    summed = [METRICS[c].lower() for c in METRICS if d["status"][fy, c]["source_status"] == "derived"]
    cash = now["operating_cash_flow"] / before["operating_cash_flow"] - 1
    moved = lambda a, b: "up from" if round(a, 3) > round(b, 3) else "down from" if round(a, 3) < round(b, 3) else "unchanged from"  # noqa: E731
    growth_items = [(f"FY{y['fiscal_year'] % 100}", y["growth"], pct(y["growth"]), "act") for y in years if y["growth"] is not None]
    growth_items += [("FY27|model", d["driver"]["base_growth"], pct(d["driver"]["base_growth"]), "mod"), ("FY27|target", d["driver"]["guidance_growth"], pct(d["driver"]["guidance_growth"]), "tgt")]
    return f"""<h2 id="performance" class="new">Financial performance, FY{years[0]['fiscal_year']}–FY{fy}</h2>
<ul>
<li><b>Revenue</b> was {m(now['revenue'])} in FY{fy}, {pct(now['growth'])} more per week than FY{fy - 1}. {reported(d, fy)}</li>
<li><b>Gross margin</b> was {pct(now['gross_margin'])}, {moved(now['gross_margin'], before['gross_margin'])} {pct(before['gross_margin'])}. {tag('Derived')}</li>
<li><b>GAAP operating margin</b> was {pct(now['operating_margin'])}, {moved(now['operating_margin'], before['operating_margin'])} {pct(before['operating_margin'])}. {tag('Derived')}</li>
<li><b>Operating cash flow</b> was {m(now['operating_cash_flow'])}, a change of {pct(cash, sign=True)}. After {m(now['capital_expenditure'])} of capital expenditure, {m(now['free_cash_flow'])} remained. {tag('Derived')}</li>
</ul>
<div class="grid">
{figure('Revenue', 'Reported, $ billions. FY2021 has 53 weeks.', columns('Reported revenue by fiscal year', [(f"FY{y['fiscal_year'] % 100}", y['revenue'], f"{y['revenue'] / 1000:.1f}", 'act') for y in years]))}
{figure('Revenue growth per week', 'Derived from reported revenue. FY27 shows the modelled forecast and Adobe’s target, not results.', columns('Revenue growth per week by fiscal year, with the FY2027 modelled forecast and the growth implied by Adobe’s target', growth_items))}
</div>
{table('performance-table', head, rows, 'Annual results, $M', wide=True)}
<p class="note"><b>How derived figures are calculated.</b> Growth per week = (revenue ÷ weeks) against the prior year. Margins = line ÷ revenue. Adjusted operating income = GAAP operating income + Figma termination fee; it is this project’s measure, not Adobe’s non-GAAP measure.
Free cash flow = operating cash flow − capital expenditure. {'† Derived: FY' + str(fy) + ' ' + ' and '.join(summed) + ' are sums of nine-month 10-Q figures and Q4 figures from the earnings release.' if summed else ''} n/r = no such line reported; n/a = no prior year.</p>
<h3>Items that affect comparisons</h3>
<ul>
<li><b>Figma termination fee:</b> {m(d['evidence']['E16']['amount_usd_m'])} in FY2024. {d['evidence']['E16']['claim']} {cite(d, 'E16')} Adjusted operating income excludes it.</li>
<li><b>53-week years:</b> {d['evidence']['E22']['claim']} {cite(d, 'E22')} Growth is shown per week for this reason.</li>
<li><b>FY2026 charges:</b> {m(d['margin']['fy2026_charges'])} in total: goodwill impairment {m(d['evidence']['E01']['amount_usd_m'])}, loss contingency {m(d['evidence']['E02']['amount_usd_m'])} and restructuring {m(d['evidence']['E03']['amount_usd_m'])}. {cite(d, 'E01', 'E02', 'E03')} They remain in adjusted operating income.</li>
<li><b>Semrush:</b> {d['evidence']['E04']['claim']} {cite(d, 'E04')}</li>
</ul>"""


def explanation_cell(d: dict, fy: int, metric: str) -> str:
    status, ids = explain(d, fy, metric)
    return status + (" " + cite(d, *ids) if ids else "")


def variances(d: dict) -> str:
    rows = []
    for code, name in METRICS.items():
        v = variance(d, 2026, code)
        if v["variance_status"] in ("actual_not_reported", "zero_both"):
            continue
        rows.append([name, f"{v['baseline_usd_m']:,.0f}", f"{v['actual_usd_m']:,.0f}", m(v["variance_usd_m"], True), pct(v["variance_pct"], sign=True), v["direction"].capitalize(),
                     "Review" if v["review_flag"] == "review" else "–", explanation_cell(d, 2026, code)])
    effects = {fy: [(r["step"].replace("Research and development", "R&D").replace("Sales and marketing", "Sales & marketing").replace("General and administrative", "G&A").replace(" (unplanned)", ""), r["amount_usd_m"])
                    for r in d["bridge"] if r["fiscal_year"] == fy and r["step_type"] == "effect" and not (r["step"].startswith("Acquisition") and not r["amount_usd_m"])] for fy in (2025, 2026)}
    ends = {fy: {r["step_type"]: r["amount_usd_m"] for r in d["bridge"] if r["fiscal_year"] == fy and r["step_type"] != "effect"} for fy in (2025, 2026)}
    summary, flagged = [], []
    for fy in sorted({r["fiscal_year"] for r in d["variance"]}):
        volume = next(r["amount_usd_m"] for r in d["bridge"] if r["fiscal_year"] == fy and r["step"] == "Revenue volume")
        for code in ("revenue", "operating_income"):
            v = variance(d, fy, code)
            summary.append([f"FY{fy} {'revenue' if code == 'revenue' else 'operating income'}", v["actual_audit_status"].capitalize(), f"{v['baseline_usd_m']:,.0f}", f"{v['actual_usd_m']:,.0f}", m(v["variance_usd_m"], True),
                            pct(v["variance_pct"], sign=True), "Review" if v["review_flag"] == "review" else "–", m(volume, True) if code == "operating_income" else "", explanation_cell(d, fy, code)])
        for code in METRICS:
            v = variance(d, fy, code)
            if fy != 2026 and code not in ("revenue", "operating_income", "gross_profit") and v["review_flag"] in ("review", "unplanned_item"):
                flagged.append([f"FY{fy} {METRICS[code].lower()}", m(v["variance_usd_m"], True), pct(v["variance_pct"], sign=True) if v["variance_pct"] is not None else "unplanned", v["direction"].capitalize(), explanation_cell(d, fy, code)])
    ga, charge = variance(d, 2026, "general_administrative"), d["evidence"]["E01"]["amount_usd_m"] + d["evidence"]["E02"]["amount_usd_m"]
    left = ga["variance_usd_m"] - charge
    sm = variance(d, 2025, "sales_marketing")
    t = d["threshold"]
    basis = f"{tag('Modelled')} baseline · {tag('Reported')} actual · {tag('Derived')} variance"
    return f"""<h2 id="variance" class="new">Actual results against the modelled baseline</h2>
<div class="notice"><p><b>The baseline is modelled by this project. It is not Adobe’s budget</b>, and Adobe publishes no such budget. Each year’s baseline uses only facts filed before that year began. Variances show how results differed from a simple plan built on past patterns; they do not measure Adobe against its own plans.</p></div>
<h3>What moved operating income</h3>
<div class="grid">
{figure('FY2026 effects on operating income', f"Modelled baseline {m(ends[2026]['baseline'])} to reported {m(ends[2026]['actual'])} ({year_status(d, 2026).lower()}). Effects are derived.", diverging('FY2026 effects between modelled baseline and reported operating income', effects[2026]))}
{figure('FY2025 effects on operating income', f"Modelled baseline {m(ends[2025]['baseline'])} to reported {m(ends[2025]['actual'])} ({year_status(d, 2025).lower()}). Effects are derived.", diverging('FY2025 effects between modelled baseline and reported operating income', effects[2025]))}
</div>
<p class="note">Blue raises operating income and red lowers it. Volume is the revenue variance at the baseline margin. A rate effect is the cost at the baseline share of revenue less the actual cost. The effects add up exactly to the difference. They are arithmetic, not causes.</p>
{table('variance-2026', ['$M', 'Baseline', 'Actual', 'Variance', '%', 'Direction', 'Flag', 'Evidence'], rows, f'FY2026 by line ({year_status(d, 2026).lower()} actuals). {basis}', wide=True, text_columns=(0, 5, 6, 7))}
<p class="note">Variance = actual − baseline. Review = above {pct(t['pct'], 0)} and above {m(t['usd_m'])}, a threshold set by this project. Favourable describes direction only. The cash flow and capital expenditure baselines are low confidence.</p>
<h3>How far the evidence explains the variances</h3>
<ul>
<li><b>Fully explained in amount:</b> charges Adobe disclosed for that line and year are at least as large as the variance. Other items may still have offset each other.</li>
<li><b>Partially explained:</b> disclosed charges cover part of it, or Adobe names a driver. Adobe’s drivers compare with the prior year, not with this baseline, so they show direction and not a measured share.</li>
<li><b>Not explained:</b> the filings reviewed give no matching explanation. Any source shown is context only.</li>
</ul>
<p><b>Example: FY2026 general and administrative.</b> Costs were {m(abs(ga['variance_usd_m']))} {side(ga['variance_usd_m'])} the baseline. The goodwill impairment and loss contingencies total {m(charge)}. {cite(d, 'E01', 'E02')} Without them the line would have been {m(abs(left))} {side(left)} the baseline.</p>
<p><b>Example: FY2025 sales and marketing.</b> Costs were {m(abs(sm['variance_usd_m']))} {side(sm['variance_usd_m'])} the baseline. {explain(d, 2025, 'sales_marketing')[0]}: {d['evidence']['E15']['claim']} {cite(d, 'E15')} The filing does not measure this against a plan.</p>
{table('variance-summary', ['$M', 'Actual is', 'Baseline', 'Actual', 'Variance', '%', 'Flag', 'Revenue volume effect', 'Evidence'], summary, f'Revenue and GAAP operating income, FY2021–FY2026. {basis}', wide=True, text_columns=(0, 1, 6, 8))}
{table('variance-flagged', ['Line', 'Variance', '%', 'Direction', 'Evidence'], flagged, f'Other full-year lines over the review threshold, FY2021–FY2025 ({' / '.join(sorted({year_status(d, y).lower() for y in range(2021, 2026)}))} actuals). {tag("Derived")} from {tag("Modelled")} baseline', text_columns=(0, 3, 4))}"""


def forecast_section(d: dict) -> str:
    f = d["fy2027"]
    rows = [[p if p != "FY" else "Full year", str(f["revenue", p]["weeks"])] + [x for t in TARGETS for x in (
        f"{f[t, p]['forecast_usd_m']:,.0f}", f"{f[t, p]['historical_error_range_low']:,.0f}–{f[t, p]['historical_error_range_high']:,.0f}")] for p in ("Q1", "Q2", "Q3", "Q4", "FY")]
    test = []
    for s in d["selection"]:
        a, h = d["accuracy"]["backtest", s["target"], s["method"], "all_horizons"], d["accuracy"].get(("holdout", s["target"], s["method"], "all_horizons"))
        test.append([TARGETS[s["target"]], METHODS[s["method"]] + (" <b>(selected)</b>" if s["selected"] else ""), pct(a["wape"]), pct(a["signed_bias"], sign=True), pct(h["wape"]) if h else "not run", pct(h["signed_bias"], sign=True) if h else "not run"])
    cutoff = f["revenue", "FY"]["training_information_cutoff"]
    return f"""<h2 id="forecast">FY2027 forecast</h2>
<div class="notice"><p><b>These figures are modelled. They are not Adobe forecasts or guidance.</b> The forecast was prepared as of {cutoff:%B} {cutoff.day}, {cutoff.year}. FY2027 had already started on November 28, 2026, so this is not a pre-year-start forecast. No FY2027 results were used.</p></div>
{table('forecast-table', ['$M', 'Weeks', 'Revenue', 'Historical error range', 'Adjusted operating income', 'Historical error range'], rows, f'FY2027 base forecast {tag("Modelled")}')}
<p class="note">The ranges apply the smallest and largest actual ÷ forecast ratios from {d['origins']} overlapping backtests. They are historical error ranges, not confidence intervals. No termination fee exists in FY2027, so adjusted operating income equals GAAP operating income.</p>
<h3>Why these methods</h3>
<p>Each method forecast four quarters ahead from {d['origins']} past dates, using only what had been filed by then. The rules were fixed before the full backtest. The lowest error won, provided it beat a benchmark that repeats last year’s weekly results. FY2026 was tested afterwards and could not change the choice.</p>
{table('accuracy-table', ['Target', 'Method', 'Backtest error', 'Backtest bias', 'FY2026 error', 'FY2026 bias'], test, f'Forecast accuracy {tag("Derived")} from {tag("Modelled")} forecasts and reported actuals', text_columns=(0, 1))}
<p class="note">Error is WAPE: the sum of absolute errors ÷ the sum of actuals. Bias is the sum of errors ÷ the sum of actuals; positive means too high. An exploratory check on FY2019–FY2025 informed the list of methods, and FY2026 results were already public, so neither test was blind.</p>"""


def scenario_section(d: dict) -> str:
    dr, sc = d["driver"], d["scenarios"]
    gd, base = d["guidance_2027"], d["fy2027"]["revenue", "FY"]
    rows = [[s["scenario"], pct(s["growth"]), f"{s['revenue']:,.0f}", f"{s['operating_income']:,.0f}", pct(s["operating_margin"]), m(s["income_vs_base"], True) if s["scenario"] != "Base" else "–", escape("The base forecast, unchanged" if s["scenario"] == "Base" else s["growth_rule"].replace("'", "’"))] for s in sc]
    flex = [[s["scenario"]] + [f"{d['flex'][s['scenario'], f]['operating_income']:,.0f}" for f in (0, 0.25, 0.5, 1)] for s in sc]
    sens = [[r["driver"], m(abs(r["income_effect"])), str(r["effect_rank"]), f"{r['largest_annual_move'] * 100:.1f} points", m(r["effect_of_largest_move"])] for r in d["sensitivity"]]
    even = [[t] + [pct(d["break_even"][t, f]["break_even_growth"]) for f in (0, 0.25, 0.5, 1)] for t in sorted({k[0] for k in d["break_even"]}, key=lambda t: ("margin" in t, "total" in t))]
    named = {s["scenario"]: s for s in sc}
    dots = [("Upside", named["Upside"]["revenue"], None, None, "mod"), ("Base, with error range", base["forecast_usd_m"], base["historical_error_range_low"], base["historical_error_range_high"], "mod"),
            ("Downside", named["Downside"]["revenue"], None, None, "mod"), ("Adobe target, midpoint", named["Guidance-aligned"]["revenue"], gd["adobe_target_low"], gd["adobe_target_high"], "tgt")]
    return f"""<h2 id="scenarios">Scenarios and sensitivity</h2>
<div class="notice"><p><b>Modelled scenarios – not Adobe forecasts or guidance.</b> No probabilities are given. Operating income is adjusted operating income, which equals GAAP in FY2027 because no termination fee exists.</p></div>
{table('scenario-table', ['$M', 'Growth per week', 'Revenue', 'Operating income', 'Margin', 'Income vs base', 'Growth assumption'], rows, f'FY2027 scenarios {tag("Modelled")}', wide=True, text_columns=(0, 6))}
<p>The scenarios hold research, sales and administrative costs at base dollars, and cost of revenue follows revenue. The operating expense flex table relaxes that. At 25% flex, those three costs move by a quarter of the percentage change in revenue.</p>
<div class="grid">
{figure('FY2027 revenue', 'Blue is modelled; orange is Adobe’s target. The axis does not start at zero.', ranges('FY2027 revenue by scenario, with the base forecast’s historical error range and Adobe’s target range', dots))}
{figure('Effect of each driver’s largest past yearly move', 'On modelled FY2027 operating income. Moves are from FY2021–FY2026.', bars('Effect on operating income of each driver’s largest past yearly move', [(r['driver'].replace('Sales and marketing', 'Sales & marketing'), r['effect_of_largest_move']) for r in d['sensitivity']]))}
</div>
{table('flex-table', ['$M', '0% (used)', '25%', '50%', '100%'], flex, f'Operating income by operating expense flex {tag("Modelled")}')}
{table('sensitivity-table', ['Driver', 'Effect of one point', 'Rank', 'Largest yearly move', 'Effect of that move'], sens, f'What moves operating income {tag("Modelled")}')}
<p class="note">One point of growth means {pct(dr['base_growth'])} becoming {pct(dr['base_growth'] + 0.01)}. One point of cost share means that line’s cost ÷ revenue changing by one point. Equal shifts in cost shares have equal dollar effects, so they tie. Moves can go either way.</p>
{table('break-even-table', ['Growth per week needed to match', '0% flex', '25%', '50%', '100%'], even, f'Break-even growth {tag("Modelled")}')}
<p class="note">The margin row equals base growth at every flex because the base forecast assumes FY2026’s margin. It follows from that assumption and is not a separate finding.</p>"""


def target_section(d: dict) -> str:
    gd, gm, ev = d["guidance_2027"], d["margin"], d["evidence"]
    original = next(g for g in d["guidance"] if g["fiscal_year"] == 2026)
    actual = original["actual_usd_m"]
    excess = actual - original["adobe_target_high"]
    owned = (date(2026, 11, 27) - date(2026, 4, 28)).days + 1
    illustration = ev["E06"]["amount_usd_m"] * owned / 365
    history = [[date.fromisoformat(ev[i]["publication_date"]).strftime("%B %Y"), f"{ev[i]['amount_usd_m']:,.0f}–{ev[i]['amount_high_usd_m']:,.0f}", basis, m(actual - ev[i]["amount_high_usd_m"], True), cite(d, i)]
               for i, basis in (("E07", "Excludes Semrush"), ("E08", "Includes Semrush"), ("E09", "Not stated"))]
    past = [[f"FY{g['fiscal_year']}", f"{g['adobe_target_low']:,.0f}" + (f"–{g['adobe_target_high']:,.0f}" if g["adobe_target_high"] != g["adobe_target_low"] else ""), f"{g['baseline_usd_m']:,.0f}", f"{g['actual_usd_m']:,.0f}", g["actual_audit_status"].capitalize()] for g in d["guidance"]]
    verdict = (f"That is smaller than the {m(excess)} by which actual revenue exceeded the top of the original target. It suggests, but does not prove, that Adobe would have passed that target without Semrush."
               if illustration < excess else f"That is as large as the {m(excess)} gap between actual revenue and the top of the original target, so the data cannot show whether Adobe would have passed that target without Semrush.")
    return f"""<h2 id="targets">Adobe’s published targets</h2>
<p>Adobe’s targets are shown for comparison only. They never feed the baseline or the base forecast.</p>
<h3>FY2027</h3>
<ul>
<li><b>Revenue target:</b> {m(gd['adobe_target_low'])} to {m(gd['adobe_target_high'])}, issued {gd['issued_date']:%B} {gd['issued_date'].day}, {gd['issued_date'].year}. {tag('Adobe target')} The modelled base forecast is {m(abs(gd['difference_from_midpoint']))}, or {pct(abs(gd['difference_pct']))}, {side(gd['difference_from_midpoint'])} the midpoint.</li>
<li><b>Extra week:</b> {ev['E23']['claim']} {cite(d, 'E23')}</li>
<li><b>GAAP operating margin target:</b> {pct(gm['adobe_gaap_margin_target'])}. {tag('Adobe target')} At the target’s midpoint revenue that implies {m(gm['income_at_adobe_target'])} of operating income {tag('Derived')}, which is {m(abs(gm['income_gap']))} {side(gm['income_gap'])} the guidance-aligned scenario. {tag('Modelled')}</li>
</ul>
<p><b>Are the two margins comparable?</b> The definition matches, because adjusted operating income equals GAAP when there is no termination fee. The content differs. Adobe reported {m(gm['fy2026_charges'])} of FY2026 charges that have no line in its FY2027 target reconciliation. {cite(d, 'E26')} The model carries them forward as about {m(gm['charges_carried_in_base'])} of FY2027 cost.
That second figure is a modelled effect ({m(gm['fy2026_charges'])} × base FY2027 revenue ÷ FY2026 revenue), not an amount Adobe reported. Without it, a gap of {m(gm['gap_after_charges'])} remains.</p>
<h3>FY2026 and the Semrush acquisition</h3>
<p><b>Resolved:</b> reported FY2026 revenue includes Semrush from April 28, 2026. {cite(d, 'E04')} Adobe’s original target excluded it and its June target included it, so only the June comparison is confirmed to be on the same basis as the actual.</p>
{table('semrush-table', ['Target issued', 'Target, $M', 'Semrush', 'Actual vs top of range', 'Source'], history, f'FY2026 revenue targets against actual revenue of {m(actual)} ({year_status(d, 2026).lower()}) {tag("Adobe target")}', text_columns=(0, 2, 4))}
<p><b>Unresolved:</b> Adobe has not disclosed Semrush’s full FY2026 revenue. It gave approximately {m(ev['E05']['amount_usd_m'])} for the first month {cite(d, 'E05')} and approximately {m(ev['E06']['amount_usd_m'])} of annualized recurring revenue at the end of Q2. {cite(d, 'E06')}
As a rough illustration, that recurring revenue over {owned} days of ownership would be about {m(illustration)}. {tag('Modelled')} {verdict} Recurring revenue is not reported revenue, so treat this as an order of magnitude.</p>
{table('target-history', ['Year', 'Adobe’s first target, $M', 'Modelled baseline, $M', 'Actual revenue, $M', 'Actual is'], past, f'Annual revenue: {tag("Adobe target")}, {tag("Modelled")} baseline and {tag("Reported")} actual', text_columns=(0, 4))}
<p class="note">Adobe issued each target after the baseline’s cutoff date. The FY2026 actual includes Semrush; the first target and the baseline do not.</p>"""


def render(d: dict) -> str:
    """The whole page as one self-contained string. The same data always gives the same text."""
    d["cited"] = set()
    fs = findings(d)
    supported = {f["id"] for f in fs if f["supported"]}
    recs = recommendations(d, supported)
    if not recs:
        raise ReportError("no recommendation is supported by the current data; the report needs a fresh analysis")
    now, base, gd = d["annual"][-1], next(s for s in d["scenarios"] if s["scenario"] == "Base"), d["guidance_2027"]
    fy = now["fiscal_year"]
    cutoff = d["fy2027"]["revenue", "FY"]["training_information_cutoff"]
    tiles = [
        (f"FY{fy} revenue", m(now["revenue"]), reported(d, fy)), (f"FY{fy} GAAP operating income", m(now["operating_income"]), reported(d, fy)),
        (f"FY{fy} free cash flow", m(now["free_cash_flow"]), tag("Derived")), ("FY2027 base revenue", m(base["revenue"]), tag("Modelled")),
        ("FY2027 base operating income", m(base["operating_income"]), tag("Modelled")), ("FY2027 revenue target", f"${gd['adobe_target_low'] / 1000:.1f}B–${gd['adobe_target_high'] / 1000:.1f}B", tag("Adobe target")),
    ]
    published = "".join(f'<div class="finding" id="{f["id"]}"><h3>{f["id"][1:]}. {f["title"]}</h3><p>{f["body"]}</p></div>' for f in fs if f["supported"])
    rec_html = "".join(f'<div class="rec"><h3>{i}. {r["title"]}</h3><dl><dt>Evidence</dt><dd>{r["evidence"]} See {", ".join(f"<a href={chr(34)}#{n}{chr(34)}>finding {n[1:]}</a>" for n in r["needs"])}.</dd>'
                       f'<dt>Financial implication</dt><dd>{r["implication"]}</dd><dt>What could change this</dt><dd>{r["change"]}</dd></dl></div>' for i, r in enumerate(recs, 1))
    sections = performance(d) + variances(d) + forecast_section(d) + scenario_section(d) + target_section(d)
    checks = [[f["id"], escape(text_), "Yes" if ok else "No", "Published" if f["supported"] else "Withheld"] for f in fs for text_, ok in f["conditions"]]
    withheld = [f["title"] for f in fs if not f["supported"]]
    e_rows = []
    for e in d["evidence"].values():
        if e["evidence_id"] not in d["cited"] and e["fiscal_year"] <= fy and e["kind"] in ("charge", "driver"):
            continue  # not used by the current data, for example because the variance changed direction
        e_rows.append([f'<span id="{e["evidence_id"]}">{e["evidence_id"]}</span>', escape(e["period"]), escape(e["claim"]), f'“{escape(e["quote"])}”',
                       f'<a href="{escape(e["source_url"])}">{escape(e["source_document"])}</a>, {e["publication_date"]}, {escape(e["section"])}, page {e["page"]}'])
    prints = "".join(f"<li>{name}: <span class=code>{value}</span></li>" for name, value in d["fingerprints"].items())
    body = f"""<header>
<h1>Adobe Inc.: financial performance and FY2027 outlook</h1>
<p class="lede">An independent FP&amp;A case study built on public filings. Not affiliated with or endorsed by Adobe.</p>
<p class="note">Filings used to {d['latest_filing']:%B} {d['latest_filing'].day}, {d['latest_filing'].year}. Forecast prepared as of {cutoff:%B} {cutoff.day}, {cutoff.year}. US dollars. Fiscal years end on the Friday closest to November 30.</p>
</header>
<section id="summary">
<div class="tiles">{''.join(f'<div class="tile"><span>{a}</span><b>{b}</b>{c}</div>' for a, b, c in tiles)}</div>
<div class="notice"><p><b>Lead consideration:</b> {recs[0]['title'].lower().capitalize()}. {recs[0]['implication']}</p></div>
<h3>Reading the labels</h3>
<p class="note">{tag('Reported')} published by Adobe, with its audit status. {tag('Derived')} calculated from reported figures by a stated formula. {tag('Modelled')} produced by this project, so neither audited nor unaudited. {tag('Adobe target')} Adobe’s own published target.</p>
<h2 id="findings">Main findings</h2>
{published}
{'<p class="note">Withheld because the current data does not support them: ' + '; '.join(withheld) + '.</p>' if withheld else ''}
<h2 id="recommendations">Considerations for a finance leader</h2>
<p>In priority order, from an external analyst using public information. They do not describe or assume Adobe’s internal plans or decisions.</p>
{rec_html}
</section>
{sections}
<h2 id="method" class="new">Method, checks and limitations</h2>
<h3>Limitations</h3>
<ul>
<li><b>FY2026 is {year_status(d, 2026).lower()} here.</b> {'Its figures come from 10-Qs and the December 2026 earnings release. The 10-K may change them slightly.' if year_status(d, 2026) == 'Unaudited' else 'Quarterly figures remain unaudited.'}</li>
<li><b>Public information only.</b> Filings rarely explain individual cost lines in full, so several variances stay unexplained.</li>
<li><b>The baseline rules were set after the results were public,</b> so small variances are not evidence of forecasting skill.</li>
<li><b>The forecast extends past patterns.</b> It does not know about pricing, competition, acquisitions or strategy.</li>
<li><b>Fixed operating expenses are an assumption.</b> They make the downside harsher and the upside more generous.</li>
<li><b>Segments are not compared across FY2026,</b> because Adobe moved to one reportable segment.</li>
</ul>
<h3>Conditions behind each finding</h3>
<p class="note">Each finding was a hypothesis. It is published only while every condition holds in the current data.</p>
{table('conditions', ['Finding', 'Condition', 'True', 'Result'], checks, 'Finding checks', text_columns=(0, 1, 2, 3))}
<h3 class="new">Evidence</h3>
{table('evidence', ['ID', 'Period', 'Claim supported', 'Quote', 'Source'], e_rows, 'Primary sources', wide=True, text_columns=(0, 1, 2, 3, 4))}
<p class="note">Reported figures trace to SEC filings through the project database. Pages are those of the linked Adobe documents.</p>
<h3>Reproducibility</h3>
<p class="note">The report is rebuilt from the project database. The same data gives the same fingerprints and the same file.</p>
<ul class="note">{prints}</ul>"""
    unknown = set(re.findall(r'href="#(E\d+)"', body)) - set(re.findall(r'id="(E\d+)"', body))
    if unknown:
        raise ReportError(f"cited evidence is missing from the evidence table: {sorted(unknown)}")
    report_id = hashlib.sha256((CSS + body).encode()).hexdigest()[:16]
    return ('<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>Adobe Inc.: financial performance and FY2027 outlook</title>\n<style>{CSS}</style>\n</head>\n<body>\n<main>\n{body}\n"
            f'<p class="note">Report ID <span id="report-id" class="code">{report_id}</span></p>\n</main>\n</body>\n</html>\n')


# Output ----------------------------------------------------------------------------------------------------


def print_pdf(html_path: Path, pdf_path: Path) -> None:
    """Print the HTML with Microsoft Edge in a throwaway profile. Set EDGE_PATH if Edge is somewhere else."""
    edge = next((p for p in [os.environ.get("EDGE_PATH"), *EDGE_PATHS] if p and Path(p).exists()), None)
    if edge is None:
        raise ReportError("Microsoft Edge was not found; set EDGE_PATH, or use --html")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        output = Path(folder) / "report.pdf"
        subprocess.run([edge, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions", f"--user-data-dir={Path(folder) / 'profile'}",
                        "--no-pdf-header-footer", f"--print-to-pdf={output}", html_path.resolve().as_uri()], check=True, capture_output=True, timeout=120)
        if not output.exists() or not output.read_bytes().startswith(b"%PDF"):
            raise ReportError("Edge did not produce a PDF")
        pdf_path.write_bytes(output.read_bytes())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--html", action="store_true", help="write the HTML only; the existing PDF is then out of date")
    args = parser.parse_args()
    conn = pipeline.connect()
    try:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        page = render(load(conn))
        HTML_PATH.parent.mkdir(exist_ok=True)
        HTML_PATH.write_text(page, encoding="utf-8", newline="\n")
        print(f"wrote {HTML_PATH.relative_to(ROOT)}")
        if not args.html:
            print_pdf(HTML_PATH, PDF_PATH)
            print(f"wrote {PDF_PATH.relative_to(ROOT)}")
        return 0
    except (ReportError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
