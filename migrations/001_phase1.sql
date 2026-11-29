CREATE TABLE IF NOT EXISTS investigation_runs (
    id UUID PRIMARY KEY,
    requester TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL,
    question TEXT NOT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    anchor_at TIMESTAMPTZ NOT NULL,
    anchor_source TEXT NOT NULL CHECK (anchor_source IN ('explicit_time','question_time','request_time')),
    requested_start TIMESTAMPTZ,
    requested_end TIMESTAMPTZ,
    incident_start TIMESTAMPTZ NOT NULL,
    incident_end TIMESTAMPTZ NOT NULL,
    baseline_start TIMESTAMPTZ NOT NULL,
    baseline_end TIMESTAMPTZ NOT NULL,
    ingestion_lag_seconds INTEGER NOT NULL CHECK (ingestion_lag_seconds >= 0),
    status TEXT NOT NULL CHECK (status IN ('queued','running','completed','failed')),
    report JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (requester, idempotency_key)
);
CREATE TABLE IF NOT EXISTS investigation_jobs (
    investigation_id UUID PRIMARY KEY REFERENCES investigation_runs(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('ready','running','completed','failed')),
    enqueued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS investigation_jobs_ready_order
    ON investigation_jobs (enqueued_at, investigation_id) WHERE status = 'ready';
CREATE TABLE IF NOT EXISTS run_events (
    sequence BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    investigation_id UUID NOT NULL REFERENCES investigation_runs(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_events_cursor
    ON run_events (investigation_id, sequence);
CREATE TABLE IF NOT EXISTS run_evidence (
    investigation_id UUID NOT NULL REFERENCES investigation_runs(id) ON DELETE CASCADE,
    evidence_id TEXT NOT NULL,
    source TEXT NOT NULL,
    service TEXT NOT NULL,
    intent TEXT NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (investigation_id, evidence_id)
);
