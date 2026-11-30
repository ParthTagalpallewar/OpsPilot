# Phase 3 LLD — Cross-service, multi-signal investigations

**Status: implemented and verified against the local OpenTelemetry Demo on `phase_3`.** This document is the design contract for Phase 3 and is updated alongside the code. Phase 3 extends the live Phase 1 Prometheus workflow and keeps the Phase 2 PostgreSQL jobs, lease/fencing, retries, durable events, cancellation, and immutable windows.

## 1. Goal and boundaries

An engineer asks a question in ordinary language, for example, “Why did checkout fail?” OpsPilot resolves a service and a metric intent from its catalog, compares that signal over the saved baseline and incident windows, follows relevant distributed traces into dependent services, searches logs for errors from those traces, and saves a concise report with evidence citations.

The user supplies only the question and optional time. They do not have to provide a service list, trace ID, PromQL, Jaeger query, or LogQL. Phase 3 uses deterministic rules. It does not add LLM planning, flag-change correlation, runbook retrieval, evaluation graders, or remediation. Those are later phases.

## 2. Deployable units

```mermaid
flowchart LR
  U[Engineer] -->|question + optional time| API[API and chat UI]
  API -->|atomic run + job| PG[(PostgreSQL)]
  PG -->|LISTEN/NOTIFY + recovery scan| W[Investigation worker]
  W -->|typed MCP calls| M[MCP telemetry server]
  M --> P[Prometheus]
  M --> J[Jaeger]
  M --> L[OpenSearch or Loki]
  M -->|bounded, normalized results| W
  W -->|report + evidence + progress| PG
  U <-->|saved report, progress, citations| API
```

No additional OpsPilot deployable service or queue is introduced. The service catalog is versioned data in the OpsPilot image and is read by the worker and MCP server. Telemetry credentials stay with the MCP server. PostgreSQL remains the durable workflow queue and report store.

## 3. Responsibilities and design choices

| Component | Phase 3 responsibility | Deliberately does not do |
|---|---|---|
| API/UI | Accept question and time; keep existing idempotency, immutable windows, cancellation, event stream, report/evidence routes | Parse telemetry query syntax or call telemetry backends |
| Worker planner | Resolve one initial service and signal intent from a catalog and question; select bounded follow-ups from returned evidence | Generate PromQL, Jaeger syntax, or LogQL; call backends directly |
| Worker orchestrator | Enforce stage order and query budget; call typed MCP tools; tolerate an unavailable source; correlate evidence and persist the report | Hold a database transaction while waiting for telemetry |
| Service catalog | Define canonical service IDs, aliases, backend service label, dependencies, and supported metric intents | Store secrets or unrestricted backend expressions |
| MCP server | Validate each tool request; map approved service/intent to reviewed backend query; bound time and response size; normalize results | Accept raw query strings or return unbounded telemetry payloads |
| Report builder | Deduplicate and correlate evidence; produce factual observations and a concise summary | State a causal hypothesis unsupported by the evidence |

**Patterns used.** The catalog is a configuration-backed registry. Prometheus, Jaeger, OpenSearch, and Loki access live in separate backend adapters that return normalized results. The worker pipeline is an orchestrator that executes explicit stages. Evidence records are normalized DTOs with source provenance. This keeps backend and report changes out of the API and keeps query policy out of prompt text.

## 4. Service catalog

The canonical catalog is a JSON document loaded through a `ServiceCatalog` value object. The package default is shipped in the image; an environment path may replace the document for another deployment. Both the worker and MCP server load the same document. A catalog entry contains:

```json
{
  "id": "checkout",
  "display_name": "Checkout",
  "aliases": ["checkout", "checkout service", "checkoutservice"],
  "prometheus_service_name": "checkout",
  "jaeger_service_name": "checkout",
  "loki_service_label": "service_name",
  "loki_service_value": "checkout",
  "dependencies": ["payment", "cart", "shipping"],
  "metric_intents": ["request_error_rate", "request_rate", "latency_p95"],
  "signals": ["metrics", "traces", "logs"]
}
```

Only catalog IDs and allow-listed intents are accepted by MCP. Backend label values are validated at catalog load. Alias matching uses normalized word boundaries and deterministic longest-match selection; no match yields an explicit unsupported-service result, and ambiguous matches do not trigger telemetry. Follow-up log searches are limited to services found in the trace and the configured dependency graph up to two edges from the selected service.

Initial entries cover `checkout`, `payment`, `cart`, `ad`, and `email`. These names are examples configured for the OpenTelemetry Demo. Adding a service or alias should be a catalog edit when it uses the shared telemetry conventions; a service needing different instrumentation requires a reviewed catalog/query-template change.

## 5. Request and time contract

The existing `POST /v1/chat` remains unchanged: `{ "question": "...", "occurred_at": "optional aware timestamp" }`. `resolve_window()` freezes the incident and equal-duration baseline bounds at acceptance. Metrics use both windows. Trace and log search use the incident window. MCP independently validates timezone-aware ordered bounds and enforces a maximum one-hour range.

No backend receives a user-provided query expression. The planner returns only a catalog service ID, an allow-listed intent, and the already-persisted windows.

## 6. MCP tool contracts

All tools are read-only and return JSON objects with `status` set to `ok`, `empty`, or `unavailable`. Invalid input is rejected as a tool error. An unavailable backend is represented as unavailable (without credentials, hostnames, or raw exception text); it does not erase evidence from other tools.

### 6.1 `list_services()`

Returns the safe catalog projection: ID, display name, aliases, dependencies, signal names, and metric intents. No backend URLs or credentials.

### 6.2 `query_metrics(service, intent, baseline, incident)`

`service` is a catalog ID; `intent` is one of that service's supported values. Windows are two-element RFC3339 UTC bounds, ordered, disjoint, 1 second to 1 hour each. The tool maps the request to reviewed PromQL templates using the service's `service_name` label.

Initial metric intents:

| Intent | Backend operation | Normalized value |
|---|---|---|
| `request_error_rate` | Error span calls / all server span calls over each window | Percent, requests, errors |
| `request_rate` | Total server span calls divided by window duration | Requests per second |
| `latency_p95` | Histogram quantile over server span-duration buckets | Milliseconds |

Each result carries a stable evidence ID, service, intent, window, unit, sample coverage, collection timestamp, source, and reviewed template version. An absent series is `empty`/unknown. A measured 0 request count is not described as a measured 0% error rate. Query arithmetic validates finite values and valid counters.

### 6.3 `search_traces(service, start, end, limit, errors_only)`

Uses Jaeger's service and time search API, with a maximum one-hour interval and a bounded limit (1–50). Returns normalized trace and span summaries: trace/span/parent IDs, service, operation, status, start/end timestamps, and duration. For error investigations, `errors_only` applies the reviewed Jaeger `error=true` filter before the result cap. A trace may include spans from multiple services; these allow the worker to discover the actual dependency path instead of assuming every configured dependency was involved.

### 6.4 `search_logs(service, start, end, severity, trace_id, limit)`

For the Demo, queries the OpenSearch `otel-logs*` indices using the service, incident time, and severity fields. If `OPSPILOT_OPENSEARCH_URL` is empty, the adapter uses the configured Loki-compatible `/loki/api/v1/query_range` endpoint. The service label/value and severity filters (`all`, `warn`, `error`, `fatal`) are allow-listed. A supplied trace ID must be valid nonzero hexadecimal. The tool never accepts LogQL from a caller. Results are capped and normalized to evidence ID, service, UTC timestamp, severity, trace/span IDs when present, redacted message, source, and occurrence count. Repeated messages are grouped while preserving one representative message and provenance.

## 7. Bounds, safety, and failure semantics

| Boundary | Limit / behavior |
|---|---|
| Time window | Aware UTC timestamps; positive duration; maximum 1 hour per backend call |
| Metric query | Catalog service and intent only; reviewed template; finite scalar response; response cap |
| Jaeger | `limit` 1–50 traces; response body cap; retain only spans in requested interval and cap normalized spans at 500 |
| Application logs | `limit` 1–100; response body cap; allow-listed severity; grouped results; redact emails, card-like values, CVV and common secret patterns before report persistence |
| Tool budget | Deterministic cap of 1 metric call, 1 trace search, and up to 5 log searches per investigation; at most 7 MCP calls |
| Dependency expansion | Search actual cross-service spans from the selected trace; consult only catalog-listed services; no recursive service fan-out |
| Backend failure | Record source as unavailable and continue other sources; persist a short limitation only if the missing source affects the answer |
| Empty result | Keep internally distinguishable from unavailable and measured zero; do not render “not found” filler in the user report |
| Error text | Do not persist raw URLs, headers, tokens, or backend exception strings in progress/report fields |

Structured application logs may include sensitive fields. Redaction runs in the MCP boundary before results cross to the worker or reach PostgreSQL. The original backend record is not copied into OpsPilot evidence.

## 8. Deterministic planning and orchestration

1. Load the accepted run and its immutable windows.
2. Resolve a single canonical service from the question/catalog. Unsupported or ambiguous service names complete without backend calls and explain the catalog limitation.
3. Select the first metric intent deterministically: latency language → `latency_p95`; traffic/volume language → `request_rate`; otherwise → `request_error_rate`.
4. Query baseline and incident metrics.
5. Search traces when metrics show a meaningful incident change, metrics are unavailable/empty, or the question explicitly asks why an error/failure occurred. Do not search traces solely because a service name was recognized.
6. From relevant traces, select failed spans and their known trace services. Query logs for those spans' services and trace IDs (capped at five distinct service/trace combinations). Reserve one search for the selected service and incident window if trace-guided searches yield no logs for that service.
7. Normalize/deduplicate evidence, match logs to spans using trace ID and preferably span ID, create observations, and render the report.
8. Persist all collected evidence and the report atomically through the existing claim-fenced Phase 2 completion method.

Progress stages are recorded before network work: `plan`, `metrics`, `traces`, `logs`, `correlate`, `report`. Cancellation/lost-claim checks occur between calls. Tool calls remain outside database transactions.

## 9. Report contract

The persisted report keeps the existing top-level shape (`outcome`, `question`, `service`, `anchor_at`, `baseline`, `incident`, `summary`, `observations`, `evidence`). Phase 3 adds `limitations` and ranked `hypotheses`; it does not change API routes or the evidence endpoint.

Evidence `type` values include `metric_observation`, `trace_span`, and `log_cluster`. Every record has a stable `id`, source, service, intent/type, relevant event/window time, collected time, and the minimally necessary measurement or redacted excerpt. Observations cite evidence IDs. A correlation observation is made only when IDs match; temporal proximity alone is not stated as a proven connection. Empty sources produce no filler evidence. A missing/unavailable source appears as a limitation only if it changes how strongly the report answers the question.

A hypothesis requires a failed span from the selected service, a failed span from another service in the same trace, and a warning or error whose trace and span IDs match that dependency span. Rank candidates by the number of distinct supporting traces. A hypothesis describes sampled failures and carries separate evidence citations. Latency reports can cite the longest span found in the bounded sample alongside the Prometheus p95 comparison.

## 10. Implementation map

| Path | Responsibility |
|---|---|
| `opspilot/service_catalog.json` | Config-backed canonical catalog and reviewed telemetry labels |
| `opspilot/catalog.py` | Catalog parsing, validation, alias resolution, safe projection |
| `opspilot/apps/mcp/backends.py` | Prometheus, Jaeger, OpenSearch, and Loki adapters with timeouts/response limits |
| `opspilot/apps/mcp/main.py` | MCP tool registration and typed input/output validation |
| `opspilot/apps/worker/planner.py` | Service/intent resolution and bounded deterministic follow-up plan |
| `opspilot/apps/worker/orchestrator.py` | MCP session, sequential calls, source availability handling, correlation |
| `opspilot/apps/worker/reporting.py` | Evidence normalization, deduplication, observations and concise report |
| `opspilot/apps/worker/main.py` | Claim lifecycle, progress stages and delegation to pipeline; no backend query logic |
| `infra/docker/docker-compose.yml` | Backend URLs passed to MCP only |

## 11. Exit demonstration and acceptance evidence

1. Ask why checkout failed without supplying a trace ID. Metrics show the incident change; traces include a payment error span; correlated logs show its redacted error message. Every statement links to saved evidence.
2. Ask about `ad`, `email`, or another catalog service using the same worker and MCP tools, with no service-specific worker branch.
3. Disable one backend. Other evidence is still reported; only a conclusion-relevant gap appears as a short limitation. Empty results do not become errors or zero measurements.
4. Use an unsupported service/intent, invalid trace ID, oversized time range, and over-limit result request. Each is rejected before an unbounded backend operation.
5. Verify report refresh, SSE progress, evidence links, cancellation, retries, and claim fencing still use Phase 2 behavior.

The existing fixture demo is not evidence for this live integration acceptance. Live execution requires the OpenTelemetry Demo to emit the relevant metric/span/log data and the MCP container to reach Prometheus, Jaeger, and the configured log backend.

### Live adapter checks

The running Demo exposed Prometheus at port 9090, Jaeger under `/jaeger/ui` on port 50070, and OpenSearch at port 50069. Direct tool checks returned real checkout error-rate and Ad latency measurements. Jaeger returned checkout traces containing dependency spans. OpenSearch returned a historical Payment warning and found the same record when its trace ID was supplied. The selected historical window did not contain checkout traces, so these checks do not establish the complete cross-signal failure demonstration.

Three API submissions were exercised through the worker and MCP over HTTP on disposable PostgreSQL. Ad saved p95 measurements, a historical Payment investigation saved Prometheus and OpenSearch evidence, and an unreachable Jaeger endpoint left the checkout metrics available with a short trace limitation. The runs returned terminal SSE events and their cited evidence opened through the API.

### Checkout failure and recovery demonstration

Three isolated checkouts sent synthetic invalid card values through the Demo frontend and returned HTTP 422 with the `PAYMENT_FAILED` code. An investigation submitted through the chat API with no trace ID used the effective window around those requests. Prometheus measured a checkout error rate of 0% in the baseline and 37.298% during the incident. Jaeger returned checkout traces with failed Payment spans. OpenSearch supplied the warning “Credit card info is invalid.” The saved report linked the warning to the failed span using both identifiers and included a ranked possible explanation. All cited records opened through the API.

The same run checked rejected service, intent, oversized time window, result limit, and trace ID inputs. PostgreSQL and the actual worker verified a linked window revision, cancellation between tool calls, retry after MCP became unreachable, and publication by a replacement worker after lease expiry. The original worker's stale claim could not publish. The disposable database was removed after verification.

To reproduce, use the local Demo to submit a checkout with a synthetic invalid card. Allow time for telemetry ingestion, then ask “Why did checkout fail?” and set the incident window around the failed request. Open the saved Payment span and log citations to compare their IDs. A sampled error rate depends on the traffic and effective windows of the run.
