# OpsPilot

OpsPilot is a learning project for evidence-backed service investigations. An engineer asks a question in plain language, optionally supplies a time, and receives a report backed by telemetry evidence.

Phase 1 delivers a live Prometheus investigation for checkout. Phase 2 adds recoverable PostgreSQL jobs, worker leases, retries, durable progress, cancellation, and linked time-window revisions. Phase 3 adds catalog-based service selection and a deterministic metrics → traces → logs investigation through MCP. These phases do not call an LLM. See [the HLD](Documentation/HLD.md), [the Phase 1 LLD](Documentation/phase-1/LLD.md), [the Phase 2 LLD](Documentation/phase2/LLD.md), [the Phase 3 LLD](Documentation/phase3/LLD.md), and [the implementation phases](Documentation/implementation-phases.md).

## Services

| Service | Responsibility |
|---|---|
| `api` | Serves the chat page and HTTP API from one origin; saves requests and serves saved results. |
| `worker` | Claims jobs, resolves the service and metric intent from the catalog, orchestrates bounded telemetry tools, and saves the cited report. |
| `mcp` | Exposes typed, read-only tools for Prometheus metrics, Jaeger traces, and OpenSearch or Loki logs. |
| `postgres` | Stores investigations, jobs, evidence, reports, and progress events. |

The API and chat UI are one service. The worker and MCP server are separate processes. PostgreSQL is the workflow database and queue in development and production. `LISTEN`/`NOTIFY` wakes workers quickly; a database scan (up to 60 seconds while idle) recovers from missed notifications. The job row is the durable source of truth. Each worker claim has an expiring lease and fencing token, so a stale worker cannot publish after another worker takes over.

## Run with Docker Compose

Start the OpenTelemetry Demo and its telemetry backends first. Compose defaults are Prometheus `http://host.docker.internal:9090`, Jaeger `http://host.docker.internal:50070/jaeger/ui`, and OpenSearch `http://host.docker.internal:50069`.

Generate a PostgreSQL password, save it in a file, and set `OPSPILOT_DB_PASSWORD_PATH` to the absolute path. Create a JSON array of operator credentials and set `OPSPILOT_API_CREDENTIALS_FILE` to its absolute path. Each entry has `principal`, `role`, and a randomly generated `token` of at least 32 characters. Keep that file outside version control and readable by the API container. Enter the token in chat or pass it as an `Authorization: Bearer` header.

From the OpsPilot repository root:

```bash
docker compose -f infra/docker/docker-compose.yml build api
docker compose -f infra/docker/docker-compose.yml up --no-build
```

Open [http://127.0.0.1:8000/chat](http://127.0.0.1:8000/chat). The first API/worker startup applies the versioned PostgreSQL migration. Set `OPSPILOT_PROMETHEUS_URL`, `OPSPILOT_JAEGER_URL`, or `OPSPILOT_OPENSEARCH_URL` in the shell or a Compose `.env` file when your telemetry backends use different addresses. For a Loki deployment, set `OPSPILOT_OPENSEARCH_URL=` and supply `OPSPILOT_LOKI_URL`. The MCP server reads these URLs; the worker does not receive backend credentials.

Configure Prometheus access with read-only credentials where authentication is enabled. If the MCP server uses a different Docker DNS name or port, set `OPSPILOT_MCP_ALLOWED_HOSTS` to the comma-separated `Host` values the worker will use, such as `telemetry-tools:8001`.

## Ask through the chat UI

Enter a question such as:

> Why did checkout fail 20 minutes ago?

Or ask “Why did checkout fail?” and OpsPilot uses the request-received time. The selected baseline and incident windows are shown in the UI. Service names are resolved from the question and the catalog; trace IDs are discovered from traces. Neither is a separate required input.

## Submit through the API

Set `OPSPILOT_ACCESS_TOKEN` to your operator token for these commands.

```bash
curl -H "Authorization: Bearer $OPSPILOT_ACCESS_TOKEN" -i -X POST http://127.0.0.1:8000/v1/chat \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: checkout-demo-001' \
  -d '{"question":"Why did checkout fail 20 minutes ago?"}'
```

The API returns `202 Accepted` with an investigation ID and the resolved time windows. Follow the saved result using the ID:

```bash
curl -H "Authorization: Bearer $OPSPILOT_ACCESS_TOKEN" http://127.0.0.1:8000/v1/investigations/INVESTIGATION_ID
```

The returned report includes evidence IDs. Read one evidence record with:

```bash
curl -H "Authorization: Bearer $OPSPILOT_ACCESS_TOKEN" http://127.0.0.1:8000/v1/investigations/INVESTIGATION_ID/evidence/EVIDENCE_ID
```

The `/chat` page keeps the investigation ID in its URL so it can reload the saved status and report after a browser refresh. Reusing the same idempotency key with the same question/time returns the original run; reusing it for different input returns `409 Conflict`.

## Follow progress, cancel, or revise a time window

Progress events are saved in PostgreSQL. Follow them from a terminal with Server-Sent Events; reconnecting with the last event ID replays events that arrived while disconnected:

```bash
curl -H "Authorization: Bearer $OPSPILOT_ACCESS_TOKEN" -N -H 'Accept: text/event-stream' \
  http://127.0.0.1:8000/v1/investigations/INVESTIGATION_ID/events
```

Cancel a run with:

```bash
curl -H "Authorization: Bearer $OPSPILOT_ACCESS_TOKEN" -X POST http://127.0.0.1:8000/v1/investigations/INVESTIGATION_ID/cancel
```

To investigate a different time range, create a linked revision. The original run keeps its own window, evidence, and report. An active parent run receives a cancellation request when the new revision is accepted.

```bash
curl -H "Authorization: Bearer $OPSPILOT_ACCESS_TOKEN" -X POST http://127.0.0.1:8000/v1/investigations/INVESTIGATION_ID/revisions \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: checkout-window-edit-001' \
  -d '{"window_start":"2026-11-29T12:00:00Z","window_end":"2026-11-29T12:15:00Z"}'
```

The revision API accepts a timezone-aware window between one second and one hour, ending far enough in the past to account for configured ingestion lag. The baseline is the same duration immediately before the selected window. Creating a revision cancels older ready work and requests cancellation of older running work in that investigation chain. The API returns the new investigation ID; use it to follow progress and read the separate report.

## Phase 3 live workflow and isolated MCP demo

The production worker resolves a catalog service and metric intent, compares metrics first, then searches traces when the question or metric evidence warrants deeper diagnosis. It searches redacted logs for relevant trace IDs and persists normalized evidence. The deterministic planner does not call an LLM.

The fixture-backed MCP demo remains an isolated learning example. It previews the same sequence but does not connect to OpsPilot's database or live telemetry backends.

From the repository root, run:

```bash
uv run python -m examples.phase3_mcp_demo.client "Why did checkout fail?"
```

The client starts the MCP fixture server over stdio, discovers its tools, makes bounded calls, and prints a reduced incident summary with evidence. It is kept under `examples/` and is not wired into the API or production worker.

Worker reliability settings can be tuned through `JOB_LEASE_SECONDS` (default 90), `JOB_HEARTBEAT_SECONDS` (default 30), `JOB_MAX_ATTEMPTS` (default 5), `JOB_RETRY_BASE_SECONDS` (default 5), `JOB_RETRY_MAX_SECONDS` (default 300), and `WORKER_IDLE_SCAN_SECONDS` (default 60). The heartbeat must be shorter than the lease. Retry time is stored in PostgreSQL so a worker does not sleep while holding a job. `DATABASE_CONNECT_TIMEOUT_SECONDS` (default 5) bounds connection attempts so a broken database connection cannot leave a heartbeat thread waiting forever.

## Run the application processes locally

Install the locked dependencies, including the PostgreSQL extra:

```bash
uv sync --extra postgres
```

Set `OPSPILOT_DATABASE_DSN` to a PostgreSQL database and start these three commands in separate terminals. The database schema is applied at startup.

```bash
uv run uvicorn opspilot.apps.api.main:local_app --factory --host 127.0.0.1 --port 8000
uv run python -m opspilot.apps.worker.main
OPSPILOT_PROMETHEUS_URL=http://127.0.0.1:9090 \
OPSPILOT_JAEGER_URL=http://127.0.0.1:50070/jaeger/ui \
OPSPILOT_OPENSEARCH_URL=http://127.0.0.1:50069 \
uv run uvicorn opspilot.apps.mcp.main:app --host 127.0.0.1 --port 8001
```

Set `OPSPILOT_MCP_URL=http://127.0.0.1:8001/mcp` for the worker process when it is not using the Compose network. For a real investigation, the Demo must be generating traffic and telemetry must be available from the configured Prometheus, Jaeger, and application log endpoints.

Set `OPSPILOT_API_CREDENTIALS` to the bearer credentials JSON file when running outside Compose. Each operator or reviewer can read investigations owned by their principal. Operator credentials also permit submissions and updates.

## Flag change context

Phase 4 reports recent Demo flag changes alongside independent telemetry about service impact. Rebuild the flagd UI from the companion OpenTelemetry Demo checkout with the audit producer installed. Set `OPSPILOT_ENVIRONMENT` on the worker to match the Demo's `DEPLOYMENT_ENVIRONMENT_NAME`. Both default to `demo`. The MCP service reads these events from the configured OpenSearch endpoint. See the [Phase 4 LLD](Documentation/phase4/LLD.md) for the event contract and matching rules.

See the [Phase 7 deployment and recovery guide](Documentation/phase7/LLD.md) for pinned images and backup procedures.

## Suggested checks

OpsPilot shows reviewed runbook steps when an investigation contains matching telemetry. Each suggestion links to the saved runbook excerpt and the telemetry that triggered it. To compare the behavior with and without runbooks, run `uv run --extra postgres python -m evaluations.runner --shadow --candidate runbooks`. See the [Phase 8 LLD](Documentation/phase8/LLD.md).

## Phase boundaries

- Phase 3 uses deterministic catalog-based service and intent selection. It supports request error rate, request rate, and p95 latency intents where configured.
- MCP validates catalog service IDs, intents, time bounds, and result limits. Callers never submit PromQL, Jaeger query syntax, or LogQL.
- Empty data, measured zero, and unavailable telemetry are distinct. Empty data does not become a measured zero or filler text in the report.
- An unsupported service receives an explicit unsupported outcome without an unrelated telemetry query.
- Phase 5 adds structured language planning and an investigation budget stored in PostgreSQL. Configure a model endpoint with `OPSPILOT_MODEL_ENDPOINT`, `OPSPILOT_MODEL`, and an optional `OPSPILOT_MODEL_TOKEN`. See the [Phase 5 LLD](Documentation/phase5/LLD.md).
- Phase 2 handles worker crashes with leases and retries, durable reconnectable progress, cancellation, and immutable linked window revisions.

## Repository layout

| Path | Responsibility |
|---|---|
| `opspilot/apps/api` | Chat UI and investigation HTTP API. |
| `opspilot/apps/worker` | PostgreSQL queue consumer, deterministic planner, MCP orchestration, and report builder. |
| `opspilot/apps/mcp` | Standalone read-only MCP telemetry tools and backend adapters. |
| `opspilot/catalog.py` and `opspilot/service_catalog.json` | Validated service aliases, dependencies, signals, and query labels. |
| `opspilot/config.py` | Validated job, retry, lease, and event-stream settings shared by API and worker. |
| `opspilot/investigations.py` | PostgreSQL transactions for accepting, claiming, reading, and completing runs. |
| `opspilot/time_window.py` | Deterministic time interpretation and baseline/window calculation. |
| `migrations` | Versioned PostgreSQL schema. |
| `infra/docker/docker-compose.yml` | Same four service boundaries for local development. |
| `Documentation` | HLD, Phase 1–4 LLDs, and delivery phases. |
