-- Additive Phase 2 schema. Existing Phase 1 rows are preserved.

ALTER TABLE investigation_runs
    DROP CONSTRAINT IF EXISTS investigation_runs_status_check;
ALTER TABLE investigation_runs
    ADD CONSTRAINT investigation_runs_status_check
    CHECK (status IN (
        'queued', 'running', 'retrying', 'cancel_requested',
        'completed', 'failed', 'cancelled'
    ));

ALTER TABLE investigation_runs
    ADD COLUMN IF NOT EXISTS parent_investigation_id UUID
        REFERENCES investigation_runs(id),
    ADD COLUMN IF NOT EXISTS root_investigation_id UUID
        REFERENCES investigation_runs(id),
    ADD COLUMN IF NOT EXISTS revision INTEGER,
    ADD COLUMN IF NOT EXISTS cancel_requested_at TIMESTAMPTZ;

UPDATE investigation_runs
SET root_investigation_id = id, revision = 1
WHERE root_investigation_id IS NULL OR revision IS NULL;

ALTER TABLE investigation_runs
    ALTER COLUMN root_investigation_id SET NOT NULL,
    ALTER COLUMN revision SET NOT NULL,
    ADD CONSTRAINT investigation_runs_revision_positive CHECK (revision >= 1);

CREATE UNIQUE INDEX IF NOT EXISTS investigation_runs_root_revision
    ON investigation_runs (root_investigation_id, revision);
CREATE INDEX IF NOT EXISTS investigation_runs_parent
    ON investigation_runs (parent_investigation_id);

ALTER TABLE investigation_jobs
    DROP CONSTRAINT IF EXISTS investigation_jobs_status_check;
-- Phase 1 terminal job failures become retained Phase 2 dead letters.
UPDATE investigation_jobs SET status='dead_letter' WHERE status='failed';
ALTER TABLE investigation_jobs
    ADD CONSTRAINT investigation_jobs_status_check
    CHECK (status IN (
        'ready', 'running', 'retryable', 'cancel_requested',
        'completed', 'dead_letter', 'cancelled'
    ));

ALTER TABLE investigation_jobs
    ADD COLUMN IF NOT EXISTS attempt INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 5,
    ADD COLUMN IF NOT EXISTS available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS claimed_by TEXT,
    ADD COLUMN IF NOT EXISTS claim_token UUID,
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_error_code TEXT,
    ADD COLUMN IF NOT EXISTS last_error_summary TEXT,
    ADD COLUMN IF NOT EXISTS cancel_requested_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS finished_at TIMESTAMPTZ;

-- A Phase 1 worker may have left a job running without ownership metadata.
-- Make it immediately recoverable after Phase 2 is deployed.
UPDATE investigation_jobs
SET lease_expires_at = now()
WHERE status = 'running' AND lease_expires_at IS NULL;

ALTER TABLE investigation_jobs
    ADD CONSTRAINT investigation_jobs_attempt_nonnegative CHECK (attempt >= 0),
    ADD CONSTRAINT investigation_jobs_max_attempts_positive CHECK (max_attempts >= 1);

CREATE INDEX IF NOT EXISTS investigation_jobs_eligible
    ON investigation_jobs (available_at, enqueued_at, investigation_id)
    WHERE status IN ('ready', 'retryable');
CREATE INDEX IF NOT EXISTS investigation_jobs_expired_lease
    ON investigation_jobs (lease_expires_at, enqueued_at, investigation_id)
    WHERE status = 'running';

ALTER TABLE run_events
    ADD COLUMN IF NOT EXISTS event_type TEXT NOT NULL DEFAULT 'status',
    ADD COLUMN IF NOT EXISTS stage TEXT,
    ADD COLUMN IF NOT EXISTS message TEXT,
    ADD COLUMN IF NOT EXISTS attempt INTEGER,
    ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
