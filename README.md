# OpsPilot

OpsPilot is a learning project for evidence-backed service investigations. An engineer asks a question in plain language, optionally supplies a time, and receives a report backed by telemetry evidence.

The Phase 1 vertical slice supports checkout request error-rate investigations. It uses a deterministic planner rule, a standalone MCP telemetry service, a PostgreSQL job table, and a separate worker. It does not call an LLM in Phase 1. See [the HLD](Documentation/HLD.md), [the Phase 1 LLD](Documentation/phase-1/LLD.md), and [the implementation phases](Documentation/implementation-phases.md).

## Services

| Service | Responsibility |
|---|---|
| `api` | Serves the chat page and HTTP API from one origin; saves requests and serves saved results. |
| `worker` | Claims PostgreSQL jobs, selects the supported checkout metrics tool, and saves the report. |
| `mcp` | Exposes the typed `query_metrics` MCP tool and queries Prometheus. |
| `postgres` | Stores investigations, jobs, evidence, reports, and progress events. |

The API and chat UI are one service. The worker and MCP server are separate processes. PostgreSQL is the workflow database and queue in development and production. `LISTEN`/`NOTIFY` wakes workers quickly; a 60-second database scan recovers from missed notifications. The job row is the durable source of truth.

## Run with Docker Compose

Start the OpenTelemetry Demo and its Prometheus service first. The default configuration expects Prometheus at `http://host.docker.internal:9090`.

From the OpsPilot repository root:

```bash
docker compose -f infra/docker/docker-compose.yml up --build
```

Open [http://127.0.0.1:8000/chat](http://127.0.0.1:8000/chat). The first API/worker startup applies the versioned PostgreSQL migration. To point the MCP server at a different Prometheus URL, set `OPSPILOT_PROMETHEUS_URL` in the shell or a Compose `.env` file before starting the stack.

The local Compose file includes development credentials for PostgreSQL. Replace these defaults for any shared or deployed environment. Configure Prometheus access with read-only credentials where authentication is enabled. If the MCP server uses a different Docker DNS name or port, set `OPSPILOT_MCP_ALLOWED_HOSTS` to the comma-separated `Host` values the worker will use, such as `telemetry-tools:8001`.

## Ask through the chat UI

Enter a question such as:

> Why did checkout fail 20 minutes ago?

Or ask “Why did checkout fail?” and OpsPilot uses the request-received time. The selected baseline and incident windows are shown in the UI. Phase 1 supports a question and an optional time; service names and trace IDs are not separate required inputs.

## Submit through the API

```bash
curl -i -X POST http://127.0.0.1:8000/v1/chat \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: checkout-demo-001' \
  -d '{"question":"Why did checkout fail 20 minutes ago?"}'
```

The API returns `202 Accepted` with an investigation ID and the resolved time windows. Follow the saved result using the ID:

```bash
curl http://127.0.0.1:8000/v1/investigations/INVESTIGATION_ID
```

The returned report includes evidence IDs. Read one evidence record with:

```bash
curl http://127.0.0.1:8000/v1/investigations/INVESTIGATION_ID/evidence/EVIDENCE_ID
```

The `/chat` page keeps the investigation ID in its URL so it can reload the saved status and report after a browser refresh. Reusing the same idempotency key with the same question/time returns the original run; reusing it for different input returns `409 Conflict`.

## Run the application processes locally

Install the locked dependencies, including the PostgreSQL extra:

```bash
uv sync --extra postgres
```

Set `OPSPILOT_DATABASE_DSN` to a PostgreSQL database and start these three commands in separate terminals. The database schema is applied at startup.

```bash
uv run uvicorn opspilot.apps.api.main:local_app --factory --host 127.0.0.1 --port 8000
uv run python -m opspilot.apps.worker.main
OPSPILOT_PROMETHEUS_URL=http://127.0.0.1:9090 uv run uvicorn opspilot.apps.mcp.main:app --host 127.0.0.1 --port 8001
```

Set `OPSPILOT_MCP_URL=http://127.0.0.1:8001/mcp` for the worker process when it is not using the Compose network. For a real investigation, the Demo must be generating checkout traffic and Prometheus must have ingested it.

Optional API credentials can be supplied through `OPSPILOT_API_CREDENTIALS`, a path to a JSON array of `{ "principal", "role", "token" }` objects. Roles are `operator` and `reviewer`; without this variable the API runs in local-development mode. Do not use local-development mode on an internet-accessible deployment.

## Phase 1 boundaries

- The worker deterministically routes supported checkout failure/error questions to `query_metrics`.
- MCP validates the service, intent, and time windows and queries Prometheus through a reviewed query template.
- Empty telemetry windows produce an insufficient-evidence report; they are not described as measured zero errors.
- An unsupported question receives an explicit unsupported outcome without an unrelated telemetry query.
- Traces, logs, flag-change correlation, LLM planning, retries/lease recovery, editable linked runs, and evaluations are later phases.

## Repository layout

| Path | Responsibility |
|---|---|
| `opspilot/apps/api` | Chat UI and investigation HTTP API. |
| `opspilot/apps/worker` | PostgreSQL queue consumer and Phase 1 investigation workflow. |
| `opspilot/apps/mcp` | Standalone read-only Prometheus MCP tool server. |
| `opspilot/investigations.py` | PostgreSQL transactions for accepting, claiming, reading, and completing runs. |
| `opspilot/time_window.py` | Deterministic time interpretation and baseline/window calculation. |
| `migrations` | Versioned PostgreSQL schema. |
| `infra/docker/docker-compose.yml` | Same four service boundaries for local development. |
| `Documentation` | HLD, Phase 1 LLD, and delivery phases. |
