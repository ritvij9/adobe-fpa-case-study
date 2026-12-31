"""Read SEC Company Facts and the curated CSVs, and append them to the raw layer."""

import csv
import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path

import requests
from psycopg2.extras import Json, execute_values

ROOT = Path(__file__).resolve().parents[2]
RAW_DIR = ROOT / "data" / "raw"
CURATED_DIR = ROOT / "data" / "curated"
GUIDANCE_FILE = ROOT / "data" / "guidance" / "external_guidance.csv"
CIK = 796343
FACTS_URL = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK:010d}.json"
SCALES = {"thousands": 1_000, "millions": 1_000_000, "billions": 1_000_000_000}


class IngestionError(RuntimeError):
    """The sources contradict themselves or data already loaded."""


def download_payload() -> Path:
    """Fetch Company Facts and store it under its content hash; identical content is stored once."""
    agent = os.environ.get("SEC_USER_AGENT") or "Generic-Research-Client/1.0"
    response = requests.get(FACTS_URL, headers={"User-Agent": agent}, timeout=60)
    response.raise_for_status()
    if response.json().get("cik") != CIK:
        raise IngestionError("Company Facts returned a different company")
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"companyfacts_{hashlib.sha256(response.content).hexdigest()}.json"
    if not path.exists():
        path.write_bytes(response.content)
    path.touch()
    return path


def latest_payload() -> Path:
    paths = sorted(RAW_DIR.glob("companyfacts_*.json"), key=lambda p: p.stat().st_mtime)
    if not paths:
        raise IngestionError("No stored SEC payload: run the pipeline once without --offline")
    return paths[-1]


def filing_url(accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{CIK}/{accession.replace('-', '')}/"


def parse_payload(content: bytes, tags: set[tuple[str, str]]):
    """Return (filings, facts) for the mapped tags, keeping every filed version."""
    facts_by_taxonomy = json.loads(content, parse_float=Decimal)["facts"]
    filings, facts = [], []
    for taxonomy, tag in sorted(tags):
        for unit, rows in facts_by_taxonomy.get(taxonomy, {}).get(tag, {}).get("units", {}).items():
            for r in rows:
                filings.append((r["accn"], r["form"], r["filed"], filing_url(r["accn"])))
                facts.append((r["accn"], taxonomy, tag, Json({}), r.get("start"), r["end"],
                              unit, 1, r["val"], "companyfacts", FACTS_URL))
    return filings, facts


def read_curated(periods: dict[tuple[int, str], tuple[str, str]]):
    """Return (filings, facts) from the curated CSVs. Printed values and scales are kept as printed."""
    filings, facts = [], []
    for path in sorted(CURATED_DIR.glob("*.csv")):
        with path.open(newline="", encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                start, end = periods[int(r["fiscal_year"]), r["period_type"]]
                if r["period_end"] != end:
                    raise IngestionError(f"{path.name}: period_end {r['period_end']} is not the fiscal calendar's {end}")
                segment = r.get("segment")
                dimension = {"basis": r["basis"], "segment": segment} if segment else {}
                filings.append((r["accession"], r["form"], r["filing_date"], filing_url(r["accession"])))
                facts.append((r["accession"], "curated", r["metric_code"], Json(dimension),
                              None if r["kind"] == "instant" else start, end,
                              "USD", SCALES[r["scale"]], Decimal(r["value"]), "curated", r["source_url"]))
    return filings, facts


def read_guidance():
    """Return Adobe's public targets in USD millions, for comparison only."""
    with GUIDANCE_FILE.open(newline="", encoding="utf-8") as handle:
        return [(int(r["fiscal_year"]), r["metric_code"],
                 *(Decimal(r[k]) * SCALES[r["scale"]] / 1_000_000 for k in ("low", "high")),
                 r["accession"], r["issued_date"], r["source_url"]) for r in csv.DictReader(handle)]


def load(cur, filings, facts) -> int:
    """Append new filings and facts. Identical rows are ignored; contradictory rows raise."""
    cur.execute("""
        CREATE TEMP TABLE stage_filing (LIKE raw.filing) ON COMMIT DROP;
        CREATE TEMP TABLE stage_fact (
            accession text, taxonomy text, tag text, dimension jsonb, period_start date, period_end date,
            unit text, scale numeric, value numeric, source_channel text, source_url text) ON COMMIT DROP;
    """)
    execute_values(cur, "INSERT INTO stage_filing VALUES %s", sorted(set(filings)), page_size=1000)
    execute_values(cur, "INSERT INTO stage_fact VALUES %s", facts, page_size=1000)

    cur.execute("INSERT INTO raw.filing SELECT DISTINCT * FROM stage_filing ON CONFLICT DO NOTHING")
    cur.execute("""SELECT s.accession FROM stage_filing s JOIN raw.filing f USING (accession)
                   WHERE (s.form, s.filing_date) IS DISTINCT FROM (f.form, f.filing_date)""")
    if conflict := cur.fetchall():
        raise IngestionError(f"Filing metadata conflicts: {sorted({c[0] for c in conflict})}")

    cur.execute("""
        INSERT INTO raw.reported_fact (accession, taxonomy, tag, dimension, period_start, period_end,
                                       unit, scale, value, source_channel, source_url)
        SELECT * FROM stage_fact ON CONFLICT ON CONSTRAINT reported_fact_identity DO NOTHING""")
    added = cur.rowcount
    cur.execute("""
        SELECT s.accession, s.tag, s.period_end, s.value, f.value
        FROM stage_fact s JOIN raw.reported_fact f
          ON (s.accession, s.taxonomy, s.tag, s.dimension, s.period_end, s.unit)
           = (f.accession, f.taxonomy, f.tag, f.dimension, f.period_end, f.unit)
         AND s.period_start IS NOT DISTINCT FROM f.period_start
        WHERE s.value * s.scale <> f.value * f.scale LIMIT 5""")
    if conflict := cur.fetchall():
        raise IngestionError(f"The same filed fact has two values: {conflict}")
    cur.execute("DROP TABLE stage_filing, stage_fact")
    return added
