ALTER TABLE investigation_jobs
    ADD COLUMN planning_deadline TIMESTAMPTZ,
    ADD COLUMN tool_calls SMALLINT NOT NULL DEFAULT 0 CHECK (tool_calls BETWEEN 0 AND 12),
    ADD COLUMN model_calls SMALLINT NOT NULL DEFAULT 0 CHECK (model_calls BETWEEN 0 AND 3);
