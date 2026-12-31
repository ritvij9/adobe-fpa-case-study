# Adobe Financial & Business Planning Analytics

An end-to-end FP&A case study built only on Adobe Inc.'s public filings. It loads SEC data into PostgreSQL, traces every
figure to its filing, builds a modelled plan, explains variances, backtests forecasts, tests scenarios and produces an
executive report.

**[Read the executive report (PDF, 14 pages)](reports/adobe_fpa_report.pdf)**

[![First page of the report: key figures and lead consideration](docs/images/report-summary.png)](reports/adobe_fpa_report.pdf)

> Independent project, not affiliated with, authorized or endorsed by Adobe. The plan, forecasts and scenarios are modelled
> by this project. They are not Adobe's budget, forecasts or guidance.

## Why it matters

Finance teams need numbers they can defend: where each came from, what was known at the time, and how far an explanation
really goes. This project applies those habits to a real company, using information anyone can check.

## Key findings

As of December 9, 2026. FY2026 results are unaudited until the 10-K is filed.

- **Growth is expected to slow sharply.** Adobe's FY2027 revenue target implies about 3.1% growth per week, against 10.2% to
  12.1% in each of the last four years.
- **FY2026 operating income missed the modelled baseline by $128M,** less than the $206M of
  impairment, legal and restructuring charges identified in its filings.
- **Growth is the largest swing factor.** Its biggest yearly move is worth about $1.6B of modelled FY2027 operating income.
- **Adobe's margin target needs lower costs than the model carries.** At its target revenue the model gives a 32.6% operating
  margin, against Adobe's 35.5% target.
- **The revenue method's average error was 1.4%** in the backtest and 2.2% in the FY2026 test, against 9.8% and 10.8% for a
  simple benchmark. It extends past growth, so its $29.4B FY2027 forecast sits 5.1% above the midpoint of Adobe's target.

The report's lead consideration is to tie growth in operating expenses to revenue checkpoints.

![Report section with revenue, growth and the annual results table](docs/images/report-performance.png)

## How it works

```mermaid
flowchart LR
    A[SEC Company Facts API] --> R
    B[Figures transcribed from filings] --> R
    G[Adobe's published targets] --> P
    subgraph PostgreSQL
        R[raw<br>every filed version] --> C[core<br>one selected value, with source]
        C --> M[mart<br>analysis views]
        C --> P[plan<br>modelled baseline]
        P --> M
        R --> F[forecast<br>backtest and selection]
        F --> S[scenario<br>sensitivity and break-even]
    end
    M --> X[Executive report<br>HTML and PDF]
    F --> X
    S --> X
    E[Sourced evidence] --> X
```

Each pipeline run is one transaction. If any check fails, nothing changes.

| Capability | What was built | Where |
|---|---|---|
| Financial data engineering | API ingestion, append-only history, repeatable loads | [`ingest.py`](src/adobe_fpa/ingest.py), [`01_raw.sql`](sql/01_raw.sql) |
| SQL and data modelling | Layered PostgreSQL schemas and point-in-time selection | [`02_core.sql`](sql/02_core.sql), [`03_transform.sql`](sql/03_transform.sql), [`05_mart.sql`](sql/05_mart.sql) |
| Data quality and provenance | Reconciliation checks and a source and audit status on every value | [`04_checks.sql`](sql/04_checks.sql) |
| Planning and variance analysis | Baselines using only facts filed before each year; an operating income bridge with no residual | [`06_plan.sql`](sql/06_plan.sql), [`07_variance.sql`](sql/07_variance.sql) |
| Forecasting | Five methods, 13 backtest dates, rules frozen before the full backtest | [`forecast_spec.py`](src/adobe_fpa/forecast_spec.py), [`forecast.py`](src/adobe_fpa/forecast.py) |
| Scenarios and sensitivity | Four scenarios, cost flex, ranked drivers and break-even growth | [`10_scenario.sql`](sql/10_scenario.sql) |
| Executive reporting | Findings withheld automatically if the data stops supporting them; explanations cited to a page | [`report.py`](src/adobe_fpa/report.py), [`report_evidence.csv`](data/evidence/report_evidence.csv) |
| Testing | 105 tests, including independent recalculation and full rebuilds | [`tests/`](tests) |

Rules, formulas and limitations are in **[Methodology](docs/METHODOLOGY.md)**.

## Reproduce it

Written for Windows PowerShell. These steps were followed on December 31, 2026 on Windows 11, in a new copy of the
project with a new PostgreSQL 18 server and empty package caches. That was on the development computer; a separate machine has
not been tested.

**1. Install** [Git](https://git-scm.com/downloads), [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[PostgreSQL](https://www.postgresql.org/download/) 15 or later. uv installs the right Python version and packages by itself.
Microsoft Edge, included with Windows, prints the PDF.

**2. Get the code.** Clone this repository and open PowerShell in its folder.

**3. Create the database.** Connect as the PostgreSQL administrator (adjust the version number):

```powershell
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -h localhost -U postgres
```

Then run these lines. `\password` asks for a new password without showing it:

```sql
CREATE ROLE adobe_fpa_app LOGIN;
\password adobe_fpa_app
CREATE DATABASE adobe_fpa ENCODING 'UTF8' TEMPLATE template0;
GRANT CREATE ON DATABASE adobe_fpa TO adobe_fpa_app;
\q
```

**4. Add your settings.** Copy the example, then put your password in `.env`. Git ignores that file.

```powershell
Copy-Item .env.example .env
notepad .env
```

**5. Run, in this order:**

```powershell
uv run python -m adobe_fpa.pipeline      # download from the SEC, load, check, model
uv run python -m adobe_fpa.report        # write the HTML and PDF report
uv run pytest                            # run the tests; they roll back and change nothing
```

The first command downloads about 4 MB from the SEC's free public API. No account or key is needed. Everything else the
project needs is in `data/`.

**Other options:** `--offline` reuses the last SEC download. `--rebuild` drops this project's schemas and starts again. With
the report, `--html` skips the PDF.

### What you should see

The pipeline ends with its checks and one fingerprint per stage. With the SEC data available on December 31, 2026:

| Stage | Checks | Fingerprint starts with |
|---|---|---|
| Data foundation | 586 pass, 27 not testable | `e9f8beae` |
| Planning | 271 pass | `25f3eefa` |
| Forecast | 57 pass | `c12d82be` |
| Scenarios | 52 pass | `3ed6513f` |

"Not testable" means Adobe did not report a figure the check needs. When Adobe files its FY2026 10-K or revises a figure, some
fingerprints and report numbers will change. [Methodology](docs/METHODOLOGY.md#when-the-fy2026-10-k-is-filed) lists what to do.

## Repository layout

```
data/curated    figures transcribed from filings that the SEC API does not provide
data/evidence   sources behind each explanation in the report
data/guidance   Adobe's published targets, for comparison only
docs            methodology and images
reports         the executive report (HTML is canonical; the PDF is a copy)
sql             schemas, transformations, checks and models, in run order
src/adobe_fpa   ingestion, pipeline, forecasting and report code
tests           automated tests
```

## Data and attribution

- **Source:** U.S. Securities and Exchange Commission, [EDGAR](https://www.sec.gov/search-filings), including the
  [Company Facts API](https://data.sec.gov/api/xbrl/companyfacts/CIK0000796343.json). The SEC allows its public information to
  be [copied and redistributed](https://www.sec.gov/privacy) and asks to be cited. It also asks automated users to identify
  themselves; set `SEC_USER_AGENT` in `.env` to do so.
- **Adobe documents:** the evidence file holds short quotations, each with its document, date, page and link. No Adobe
  documents are included here.
- **Trademarks:** Adobe is either a registered trademark or a trademark of Adobe in the United States and/or other countries.
  The name is used only to identify the company studied.
- **Not investment advice.**

## Licence

The original code and documentation in this project are available under the [MIT License](LICENSE), © 2026 Ritvij Tripathi. It
does not cover SEC data, quotations from Adobe's documents or Adobe's trademarks, which remain subject to their owners' terms.
