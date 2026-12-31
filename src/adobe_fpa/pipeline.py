"""Build the database: python -m adobe_fpa.pipeline [--offline] [--rebuild]"""

import argparse
import hashlib
import sys
from pathlib import Path

import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import execute_values

from . import __version__, forecast, ingest

SQL_DIR = ingest.ROOT / "sql"


class DataQualityError(RuntimeError):
    """At least one data-quality check failed."""


def connect():
    """Connect using the PG* variables in .env; libpq reads them from the environment."""
    load_dotenv(ingest.ROOT / ".env")
    return psycopg2.connect(connect_timeout=10)


def execute_file(cur, name: str) -> None:
    cur.execute((SQL_DIR / name).read_text(encoding="utf-8"))


def raise_failures(cur, table: str) -> None:
    cur.execute(f"SELECT check_name, subject, expected, actual FROM {table} WHERE status = 'fail' ORDER BY 1, 2")
    if failures := cur.fetchall():
        lines = "\n".join(f"  {c}: {s} expected={e} actual={a}" for c, s, e, a in failures)
        raise DataQualityError(f"{len(failures)} check(s) failed; nothing was changed:\n{lines}")


def transform(cur) -> None:
    """Rebuild selected facts, checks and views from raw. Expects a freshly created core schema."""
    execute_file(cur, "03_transform.sql")
    execute_file(cur, "04_checks.sql")
    raise_failures(cur, "core.dq_result")
    execute_file(cur, "05_mart.sql")


def plan(cur) -> None:
    """Rebuild the modelled baseline and the variance views from the transformed facts."""
    try:
        execute_file(cur, "06_plan.sql")
    except psycopg2.errors.NotNullViolation as error:
        raise DataQualityError(f"A baseline input is missing; nothing was changed:\n  {error}") from error
    execute_values(cur, "INSERT INTO plan.external_guidance VALUES %s", ingest.read_guidance())
    execute_file(cur, "07_variance.sql")
    raise_failures(cur, "plan.dq_result")


def make_forecasts(cur) -> None:
    """Rebuild the backtest, method selection, FY2026 test and FY2027 forecast."""
    execute_file(cur, "08_forecast.sql")
    forecast.build(cur)
    execute_file(cur, "09_forecast_checks.sql")
    raise_failures(cur, "forecast.dq_result")


def make_scenarios(cur) -> None:
    """Rebuild the FY2027 scenarios, sensitivities and break-evens. Skipped if the forecast itself is blank."""
    cur.execute("SELECT count(*) FROM forecast.fy2027_forecast WHERE forecast_usd_m IS NULL")
    if cur.fetchone()[0]:
        cur.execute("DROP SCHEMA IF EXISTS scenario CASCADE")
        return
    execute_file(cur, "10_scenario.sql")
    raise_failures(cur, "scenario.dq_result")


def run(conn, payload: Path, rebuild: bool = False) -> int:
    """Run every step in the caller's transaction and return the number of new raw facts."""
    content = payload.read_bytes()
    with conn.cursor() as cur:
        if rebuild:
            cur.execute("DROP SCHEMA IF EXISTS mart, scenario, forecast, plan, core, raw CASCADE")
        execute_file(cur, "01_raw.sql")
        execute_file(cur, "02_core.sql")
        cur.execute("""INSERT INTO raw.ingestion_run (pipeline_version, payload_sha256, payload_url)
                       VALUES (%s, %s, %s) RETURNING run_id""",
                    (__version__, hashlib.sha256(content).hexdigest(), ingest.FACTS_URL))
        run_id = cur.fetchone()[0]

        cur.execute("SELECT taxonomy, tag FROM core.metric_tag_map WHERE taxonomy <> 'curated'")
        filings, facts = ingest.parse_payload(content, set(cur.fetchall()))
        cur.execute("SELECT fiscal_year, period_type, period_start::text, period_end::text FROM core.fiscal_period")
        curated = ingest.read_curated({(fy, pt): (s, e) for fy, pt, s, e in cur.fetchall()})
        added = ingest.load(cur, filings + curated[0], facts + curated[1])

        transform(cur)
        plan(cur)
        make_forecasts(cur)
        make_scenarios(cur)
        cur.execute("UPDATE raw.ingestion_run SET finished_at = clock_timestamp(), facts_added = %s WHERE run_id = %s",
                    (added, run_id))
    return added


def hash_queries(conn, queries: list[str]) -> str:
    digest = hashlib.sha256()
    with conn.cursor() as cur:
        for query in queries:
            cur.execute(query)
            for row in cur:
                digest.update(repr(tuple(None if v is None else str(v) for v in row)).encode())
    return digest.hexdigest()


def fingerprint(conn) -> str:
    """Hash of the data foundation's results, using natural keys so it is stable across rebuilds."""
    return hash_queries(conn, [
        """SELECT metric_code, fiscal_year, period_type, trim_scale(value_usd_m), source_status, audit_status,
                  selection_reason, version_count, sources FROM mart.financial_fact ORDER BY 1, 2, 3""",
        """SELECT basis, fiscal_year, segment, trim_scale(revenue), trim_scale(cost_of_revenue),
                  trim_scale(gross_profit) FROM mart.segment_annual ORDER BY 1, 2, 3""",
        "SELECT check_name, subject, status FROM core.dq_result ORDER BY 1, 2",
    ])


def plan_fingerprint(conn) -> str:
    """Hash of the baseline, its assumptions and the variance results."""
    return hash_queries(conn, [
        "SELECT budget_year, assumption_code, round(value, 10) FROM plan.assumption ORDER BY 1, 2",
        """SELECT fiscal_year, period_type, metric_code, round(baseline_usd_m, 6), round(variance_usd_m, 6),
                  variance_status, direction, review_flag FROM mart.budget_vs_actual ORDER BY 1, 2, 3""",
        """SELECT fiscal_year, period_type, step_order, round(amount_usd_m, 6)
           FROM mart.operating_income_bridge ORDER BY 1, 2, 3""",
        "SELECT fiscal_year, adobe_target_low, adobe_target_high FROM mart.guidance_comparison ORDER BY 1",
    ])


def forecast_fingerprint(conn) -> str:
    """Hash of every forecast, the selection and the accuracy measures."""
    return hash_queries(conn, [
        """SELECT origin_id, target, method, horizon, round(forecast_usd_m, 3), invalid_reason
           FROM forecast.prediction ORDER BY 1, 2, 3, 4""",
        "SELECT target, method, selected, decision FROM forecast.selection ORDER BY 1, 2",
        "SELECT purpose, target, method, scope, n, round(wape, 6), round(signed_bias, 6) FROM forecast.accuracy ORDER BY 1, 2, 3, 4",
    ])


def scenario_fingerprint(conn) -> str:
    """Hash of every scenario, sensitivity and break-even result."""
    return hash_queries(conn, [
        "SELECT scenario, period_type, round(revenue, 4), round(operating_income, 4) FROM scenario.scenario_line ORDER BY 1, 2",
        "SELECT driver, change, round(income_effect, 4), effect_rank FROM scenario.sensitivity ORDER BY 1, 2",
        "SELECT growth, opex_flex, round(operating_income, 4) FROM scenario.sensitivity_grid ORDER BY 1, 2",
        "SELECT target, opex_flex, round(break_even_growth, 8) FROM scenario.break_even ORDER BY 1, 2",
    ])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="use the latest stored SEC payload")
    parser.add_argument("--rebuild", action="store_true", help="drop all project schemas and rebuild from empty")
    args = parser.parse_args()

    conn = connect()
    try:
        payload = ingest.latest_payload() if args.offline else ingest.download_payload()
        with conn:
            added = run(conn, payload, args.rebuild)
        with conn.cursor() as cur:
            cur.execute("SELECT status, count(*) FROM core.dq_result GROUP BY 1 ORDER BY 1")
            checks = ", ".join(f"{n} {s}" for s, n in cur.fetchall())
            cur.execute("SELECT check_name, subject, detail FROM core.dq_result WHERE status = 'warn' ORDER BY 1, 2")
            for warning in cur.fetchall():
                print("review:", *warning)
            cur.execute("SELECT count(*) FROM plan.dq_result")
            plan_checks = cur.fetchone()[0]
            cur.execute("SELECT status, count(*) FROM forecast.dq_result GROUP BY 1 ORDER BY 1")
            forecast_checks = ", ".join(f"{n} {s}" for s, n in cur.fetchall())
            cur.execute("""SELECT DISTINCT o.purpose, p.target, p.method, p.invalid_reason FROM forecast.prediction p
                           JOIN forecast.run_origin o USING (origin_id)
                           WHERE p.invalid_reason IS NOT NULL ORDER BY 1, 2, 3, 4""")
            for invalid in cur.fetchall():
                print("invalid forecast:", *invalid)
        print(f"raw facts added: {added}\nchecks: {checks}\nresult fingerprint: {fingerprint(conn)}")
        print(f"planning checks: {plan_checks} pass\nplanning fingerprint: {plan_fingerprint(conn)}")
        print(f"forecast checks: {forecast_checks}\nforecast fingerprint: {forecast_fingerprint(conn)}")
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('scenario.dq_result')")
            if cur.fetchone()[0] is None:
                print("scenarios skipped: the FY2027 forecast is invalid")
            else:
                cur.execute("SELECT count(*) FROM scenario.dq_result")
                print(f"scenario checks: {cur.fetchone()[0]} pass\nscenario fingerprint: {scenario_fingerprint(conn)}")
        return 0
    except (DataQualityError, ingest.IngestionError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
