-- Raw layer: append-only facts exactly as filed. Never updated or deleted by a normal run.
CREATE SCHEMA IF NOT EXISTS raw;

CREATE TABLE IF NOT EXISTS raw.ingestion_run (
    run_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at      timestamptz,
    pipeline_version text NOT NULL,
    payload_sha256   text NOT NULL,
    payload_url      text NOT NULL,
    facts_added      integer
);

CREATE TABLE IF NOT EXISTS raw.filing (
    accession   text PRIMARY KEY CHECK (accession ~ '^\d{10}-\d{2}-\d{6}$'),
    form        text NOT NULL,
    filing_date date NOT NULL,
    url         text NOT NULL
);

-- value is as reported; scale converts it to whole units (1 for API data, 1000 or 1000000 for
-- figures transcribed from statements printed in thousands or millions).
CREATE TABLE IF NOT EXISTS raw.reported_fact (
    fact_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    accession      text NOT NULL REFERENCES raw.filing,
    taxonomy       text NOT NULL,
    tag            text NOT NULL,
    dimension      jsonb NOT NULL DEFAULT '{}',
    period_start   date,
    period_end     date NOT NULL,
    duration_days  integer GENERATED ALWAYS AS (period_end - period_start + 1) STORED,
    unit           text NOT NULL,
    scale          numeric NOT NULL CHECK (scale > 0),
    value          numeric NOT NULL,
    source_channel text NOT NULL CHECK (source_channel IN ('companyfacts', 'curated')),
    source_url     text NOT NULL,
    CHECK (period_start IS NULL OR period_start <= period_end),
    CONSTRAINT reported_fact_identity UNIQUE NULLS NOT DISTINCT
        (accession, taxonomy, tag, dimension, period_start, period_end, unit)
);
