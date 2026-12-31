# Adobe FP&A Case Study: Data Foundation

A public-company FP&A case study built on Adobe Inc.'s financial disclosures. It is independent and
not affiliated with Adobe. This stage loads SEC data into PostgreSQL, traces every value to the filing
it came from, and refuses to publish results that do not reconcile. It then builds a modelled planning
baseline for each year and compares it with reported results.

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
uv run pytest                                    # needs one completed run; changes nothing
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
  comparison and never feed the baseline. **The FY2026 comparison is provisional:** the target
  excluded the planned Semrush acquisition, and whether actual FY2026 revenue includes any Semrush revenue has not
  yet been verified.

## When the FY2026 10-K is filed

1. Run the pipeline. API values from the 10-K replace the release values and become audited. Differences from
   the release are listed for review; both versions stay in `raw`.
2. The run also reports `amortization_to_transcribe`. Add the "Amortization of intangibles" line from the 10-K
   income statement to `data/curated/opex_amortization.csv`, with its accession number, date and URL.
3. Run again. The warning clears, and the expense components must still add up to the reported total.
