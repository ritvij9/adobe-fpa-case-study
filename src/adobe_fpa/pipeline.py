"""Build the database: python -m adobe_fpa.pipeline [--offline] [--rebuild]"""

import argparse
import hashlib
import sys
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

from . import __version__, ingest

SQL_DIR = ingest.ROOT / "sql"


class DataQualityError(RuntimeError):
    """At least one data-quality check failed."""


def connect():
    """Connect using the PG* variables in .env; libpq reads them from the environment."""
    load_dotenv(ingest.ROOT / ".env")
    return psycopg2.connect(connect_timeout=10)


def execute_file(cur, name: str) -> None:
    cur.execute((SQL_DIR / name).read_text(encoding="utf-8"))


def transform(cur) -> None:
    """Rebuild selected facts, checks and views from raw. Expects a freshly created core schema."""
    execute_file(cur, "03_transform.sql")
    execute_file(cur, "04_checks.sql")
    cur.execute("""SELECT check_name, subject, expected, actual, detail
                   FROM core.dq_result WHERE status = 'fail' ORDER BY 1, 2""")
    if failures := cur.fetchall():
        lines = "\n".join(f"  {c}: {s} expected={e} actual={a} {d or ''}" for c, s, e, a, d in failures)
        raise DataQualityError(f"{len(failures)} check(s) failed; nothing was changed:\n{lines}")
    execute_file(cur, "05_mart.sql")


def run(conn, payload: Path, rebuild: bool = False) -> int:
    """Run every step in the caller's transaction and return the number of new raw facts."""
    content = payload.read_bytes()
    with conn.cursor() as cur:
        if rebuild:
            cur.execute("DROP SCHEMA IF EXISTS mart, core, raw CASCADE")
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
        cur.execute("UPDATE raw.ingestion_run SET finished_at = clock_timestamp(), facts_added = %s WHERE run_id = %s",
                    (added, run_id))
    return added


def fingerprint(conn) -> str:
    """Hash of all analytical results, using natural keys so it is stable across rebuilds."""
    queries = [
        """SELECT metric_code, fiscal_year, period_type, trim_scale(value_usd_m), source_status, audit_status,
                  selection_reason, version_count, sources FROM mart.financial_fact ORDER BY 1, 2, 3""",
        """SELECT basis, fiscal_year, segment, trim_scale(revenue), trim_scale(cost_of_revenue),
                  trim_scale(gross_profit) FROM mart.segment_annual ORDER BY 1, 2, 3""",
        "SELECT check_name, subject, status FROM core.dq_result ORDER BY 1, 2",
    ]
    digest = hashlib.sha256()
    with conn.cursor() as cur:
        for query in queries:
            cur.execute(query)
            for row in cur:
                digest.update(repr(tuple(None if v is None else str(v) for v in row)).encode())
    return digest.hexdigest()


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
        print(f"raw facts added: {added}\nchecks: {checks}\nresult fingerprint: {fingerprint(conn)}")
        return 0
    except (DataQualityError, ingest.IngestionError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
