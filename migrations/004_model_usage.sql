ALTER TABLE investigation_jobs
    ADD COLUMN model_input_tokens BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN model_output_tokens BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN model_usage_responses INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN model_priced_responses INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN model_cost_usd NUMERIC NOT NULL DEFAULT 0;
