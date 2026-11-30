# Database migrations

Keep ordered, additive PostgreSQL schema changes for investigations and queued jobs here. `InvestigationStore.migrate()` applies numbered SQL files once and records each filename in `schema_migrations` under a PostgreSQL advisory transaction lock. Apply the same migrations in development, staging, and production. Preserve existing run, job, event, and evidence rows; do not reset the database to upgrade the schema.
