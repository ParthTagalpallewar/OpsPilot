-- API and worker can start together. Release the setup lock on commit.
SELECT pg_advisory_xact_lock(530411699);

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
    status TEXT NOT NULL CHECK (status IN ('queued','running','retrying','cancel_requested','completed','failed','cancelled')),
    report JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    cancel_requested_at TIMESTAMPTZ,
    UNIQUE (requester, idempotency_key)
);


-- Upgrade existing installations in place. Each saved run keeps its ID and job.
ALTER TABLE investigation_runs
    DROP COLUMN IF EXISTS parent_investigation_id,
    DROP COLUMN IF EXISTS root_investigation_id,
    DROP COLUMN IF EXISTS revision;

CREATE TABLE IF NOT EXISTS investigation_jobs (
    investigation_id UUID PRIMARY KEY REFERENCES investigation_runs(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('ready','running','retryable','cancel_requested','completed','dead_letter','cancelled')),
    enqueued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at TIMESTAMPTZ,
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_by TEXT,
    claim_token UUID,
    lease_expires_at TIMESTAMPTZ,
    heartbeat_at TIMESTAMPTZ,
    last_error_code TEXT,
    last_error_summary TEXT,
    cancel_requested_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    planning_deadline TIMESTAMPTZ,
    tool_calls SMALLINT NOT NULL DEFAULT 0 CHECK (tool_calls BETWEEN 0 AND 12),
    model_calls SMALLINT NOT NULL DEFAULT 0 CHECK (model_calls BETWEEN 0 AND 3),
    model_input_tokens BIGINT NOT NULL DEFAULT 0,
    model_output_tokens BIGINT NOT NULL DEFAULT 0,
    model_usage_responses INTEGER NOT NULL DEFAULT 0,
    model_priced_responses INTEGER NOT NULL DEFAULT 0,
    model_cost_usd NUMERIC NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS investigation_jobs_ready_order
    ON investigation_jobs (enqueued_at, investigation_id) WHERE status = 'ready';
CREATE INDEX IF NOT EXISTS investigation_jobs_eligible
    ON investigation_jobs (available_at, enqueued_at, investigation_id)
    WHERE status IN ('ready','retryable');
CREATE INDEX IF NOT EXISTS investigation_jobs_expired_lease
    ON investigation_jobs (lease_expires_at, enqueued_at, investigation_id)
    WHERE status = 'running';

CREATE TABLE IF NOT EXISTS run_events (
    sequence BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    investigation_id UUID NOT NULL REFERENCES investigation_runs(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_type TEXT NOT NULL DEFAULT 'status',
    stage TEXT,
    message TEXT,
    attempt INTEGER,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS run_events_cursor ON run_events (investigation_id, sequence);

CREATE TABLE IF NOT EXISTS run_evidence (
    investigation_id UUID NOT NULL REFERENCES investigation_runs(id) ON DELETE CASCADE,
    evidence_id TEXT NOT NULL,
    source TEXT NOT NULL,
    service TEXT NOT NULL,
    operation_name TEXT NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (investigation_id, evidence_id)
);

-- Fail during startup if an existing database predates the current schema.
SELECT planning_deadline, model_cost_usd FROM investigation_jobs LIMIT 0;
SELECT operation_name FROM run_evidence LIMIT 0;

-- Publish all runbook vectors together; different worker versions can coexist.
CREATE TABLE IF NOT EXISTS runbook_embedding_indexes (
    model TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    catalog_sha256 TEXT NOT NULL,
    catalog_version INTEGER NOT NULL CHECK (catalog_version >= 1),
    vectors JSONB NOT NULL CHECK (jsonb_typeof(vectors) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (model, model_revision, catalog_sha256)
);
