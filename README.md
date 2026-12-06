# OpsPilot

OpsPilot investigates questions about live services. Ask **“Why did checkout fail 20 minutes ago?”** in the browser. The worker compares measurements from before and during the problem, follows relevant requests through traces and logs, and saves a report with links to the evidence.

A language model is optional. The built-in planner recognizes services and metric words using the service catalog. For a worked example you can follow in the debugger, read [From a question to a report](Documentation/query-convertion-to-mcp-calls.md).

## How one investigation works

1. **Save the question.** The FastAPI service records the question and two time windows in PostgreSQL. The incident window covers the suspected problem. The baseline covers an equally long period immediately before it.
2. **Choose the checks.** A worker claims the job. The planner finds the services named in the question, follows up to two levels of dependencies, and pairs each service with the requested metrics it supports.
3. **Collect measurements.** The worker makes one MCP tool call per service–metric pair. Each call returns measurements for both windows.
4. **Follow the evidence.** LangGraph routes the worker through the collection stages shown below. When a trace contains a failed step, its service name and trace ID help the worker find logs for that same request.
5. **Publish the report.** The worker connects observations to evidence, records missing data, validates citations, and saves the result. The browser displays progress while the investigation runs.

```text
Metrics → trace target found → Traces → Logs → Changes → Finish
Metrics → no trace target ──────────────────→ Changes → Finish
```

For example, **“Compare latency and error rate for payment and shipping”** produces four metric checks. If payment errors increase and that is the first qualifying check, the worker searches payment traces. The report still includes shipping’s measurements. The changes step searches for recent feature flag changes when the tool is available. [Selection rules](opspilot/apps/worker/planner.py) · [Collection graph](opspilot/apps/worker/orchestrator.py)

## How suggested checks are chosen

Each suggestion cites a runbook passage and the telemetry that supports it. The worker filters passages by service and symptom, then ranks eligible log-based guides using exact error terms and local semantic search. A shared guide can apply to any service. The question can refine a match after the linked log supports it.

### Enable local embeddings

From the repository root, configure the same PostgreSQL connection as the worker, then prepare the shared index once:

```bash
uv sync --locked --extra postgres --extra embeddings
.venv/bin/python -m opspilot.apps.worker.runbook_embeddings
```

Restart the worker after setup or catalog edits. Preparation downloads a pinned, quantized BGE-small English model and saves one 384-dimensional vector per guide. The worker embeds the linked log locally and compares it to stored vectors using cosine similarity. Exact error codes have priority. A semantic-only candidate needs a log score of at least 0.70; close competing candidates with equal keyword support (within 0.04 in the final score) fall back to the general guide where available. These are initial thresholds for this small catalog.

PostgreSQL stores all vectors for a catalog in one row in `runbook_embedding_indexes`. Its key includes the model, model revision and catalog hash. Preparation publishes the whole row in one transaction, so workers see a complete index. Each worker caches its matching index in memory and needs the embeddings extra and pinned model weights in its local Hugging Face cache. Provision the model on each host or mount the model cache. Only the preparation command downloads weights. Workers fall back to text search when the index or encoder is unavailable and retry after 30 seconds. [Search logic](opspilot/apps/worker/runbooks.py) · [Catalog](opspilot/runbooks.json)

## Where the data comes from

| Question | MCP tool | Source and result |
|---|---|---|
| Did latency, traffic, or errors change? | `query_metrics` | Prometheus returns p95 latency in milliseconds, requests per second, or the percentage of requests that failed. |
| When did the increase begin? | `query_onset` | Prometheus can narrow the time range for a trace search. |
| What happened during one request? | `search_traces` | Jaeger returns traces and their timed steps, called spans. |
| What did the service log? | `search_logs` | OpenSearch, or Loki when OpenSearch is unset, returns matching log entries. |
| Did a feature flag change around that time? | `search_changes` | OpenSearch returns matching flag-change events when the demo publishes them. |

The built-in catalog lists 12 services and three metrics. PostgreSQL stores jobs, progress events, reports, and evidence. [Service catalog](opspilot/service_catalog.json) · [Database tables and job states](Documentation/database-and-states.md)

## Run a live investigation with Docker

You need Docker Compose and a running OpenTelemetry Demo generating traffic. Start its telemetry backends first. Run the following commands from the OpsPilot directory containing `pyproject.toml`.

**1. Set up the PostgreSQL password.** For an existing database, point `OPSPILOT_DB_PASSWORD_PATH` at its existing password file. For a new local database, create one:

```bash
mkdir -p "$HOME/.config/opspilot"
export OPSPILOT_DB_PASSWORD_PATH="$HOME/.config/opspilot/postgres-password"
(umask 077; test -e "$OPSPILOT_DB_PASSWORD_PATH" || openssl rand -hex 24 > "$OPSPILOT_DB_PASSWORD_PATH")
```

**2. Check the telemetry addresses.** The Compose MCP service defaults to Prometheus on host port `9090`, Jaeger on `50070/jaeger/ui`, and OpenSearch on `50069`. Use `docker ps` to see your demo’s published ports. If they differ, export the corresponding URLs before starting OpsPilot. For example, for Jaeger on host port 63164:

```bash
export OPSPILOT_JAEGER_URL=http://host.docker.internal:63164/jaeger/ui
```

The other settings are `OPSPILOT_PROMETHEUS_URL` and `OPSPILOT_OPENSEARCH_URL`. To use Loki for logs, set `OPSPILOT_OPENSEARCH_URL` to an empty string and set `OPSPILOT_LOKI_URL` to your Loki address.

**3. Start OpsPilot.**

```bash
docker compose -f infra/docker/docker-compose.yml build api
docker compose -f infra/docker/docker-compose.yml up -d --no-build
docker compose -f infra/docker/docker-compose.yml ps
```

The API, worker, and MCP service share the application image. Use **New investigation** in the chat to submit another question or investigate a different time. Each submission has its own investigation ID. The API and worker initialize the application tables from [schema.sql](opspilot/schema.sql).

**4. Open the chat.** Go to [the Compose chat page](http://127.0.0.1:8000/chat), enter the shared development password defined in [auth.py](opspilot/apps/api/auth.py), and click **Apply password**. Ask about a service and time period for which the demo has generated traffic. Open an evidence item in the finished report to inspect the underlying measurement, span, or log.

## Debug the same flow in VS Code

Use this setup to step from your browser question into the worker and MCP source code.

1. Open the repository folder containing `pyproject.toml`. Install Python 3.12 or later, `uv`, and the VS Code Python debugger. Run `uv sync --locked --extra postgres`.
2. Keep PostgreSQL and the demo telemetry services running. Stop the Compose worker and MCP service before launching their local equivalents. A Docker worker connected to the same database can claim your job first.
3. In `.vscode/.env`, set `OPSPILOT_DATABASE_DSN` to your PostgreSQL connection URL and `OPSPILOT_DB_PASSWORD_FILE` to its password file. Use PostgreSQL’s published host port. Check the telemetry ports in the local MCP launch configuration against `docker ps`.
4. Start **OpsPilot: live chat API**, then **OpsPilot: debug worker and MCP**. Open [the debugger chat page](http://127.0.0.1:8010/chat) and submit a new question. [Launch configurations](.vscode/launch.json)

| To see this happen | Put a breakpoint here |
|---|---|
| Browser question becomes a saved job | `ask()` in [API main](opspilot/apps/api/main.py) |
| Question becomes service–metric pairs | `create_plan()` in [planner.py](opspilot/apps/worker/planner.py) |
| Worker sends an MCP call or chooses the trace branch | `_tool_result()` or `next_after_metrics()` in [orchestrator.py](opspilot/apps/worker/orchestrator.py) |
| MCP reads live metrics | `query_metrics()` in [backends.py](opspilot/apps/mcp/backends.py) |
| Evidence becomes a report | `build_report()` in [reporting.py](opspilot/apps/worker/reporting.py) |

## HTTP API

API clients send the shared password in the `Authorization: Bearer` header. Set `OPSPILOT_ACCESS_TOKEN` in your shell to the password from `auth.py`. Replace port 8000 with 8010 for the debugger API.

```bash
curl -i http://127.0.0.1:8000/v1/chat \
  -H "Authorization: Bearer $OPSPILOT_ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: checkout-demo-001' \
  -d '{"question":"Why did checkout fail 20 minutes ago?"}'
```

A successful submission returns `202 Accepted`, an investigation ID, and the resolved windows. Reusing the key with the same input returns the original investigation. Use a fresh key for a new question.

| Action | Method and path |
|---|---|
| Validate the password | `GET /v1/access` |
| Read status and report | `GET /v1/investigations/{id}` |
| Follow progress | `GET /v1/investigations/{id}/events` |
| Inspect cited evidence | `GET /v1/investigations/{id}/evidence/{evidence_id}` |
| Request cancellation | `POST /v1/investigations/{id}/cancel` |

## Limits and recovery

Each investigation has a 180-second planning deadline, up to 12 MCP tool calls, and up to 3 model calls. If a limit is reached, the worker can report the evidence already collected. A worker renews its claim with a heartbeat. If it crashes and another attempt is allowed, a replacement worker starts collection again with the saved windows, remaining calls, and original deadline. LangGraph state lives in memory during each attempt. [Limits](opspilot/config.py) · [Recovery rules](Documentation/database-and-states.md)

## Optional developer checks

```bash
uv sync --locked --extra postgres
uv run --extra postgres python -m pytest -q
uv run --extra postgres python -m evaluations.runner
```

The evaluation runner starts a temporary local MCP server and checks investigation outcomes against fixtures. To compare reports with and without runbook suggestions, add `--shadow --candidate runbooks` to the evaluation command.

After preparing the local embeddings index, developers can check runbook retrieval separately:

```bash
.venv/bin/python -m evaluations.runbook_retrieval
```

## Further reading

- [Query-to-report revision guide](Documentation/query-convertion-to-mcp-calls.md) — one question, every MCP call, metric calculations, and the trace decision.
- [Project walkthrough](Documentation/project-walkthrough.md) — a guided reading order for the code.
- [System design](Documentation/HLD.md) — component boundaries and design decisions.
