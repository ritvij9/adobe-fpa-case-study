# Adobe FP&A Case Study

A public-company FP&A case study built on Adobe Inc.'s financial disclosures. It is independent and
not affiliated with Adobe. It loads SEC data into PostgreSQL, traces every value to the filing
it came from, and refuses to publish results that do not reconcile. It then builds a modelled planning
baseline for each year and compares it with reported results, and backtests forecasting methods to produce a
modelled FY2027 forecast with scenarios and sensitivities. An executive report brings the results together.

**Start here: [the report (PDF)](reports/adobe_fpa_report.pdf)**, or open `reports/adobe_fpa_report.html` in a browser.

| Period | Role | Source |
|---|---|---|
| FY2019–FY2025 | Primary | 10-K and 10-Q |
| FY2026 | Supplemental, unaudited | 10-Qs and the December 2026 earnings release, until the 10-K is filed |

## Run

Needs [uv](https://docs.astral.sh/uv/), PostgreSQL 15+ and a database whose login role may create schemas.
Put `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER` and `PGPASSWORD` in `.env`. Optionally add
`SEC_USER_AGENT` to identify yourself to the SEC.

```
uv run python -m adobe_fpa.pipeline              # fetch from SEC, load, transform, check
uv run python -m adobe_fpa.pipeline --offline    # reuse the latest stored SEC response
uv run python -m adobe_fpa.pipeline --rebuild    # drop the project's schemas and start from empty
uv run python -m adobe_fpa.report                # write the report (HTML and PDF) from the database
uv run pytest                                    # needs a completed run and report; changes nothing
```

Each run is one transaction: if any check fails, the previous results stay in place. The printed
fingerprint is identical whenever the results are.

## Layers

- `raw`: every filed version of every fact, in its original units. Append-only.
- `core`: one selected value per metric and period in USD millions, with `source_status`, `audit_status`
  and links to its raw inputs. Rebuilt on each run. `core.facts_as_of(date)` returns the figures as known
  on that date.
- `mart`: views for analysis (`financial_fact`, `quarterly`, `annual`, `segment_annual`,
  `operating_income_ex_termination_fee`, `budget_vs_actual`, `operating_income_bridge`, `guidance_comparison`).
- `plan`: the modelled baseline, its assumptions and every input behind them. Rebuilt on each run.
- `forecast`: backtest origins, what each could see, predictions, accuracy, method selection and the FY2027
  forecast. Rebuilt on each run.
- `scenario`: FY2027 scenarios, sensitivities and break-even growth. Rebuilt on each run.

Selection and derivation rules are documented at the top of `sql/03_transform.sql`.

## Points to know

- **Audit status:** only full-year and year-end values from a 10-K are audited. Quarterly, derived and
  earnings-release values are not.
- **Derived quarters:** Q4 is the full year less nine months. Q2 and Q3 cash flows are differences between
  year-to-date values.
- **Amortization:** the operating expense line uses an Adobe-specific tag missing from the SEC API, so it is
  transcribed in `data/curated`. The standard `AmortizationOfIntangibleAssets` tag also covers cost of
  revenue and is kept as a separate metric.
- **Segments:** Adobe moved Advertising Cloud from Digital Experience to Publishing in Q4 FY2020 and updated
  earlier years, so FY2019 exists on two bases. From FY2026 it has one reportable segment.
- **Missing is not zero:** a missing value is NULL with the status `not_reported`.
- **Calendar:** FY2021 has 53 weeks, with the extra week in Q1.

- **The $1M version threshold:** filings first reported FY2019 in thousands and later repeated it in millions,
  so the same figure can differ by up to about $0.5M, or slightly more where Adobe adjusted a line so totals
  add up. The largest difference found is $0.70M, so $1M separates rounding from revision. Within it, the
  original filing is used; beyond it, the latest is used and flagged. A real change of $1M or less would not be
  flagged, but every version stays in `raw`.

## Planning baseline and variances

**The baseline is modelled. It is not an Adobe budget**, and Adobe publishes no such budget. The variances
demonstrate planning analysis; they say nothing about Adobe's performance against its own plans.

- **Cutoff:** each baseline (FY2021–FY2026) uses only facts filed by the last day of the prior fiscal year.
  The latest is always the Q3 10-Q, so the prior-year Q4 is estimated and never used as an actual.
- **Rules:** one fixed set for all years, listed at the top of `sql/06_plan.sql`. They were set after the results
  were already public, so they must not be tuned to shrink the variances.
- **Variance:** actual less baseline. Higher revenue, profit and cash flow are favourable; so are lower costs and
  capital expenditure. Favourable describes direction only: lower investment is not necessarily good.
- **Zero or missing:** against a zero baseline, a non-zero actual is an `unplanned_item` with a dollar variance and no
  percentage. If Adobe reported no such line, no variance is calculated.
- **Review flag:** above 5% **and** above $25M. This is a project-defined management review threshold, not accounting
  materiality. Smaller variances stay visible as `below_threshold`.
- **Bridge:** positive amounts raise operating income. Baseline, revenue volume at the baseline margin, a rate effect
  for each cost line, amortization and the termination fee add up exactly to reported operating income.
- **Low confidence:** operating cash flow and capital expenditure. The FY2025 cash flow baseline is also pulled down
  by the weak Q1 FY2024 in its base, the quarter of the $1 billion Figma fee.
- **Adobe's targets:** annual revenue targets in `data/guidance` were issued after each cutoff. They are shown for
  comparison and never feed the baseline. **The FY2026 comparison is not like for like:** the first
  target excluded Semrush, but reported revenue includes it from April 28, 2026. Adobe has not disclosed the full
  amount. The report covers what is known and what is not.

## Forecasting

**The forecasts are modelled. They are not Adobe forecasts or guidance.**

- **Frozen specification:** `src/adobe_fpa/forecast_spec.py` was fixed before the full backtest, and its hash is stored with
  the results. An earlier exploratory check on FY2019–FY2025 informed the candidate list, so the backtest is a
  selection exercise, not a blind trial.
- **Targets:** revenue, and operating income excluding the Figma termination fee. Reported operating income and the fee
  stay visible beside the adjusted series. All series are modelled per week.
- **Backtest:** 13 origins, Q4 FY2021 to Q4 FY2024, each forecasting four quarters. An origin sees only facts filed by the
  date its latest quarter's 10-Q or 10-K was filed.
- **Error measures** (F forecast, A actual, in dollars):
  - WAPE = sum of |F − A| ÷ sum of |A|, over all origin and horizon pairs.
  - Signed bias = sum of (F − A) ÷ sum of |A|. Positive means forecasts were too high.
  - Horizon errors use only the forecasts one, two, three or four quarters ahead.
  - Four-quarter errors sum each origin's four quarters first, so errors within a year can offset.
- **Selection:** lowest backtest WAPE; the simplest method within 0.25 points wins; it must beat the seasonal naive benchmark.
- **Invalid forecasts:** too little history, no convergence, or implausible or unstable seasonal estimates leave the forecast
  blank with a reason. One in the backtest disqualifies the method. Nothing is substituted.
- **FY2026 test:** run after selection, for the chosen method and the benchmark only. It never changes the choice. Its results
  were already public and are unaudited until the 10-K.
- **FY2027 forecast:** prepared as of December 9, 2026, the date of Adobe's earnings release, and trained on Q1 FY2019 to
  Q4 FY2026 as known on that date. **FY2027 had already started on November 28, 2026, so this is not a pre-year-start
  forecast.** No FY2027 results are used. This differs from the planning baselines, whose cutoff is the day before the year.
- **FY2027 calendar:** November 28, 2026 to December 3, 2027: 53 weeks, with 14 in Q1. Weekly forecasts are multiplied by
  the weeks in each quarter.
- **Historical error ranges:** built from the selected method's 13 backtest origins, separately for each target.
  - Quarterly: for the forecast h quarters ahead, take actual ÷ forecast for the 13 backtest forecasts made h quarters
    ahead. The range is the FY2027 quarter's forecast × the smallest ratio, to the same forecast × the largest.
    Q1 uses h = 1 and Q4 uses h = 4.
  - Annual: for each origin, sum the four actual quarters and divide by the sum of the four forecasts, giving 13 ratios.
    The range is the FY2027 total × the smallest ratio, to the total × the largest. It is not the sum of the quarterly
    ranges, because errors within a year can offset.
  - Example: the 13 annual revenue ratios run from 0.9615 to 1.0118, so a forecast of $29,433M gives $28,299M to $29,780M.
  - The backtests overlap: neighbouring origins share up to three of their four quarters, so they are not 13 independent
    results. **These are historical error ranges, not confidence intervals**, and carry no stated probability.

## Scenarios and sensitivity

**These are modelled scenarios. They are not Adobe forecasts or guidance, and no probabilities are implied.**

- **Operating income** is adjusted operating income: reported (GAAP) operating income plus the Figma termination fee. No fee
  exists in FY2026 or FY2027, so for those years it equals GAAP operating income.
- **Growth** is per week: FY2027 revenue = FY2026 revenue ÷ 52 × (1 + growth) × 53. Every quarter moves by the same
  percentage as the year.
- **Scenarios**, defined before the results were analysed:
  - Base: the forecast above, unchanged and never recalibrated to guidance.
  - Upside: FY2026's growth continues.
  - Downside: FY2026's growth less the largest one-year slowdown since FY2020.
  - Guidance-aligned: revenue at the midpoint of Adobe's FY2027 target.
- **Base costs:** the forecast's total cost is split across lines in proportion to FY2026 costs.
- **Cost behaviour:** with k = case revenue ÷ base revenue and operating expense flex f:
  - Cost of revenue = base × k. It always follows revenue in full, and f never applies to it, so it moves only once.
  - R&D, S&M and G&A = base × (1 + f × (k − 1)). At f = 0% they stay at base dollars. At 25%, 50% and 100% they move by
    that share of the percentage change in revenue. The scenarios use f = 0%.
  - Amortization = base. It never flexes.
- **One-point sensitivities**, one driver at a time with f = 0%:
  - Growth: 8.4% becomes 9.4% or 7.4%. Revenue and cost of revenue move.
  - Cost share: a line's cost ÷ revenue rises or falls by one point, for example 27.4% to 28.4%. Revenue stays at base.
  - Drivers are ranked by absolute dollar effect on operating income. Equal shifts in cost shares tie by construction, so
    the largest yearly move each driver has actually made is shown beside them.
- **Break-even growth** is solved from the same model at each flex setting, for FY2026 operating income and for FY2026
  operating margin. Income is matched per week (53-week equivalent) and also in total dollars, because FY2027 has an extra
  week. The margin break-even equals base growth at every flex setting, because the base forecast assumes FY2026's margin.
- **Adobe's 35.5% margin target** is GAAP, so the numerator definition matches. The content differs: FY2026 includes $206M of
  goodwill impairment, loss contingency and restructuring charges, which have no line in Adobe's FY2027 target
  reconciliation. They remain in the base cost shares. `scenario.guidance_margin_comparison` shows the gap with and
  without them.
  - $206M is the total of the FY2026 charges Adobe reported. The approximately $228M in that view is not an Adobe figure. It
    is the modelled FY2027 effect of carrying those charges through the base cost allocation: $206M × base FY2027 revenue ÷
    FY2026 revenue.

## Executive report

`reports/adobe_fpa_report.html` is the canonical report. It is one self-contained file that works offline. The PDF is a copy
for reading and sharing.

- **Figures** come from read-only queries. Each is labelled reported (with its audit status), derived, modelled or Adobe
  target. Totals, growth and bridges are recalculated before anything is written; a mismatch stops the run.
- **Explanations** rest on `data/evidence/report_evidence.csv`: the source, date, section, page, quote and the claim it
  supports. A variance is *fully explained in amount* only if charges Adobe disclosed for that line cover it. It is
  *partially explained* if they cover part of it or Adobe names a driver, which compares with the prior year and not with
  the baseline. Otherwise it is *not explained*.
- **Findings** are hypotheses with stated conditions. If the data changes and a condition fails, the finding and any
  recommendation resting on it are withheld, and the report says so.
- **PDF:** Microsoft Edge prints the HTML in headless mode with a temporary profile. Set `EDGE_PATH` if Edge is not in its
  usual folder, or use `--html` to skip the PDF. Both files carry the same report ID. The HTML is identical on every run
  with the same data; the PDF's bytes can differ because it holds a creation time. The PDF test needs `pdftotext`, which
  comes with Git for Windows, and is skipped without it.

## When the FY2026 10-K is filed

1. Run the pipeline. API values from the 10-K replace the release values and become audited. Differences from
   the release are listed for review; both versions stay in `raw`.
2. The run also reports `amortization_to_transcribe`. Add the "Amortization of intangibles" line from the 10-K
   income statement to `data/curated/opex_amortization.csv`, with its accession number, date and URL.
3. Run again. The warning clears, and the expense components must still add up to the reported total.
4. Run the report again. Read the findings and evidence, because some explanations may need the 10-K as their source.

The FY2026 test and FY2027 forecast then use the 10-K figures and its filing date, so they may change slightly. The
method selection cannot.
