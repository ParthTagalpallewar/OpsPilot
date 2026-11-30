# Phase 7 release and recovery

## Deployment contract

Development, rehearsal, staging, and production use the same Compose manifest and four deployment units. API and chat UI share a process. Worker replicas claim jobs in PostgreSQL. The internal MCP service reads the configured telemetry backends. The API, worker, and MCP commands run from one image.

| Input | Purpose |
|---|---|
| `OPSPILOT_IMAGE` | Shared application image. Use a registry digest when deploying a published candidate. |
| `OPSPILOT_API_CREDENTIALS_FILE` | Host path to the bearer credential JSON file mounted into the API. |
| `OPSPILOT_DB_PASSWORD_PATH` | Host path to the PostgreSQL password file mounted into PostgreSQL, the API, and worker. |
| `OPSPILOT_API_PORT`, `POSTGRES_PORT` | Loopback port bindings. Keep PostgreSQL internal and terminate HTTPS at the deployment boundary. |
| `OPSPILOT_PROMETHEUS_URL`, `OPSPILOT_JAEGER_URL`, `OPSPILOT_OPENSEARCH_URL` | Read endpoints accessible only from MCP. Use backend read identities or an authenticated read gateway. Keep MCP internal. |
| `OPSPILOT_TELEMETRY_CREDENTIALS_FILE` | JSON object keyed by `prometheus`, `jaeger`, `opensearch`, or `loki` with read-only bearer tokens. MCP sends them only over HTTPS and rejects redirects. The checked-in empty file is used for sources that accept reads without tokens. |
| `OPSPILOT_ENVIRONMENT` | Matches the Demo flag audit environment. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Collector receiving operational spans and metrics. |
| `OPSPILOT_MODEL_ENDPOINT`, `OPSPILOT_MODEL`, `OPSPILOT_MODEL_TOKEN` | Optional model adapter configuration. The deterministic workflow handles provider unavailability. |

Pin the registry manifest digest and record the OCI platform when publishing. The Dockerfile pins Python and uv, and the Compose manifest pins PostgreSQL 17. The lockfile fixes the Python dependencies. Each image includes ordered migrations. All deployed roles use the same role-specific launch command in each environment. Configuration changes addresses, credentials, ports and replica counts.

Use the [Demo repository audit instructions](../../../../opentelemetry-demo/src/flagd-ui/FLAG_CHANGE_AUDIT.md) with Demo base commit `155d637d` and the Phase 4 producer change. The Demo exports to its Collector and searchable telemetry stores. A different compatible Demo checkout can be configured through backend URLs.

## Start and inspect

Provision both secret files outside the repository. Make them readable by the mapped container user through the deployment's secret mount. When upgrading an existing PostgreSQL volume, the password file must match the existing role password. Initializing a container with a new password file does not rotate an existing database role.

From the repository root, build one image and use it in all roles.

```sh
docker compose -f infra/docker/docker-compose.yml build api
docker compose -f infra/docker/docker-compose.yml up -d --no-build --wait --scale worker=2
```

For an image published under an immutable digest, set `OPSPILOT_IMAGE`, pull the services, and use the same `up --no-build` command. PostgreSQL checks connectivity before application startup. API `/health` checks the process and `/ready` checks the migrated database. MCP `/health` checks its process. Telemetry backend outages are reported as partial evidence and do not make the MCP process unhealthy. Use worker claim, retry, and queue age metrics to verify progress. Idle workers check for shutdown during notification waits while retaining the 60-second fallback database scan. The worker grace period allows a bounded in-flight investigation to finish.

## Backup, restore, and rollback

Take a database backup before each release. Protect the dump like the database. These commands assume the default database role and name. Substitute the configured values where needed.

```sh
docker compose -f infra/docker/docker-compose.yml exec -T postgres \
  pg_dump -U opspilot -d opspilot --format=custom > opspilot.dump
```

Restore into a fresh Compose project with a different project name, separate database volume, and distinct port bindings. Set distinct `OPSPILOT_API_PORT` and `POSTGRES_PORT` values before running the commands below. Start its PostgreSQL service first and restore before starting API and worker.

```sh
docker compose -p opspilot-restore -f infra/docker/docker-compose.yml up -d --no-build --wait postgres
docker compose -p opspilot-restore -f infra/docker/docker-compose.yml exec -T postgres \
  pg_restore --exit-on-error --no-owner --no-privileges -U opspilot -d opspilot < opspilot.dump
docker compose -p opspilot-restore -f infra/docker/docker-compose.yml up -d --no-build --wait
```

Verify a completed report and its evidence. Verify a pending job resumes. Keep the previous image until both checks pass. To roll back an incompatible schema change, stop writers and restore the pre-upgrade backup into a fresh volume before starting the previous image. A restore replaces data newer than the dump when traffic is cut over. Keep the newer database and assess those writes before switching.

## Release gates

- All pinned deterministic cases pass and no case produces an invalid citation or unauthorized read.
- A controlled live checkout fault has separately inspectable flag and impact evidence, and a revised healthy window abstains when attribution is unsupported.
- A missing source produces a useful partial report.
- An interrupted worker does not publish under an expired claim. A replacement resumes within the configured lease and retry windows.
- Confirm a backup restores a pending job, a completed report, and its evidence.
- Record image digest, Demo revision, model and evaluation versions, measured latency and recovery, and any failures before release approval.

See the [release rehearsal record](release-rehearsal.md) for image IDs and measured results.
