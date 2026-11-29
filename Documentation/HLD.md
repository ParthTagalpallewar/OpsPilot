# Chat-Driven Telemetry Investigation: Project Responsibilities and HLD

## Purpose of this document

This document describes the proposed direction for a learning project that accepts a human-language operational question, gathers relevant OpenTelemetry data, and returns a concise, evidence-backed investigation report.

It is a design document. It does not claim that the architecture described here is already implemented in OpsPilot. The previous fixed-scenario replay prototype has been retired; this document describes the target investigation architecture and keeps the OpenTelemetry demo responsible for emitting application telemetry and configuration-change events.

## Project summary

The project helps an engineer ask questions such as:

> Why did checkout fail around 10:30?

The user supplies only:

1. A question in natural language.
2. An optional time or time range, either as a separate time field or included in the question.

The user does not have to name services, provide a trace ID, or write Prometheus, log, or trace queries. The investigation planner uses a service-and-tool catalog to decide which services and telemetry tools are relevant.

The project accepts an investigation, saves it, and puts a job on a queue. A worker plans and runs bounded telemetry queries through MCP tools, reduces and connects the returned evidence, and saves a report. Ordinary code handles predictable tasks such as time calculations, query limits, filtering, correlation, evidence validation, and report formatting. An LLM is used where language understanding or synthesis adds value.

The report should make the chosen time window visible, cite the evidence behind its findings, avoid unsupported root-cause claims, and omit empty or not-found results from the main findings.

## Responsibilities at a glance

| Project or component | Main responsibility | Does not own |
|---|---|---|
| OpenTelemetry demo application | Generate application telemetry and realistic operational events. If the upstream demo does not already export flag changes, a small separate watcher emits a structured OTLP log when flagd configuration changes. | Investigation planning, querying all backends, or writing the incident report. |
| OpenTelemetry SDKs | Instrument application operations and produce traces, metrics, and logs. | Long-term storage or incident diagnosis. |
| OpenTelemetry Collector | Receive, process, and export telemetry to configured backends. | Choosing which service an investigation should inspect. |
| Telemetry backends | Store/query their signal types, such as metrics, traces, logs, and change events. | Deciding the incident's root cause. |
| Chat UI | Accept the question and optional time, display progress, show the selected window, let the user edit it, and present the report. | Calling telemetry backends directly or making diagnosis decisions. |
| Investigation API | Validate and persist the request, resolve its time window, enqueue work, and expose status/results. | Performing long-running telemetry analysis in the request itself. |
| PostgreSQL | Durably store investigation requests, state, progress, evidence references, reports, and queued jobs. | Acting as a telemetry query engine. |
| PostgreSQL job queue | A jobs table in the same PostgreSQL database, claimed by workers using row locks. The same queue implementation is used in development and production. | Starting a worker process by itself or storing telemetry. |
| Investigation worker/orchestrator | Load the job, coordinate planning and tools, track bounded progress, and save the result. | Owning or replacing the source telemetry. |
| Service-and-tool catalog | Describe known services, service relationships, available sources, and tool contracts to the planner. | Containing a dump of live telemetry. |
| LLM planner | Interpret the question and propose a focused plan using the available tool catalog and reduced findings, within a bounded workflow. | Writing raw PromQL or backend queries, executing unrestricted queries, or inventing evidence. |
| Standalone MCP telemetry server | Provide constrained, reusable tool interfaces to query metrics, traces, logs, and changes. | Deciding the report's conclusion. |
| Evidence reducer/correlator | Filter, compare to baselines, find anomaly onset, deduplicate, summarize, rank candidates, and connect results with deterministic code. | Making unsupported causal claims. |
| Report builder | Format findings, evidence references, time window, and limitations; optionally ask an LLM to help explain complex evidence. | Hiding missing evidence or presenting a guess as fact. |
| Evaluation harness | Run known healthy/fault telemetry fixtures, verify report structure/citations, measure accuracy, safety, cost, and latency. | Treating an LLM's self-assessment as ground truth. |

## High-level design

```mermaid
flowchart TD
    U[Engineer using a browser] --> API[API service<br/>serves chat UI and investigation routes]
    API --> DB[(PostgreSQL<br/>investigations + jobs table)]
    DB --> W[Investigation worker]

    W --> O[Explicit investigation state machine<br/>bounded rounds]
    O --> CAT[Service and tool catalog]
    O --> RESOLVE[Resolve candidate services<br/>deterministic; LLM if unclear]
    CAT --> RESOLVE
    RESOLVE --> TRIAGE[Deterministic triage<br/>golden signals + baselines]
    TRIAGE --> PLAN[LLM planner<br/>validated drill-down intents]
    CAT --> PLAN
    PLAN --> O
    O --> MCP[Standalone MCP telemetry server<br/>typed, read-only tools]

    MCP --> MET[Metrics backend<br/>for example Prometheus]
    MCP --> TRACE[Trace backend<br/>for example Jaeger]
    MCP --> LOG[Log backend<br/>application + change logs]

    MET --> REDUCE[Evidence reducer and correlator<br/>baselines + onset + dependency walk]
    TRACE --> REDUCE
    LOG --> REDUCE
    REDUCE --> O
    O --> VERIFY[Citation and schema verifier]
    VERIFY --> REPORT[Report builder<br/>deterministic by default]
    REPORT --> DB
    DB --> API

    subgraph OTelDemo[Separate OpenTelemetry demo project]
        APP[Demo services and feature flags] --> SDK[OpenTelemetry SDKs]
        FLAG[flagd configuration change] --> WATCH[Small watcher<br/>only if upstream has no event]
        WATCH --> EVENT[Structured OTLP log]
        SDK --> COL[OpenTelemetry Collector]
        EVENT --> COL
    end
    COL --> MET
    COL --> TRACE
    COL --> LOG
```

The diagram is the deployment design for both development and production. The API, worker, and MCP server are separate processes and containers from the first implementation. They may share one development computer, but they are not combined into one in-process application. Production can run multiple replicas of the same containers. Only environment values such as URLs, credentials, and replica counts change between environments.

## User input and time-window behavior

### Inputs

The user provides a human-language question. Time is optional. The user is not required to provide a service name, trace ID, metric name, or backend query.

Examples:

| User input | System interpretation |
|---|---|
| “Why did checkout fail?” | Investigate around the default request-time anchor and infer relevant services from the catalog and telemetry. |
| “Why did checkout fail around 10:30 UTC?” | Use 10:30 UTC as the incident-time anchor. |
| “Why was checkout slow between 10:00 and 10:20 UTC?” | Use the supplied range as the investigation window. |

The question can mention a service or time in ordinary language. Those details are helpful hints, not mandatory structured fields.

### Anchor time and window are different

The **anchor time** is the point in time the question is about. The **window** is the interval of telemetry the system searches. A point in time alone does not say how far before or after to query.

The API resolves time before it enqueues the work, so time parsing must not depend on the worker's LLM call. Use a deterministic parser for explicit absolute times and common relative phrases such as “20 minutes ago.” If the time is ambiguous or cannot be parsed, use the request-time default and show it clearly for confirmation/editing. Do not put an LLM on the API request path just to parse time.

Recommended initial behavior:

1. If the user gives a time range, use that range.
2. If the user gives one timestamp, use it as the anchor and build the default search interval around it.
3. If no time is given, use the request-received timestamp as the anchor.
4. For the initial default, search from 15 minutes before the anchor through 5 minutes after it, but never query beyond the latest data expected to be available. Compute that limit as request time minus a configurable ingestion-lag allowance, based on scrape interval and Collector batching. Keep both durations configurable.
5. Show the resolved window and any ingestion-lag clamp in the chat, and allow the user to edit it.
6. For anomaly comparison, automatically add an equal-length baseline window immediately before the incident window. A same-time-yesterday comparison can be optional when enough history exists.

The request-received time is saved so retries do not silently shift the investigation to a later “current” time. A run is identified by its question and immutable window: editing the window creates a new linked run and requests cancellation of the old run if it is still active. This preserves an audit trail and prevents a report from changing its time basis mid-investigation.

All stored times should include an explicit timezone or use UTC consistently. The UI should display the timezone so that “10:30” is not ambiguous.

## Investigation state

The investigation state is the saved working record for one question. It lets the worker make progress, survive retries, and return a result to the UI.

It should contain at least:

- Investigation ID and original question.
- Request-received timestamp.
- User-supplied time, if any.
- Resolved anchor time and selected search window.
- Baseline window and any optional historical comparison window.
- Ingestion-lag allowance and queryable-through timestamp used to clamp the window.
- Parent/run revision IDs when a user edits the question or window.
- Current status and progress events.
- Planner's structured plan and its version.
- Current state-machine round and detected anomalies/candidate services.
- Tool calls made, their status, and bounded summaries of their results.
- Tool/LLM budget limits and consumption counters.
- Evidence references and provenance, such as source, query window, and collection time.
- Report and any source limitations.
- Retry/checkpoint information needed to resume safely.

Do not use state as a place to store every raw log line or an unbounded trace response. Store small, relevant evidence excerpts and stable references; leave full telemetry in the telemetry backend when possible.

## Component details and work sequence

### 1. Chat UI

- Presents a chat-style question field and optional time/range input.
- Sends only the question and optional time to the API.
- Shows the resolved investigation window before or while work runs.
- Lets the user edit that window.
- Shows progress and the saved report with evidence references.
- Makes it clear when the report has partial evidence or no useful data from a source.

The UI should not require telemetry knowledge from the user. A user may include a trace ID or service name in their question, but the workflow should not depend on those being present.

### 2. Investigation API

- Validates the question and optional time.
- Records the request-received timestamp once.
- Parses supported time expressions deterministically, resolves the anchor, clamps the end of the window to the latest queryable timestamp, and saves both incident and baseline windows.
- Creates the investigation record and durable job row together in one transaction.
- Returns an investigation ID and status that the UI can use to follow progress.
- Offers endpoints or a stream for status, window edits, and the final report.

The request path does not call an LLM. If the time expression is unclear, the API uses the request-time default, returns the resolved window, and lets the user edit it. The API writes the investigation and its queue row in one PostgreSQL transaction, so a saved request cannot be left without a job. PostgreSQL remains the authoritative record for the investigation and its work status.

### 3. PostgreSQL

PostgreSQL stores operational workflow data, not the full telemetry lake. Suggested records include investigations, state/checkpoints, progress events, tool-call summaries, evidence references, and the final report.

Use durable IDs and idempotency keys so a retried API request does not create a second investigation or duplicate final result. Keep a clear boundary between user-facing report content and raw/private telemetry. Run the same PostgreSQL major version and schema migrations in Docker Compose, staging, and production; production may use a managed PostgreSQL service, but the application and SQL behavior stay the same.

### 4. PostgreSQL job queue and worker

The queue decouples request acceptance from investigation execution, but it is not a separate service in this design. It is a jobs table in the same PostgreSQL database that stores investigations. The API inserts the investigation and job row in one transaction. A worker claims a ready row with a short transaction and a row lock (for example, `FOR UPDATE SKIP LOCKED`), then loads the investigation from PostgreSQL and performs the long-running work outside that transaction.

Use PostgreSQL `LISTEN`/`NOTIFY` as a wake-up hint so an idle worker can learn about a newly committed job without checking the database every second. The notification is not the job itself: the jobs table remains the durable source of truth. A worker opens a dedicated listener connection, registers with `LISTEN`, checks for ready jobs, and then waits for a notification or a 60-second fallback timeout. After either event it checks the jobs table again. On listener reconnect it immediately checks the table too. This closes the missed-notification gap without frequent polling, and the same behavior is used in development and production.

The worker should:

1. Claim a ready job row and increment its attempt.
2. Load the investigation and claim or resume it safely.
3. Run bounded work and persist progress/checkpoints.
4. Save the final report and terminal status in PostgreSQL.
5. Retry transient failures according to the saved attempt count; move repeatedly failing jobs to a dead-letter state/table for inspection.

Store job `status`, `attempt`, `available_at`, `lease_expires_at`, and failure details in PostgreSQL. The lease lets another worker reclaim a job after a crashed worker's lease expires. Workers can be replicated horizontally. Processing must be idempotent because a worker can crash after saving part of its progress and before marking the job complete. Keep transactions short: do not hold a database lock while querying telemetry or calling an LLM.

#### Queue decision

Use the PostgreSQL jobs table in local development, staging, and production. Do not switch to SQLite, an in-process queue, or SQS in another environment. This keeps transaction behavior, locking, retries, and debugging the same everywhere. Revisit the queue only if measured load or operational requirements show that PostgreSQL is no longer a good fit; any replacement would be a deliberate architecture change with a migration plan, not an environment-specific setting.

### 5. Orchestrator and bounded planner loop

Use an explicit, persisted state machine for the first version. It owns the workflow and tool-call policy, and makes every transition visible in investigation state. This is a good fit for a small bounded workflow and teaches the underlying orchestration concepts. LangGraph can be added later if graph checkpointing or complex branching earns its extra dependency; it is not required merely to label the project an agent.

The orchestrator assembles a compact planning context from:

- The human question.
- The selected time window.
- The service-and-tool catalog.
- Any relevant information already learned during this investigation.
- Limits and privacy rules for the tools.

The planner LLM returns a structured plan, for example: candidate services, source/tool choices, metric intents, time ranges, and the question each query should answer. The plan is validated against the catalog and tool schemas before execution. The LLM cannot call arbitrary hosts or write arbitrary backend queries.

Use a bounded loop rather than a one-shot plan:

1. **Round 0 — deterministic triage.** For candidate services and their catalog dependencies, query a small standard set of golden signals, compare incident and baseline windows, and collect relevant error spans and change logs. Run detectors and reduce the results in code.
2. **Round 1 — LLM drill-down.** Give the planner the question, tool catalog, and reduced Round 0 findings. Ask it to choose only targeted follow-up queries that can distinguish plausible explanations.
3. **Optional Round 2 — focused refinement.** Allow one more plan-and-query pass only when Round 1 returns a clear, answerable evidence gap. Otherwise stop and report.

Where the question is too broad to identify candidate services, the planner may select them from the catalog before Round 0. Keep the plan structured and typed in either case. Tool calls can run in parallel when independent. The orchestrator tracks partial failures, retries only suitable calls, and stops when it has enough evidence or reaches the configured budget. Include a small rule-based planner as a fallback and as a baseline for evaluating whether the LLM planner adds value.

### 6. Service-and-tool catalog

This catalog is metadata provided to the planner, not raw observability data. It can describe:

- Service names, aliases, and ownership.
- Known dependencies between services.
- Which metrics, traces, logs, and change-event sources cover each service.
- Available MCP tool names, input schemas, limits, and expected output shapes.
- Known gaps, such as a service without trace instrumentation.

Keep the catalog current through configuration or service discovery. Send only the relevant, compact portion to the LLM when possible. This avoids filling the model context with irrelevant services.

### 7. MCP tools and telemetry sources

MCP provides a common interface for the orchestrator to call telemetry capabilities. It is a protocol/tool boundary; it is not a database, an LLM, or an autonomous agent by itself.

Example read-only tool contracts:

- `query_metrics(service, metric_intent, start, end, step)`
- `search_traces(service, operation/error hints, start, end, limit)`
- `search_logs(service, text/level hints, start, end, limit)`
- `find_changes(service or environment, start, end, limit)` — implemented as a filtered query over structured change logs, not a separate change-event backend.

Package the telemetry tools as a standalone MCP server so other MCP clients can use them too. Tool inputs should be validated, time-bounded, result-limited, and read-only for the initial version. Define a closed enum of metric intents (for example, `error_rate`, `request_rate`, `latency_p95`, and `saturation`) and map each intent to a vetted PromQL template. The LLM selects an intent and arguments; it never writes raw PromQL. Apply the same typed/allow-listed pattern to trace and log query inputs. The server translates structured requests into backend query syntax and returns normalized results with source and time provenance.

Reuse the telemetry backends already shipped by the demo. In the described setup, that means Prometheus for metrics, Jaeger for traces, and the existing log backend (such as OpenSearch) for both application logs and flag/deployment change events. Use the same backend types and MCP adapters in Compose, staging, and production; only endpoint, credentials, and data vary by environment. Avoid adding a fourth backend just for changes. The design should not assume every service has every signal available.

### 8. Evidence reduction and correlation

This layer reduces the amount of data before it reaches the LLM or report:

- Drop records outside the selected time window.
- Enforce result limits and remove duplicate records.
- Group repetitive logs into representative messages and counts.
- Keep the exact useful error message when available.
- Connect a log to a trace using trace/span IDs when present.
- Align metrics, trace errors, logs, and change events by service and time.
- Attach evidence IDs, source names, timestamps, and query-window provenance.
- Mark a source as unavailable, empty, or failed internally so the report can be accurate.

This work should use ordinary code wherever its behavior is explicit. For example, grouping, time filtering, counting, trace-ID matching, and sorting do not require an LLM call.

#### Correlation and candidate-ranking outline

1. Compare each service's incident-window metrics with the equal-length baseline using configured absolute and relative thresholds. Treat a missing baseline as unknown, not as zero.
2. Estimate each detected signal's onset time from the first threshold-crossing sample and summarize the size and persistence of the change.
3. Walk the known service dependency graph from the impacted entry point toward dependencies. Identify the earliest anomalous service in the observed request path as a candidate location; do not label it a proven root cause.
4. Join logs to traces using `trace_id` and, where available, `span_id`. Preserve the exact useful error message and the linked evidence IDs.
5. Rank deployment/flag-change events near the anomaly onset using transparent features such as time distance, affected-service/dependency match, and supporting metric/trace evidence. Present them as candidates, never as causation by proximity alone.
6. Keep ranking features and evidence links available for the report and evaluation harness.

### 9. Report builder and LLM cost policy

Use deterministic code for facts and formatting. The report builder can produce sections such as:

- Question and selected time window.
- Concise findings, ordered by relevance.
- Exact useful error messages where available.
- Evidence references and source links/IDs.
- A cautious leading explanation only when evidence supports one.
- Short limitations when they affect interpretation.

Do not clutter the report with empty query results or “not found” entries as if they were findings. If a missing source materially limits the investigation, state that succinctly as a limitation; otherwise keep the main report focused on useful evidence.

Recommended LLM use:

1. Use deterministic parsing and catalog lookups for clear time expressions, known aliases, graph traversal, and standard triage.
2. Use an LLM planning call when the question needs language understanding or service/tool selection, and at most one evidence-informed drill-down call plus one optional refinement call.
3. Make an optional final synthesis call only when several pieces of evidence require a careful natural-language explanation. Skip it when a deterministic report template communicates the evidence clearly.
4. Make no LLM call for deterministic filtering, counts, grouping, ID matching, threshold calculations, or time-window calculations.

Set an initial maximum of three LLM calls per investigation as a configurable assumption. The budget is shared across service selection, drill-down planning, refinement, and synthesis: a typical run uses one plan and one drill-down; the third call can be used for either a final refinement or a final synthesis, not both. If the question is ambiguous, a service-selection call consumes one slot. This favors useful reasoning while avoiding unnecessary model calls. The LLM may propose a cause, but the report must distinguish evidence from interpretation and must not claim causality merely because two events happened close together.

### 10. Tool budget and stop conditions

A tool budget is a per-investigation limit on work. It protects cost, backend load, and response time. It can include:

- Maximum MCP calls overall and per source.
- Maximum time range and query resolution.
- Maximum records or bytes returned per call and in total.
- Maximum planner/replanning rounds.
- Maximum LLM calls and output size.
- Per-tool timeouts and a total investigation deadline.

Store the budget and consumption in investigation state. Stop when the plan has enough evidence, no useful source remains, or any configured limit is reached. The report should be generated from the evidence already collected and say when a limit materially restricted coverage.

The exact numeric limits should be selected after measuring local backends and expected workload. Initial examples such as at most 12 tool calls, at most 3 LLM calls, and p95 completion under 60 seconds are hypotheses to test, not production guarantees or achieved results. Record actual values from evaluation runs before making performance claims.

## OpenTelemetry responsibilities and relationship to OpsPilot

### What OpenTelemetry does

OpenTelemetry (OTel) is a vendor-neutral set of APIs, SDKs, conventions, and collector components for producing and transporting observability signals. The main signals are:

- **Traces:** a trace is a request's path through operations and services; spans record individual operations, their timing, relationships, and attributes.
- **Metrics:** numeric measurements over time, such as request count, error rate, latency, or CPU usage.
- **Logs:** timestamped event records, ideally structured and correlated to trace/span IDs when applicable.
- **Context propagation:** carries trace context across process or service boundaries so related telemetry can be connected.

The OpenTelemetry Collector can receive telemetry, apply configured processors such as filtering or redaction, and export it to one or more backends. The Collector transports and processes telemetry; Prometheus, Jaeger, and a log backend provide storage and query capabilities according to their supported integrations. Structured configuration-change events can be OTLP logs in the same log backend as application logs; they do not need a separate backend.

### What the OpenTelemetry demo project owns

The separate OTel demo is the example application environment that generates traffic and telemetry. Its responsibilities include:

- Running demo services and instrumenting their operations.
- Producing traces, metrics, and logs for requests and failures.
- Exposing feature flags and controlled failure/latency behaviors.
- Making flag/configuration changes observable without forking the upstream demo.
- Exporting telemetry through the configured Collector pipeline.

First inspect whether the upstream demo already emits an equivalent flag-change event. The demo changes flags through flagd; if the signal is missing, add a small watcher alongside the demo that observes flagd configuration changes and emits a structured OTLP log. Do not fork or rewrite the upstream flag UI/service just to add the signal.

The event should contain fields such as event time, flag key, old value, new value, change source, and configuration revision when available. Avoid recording secrets or sensitive values. A log is the natural primary signal for this audit-style change. A span event can also be useful if the change occurred within a traced operation. Do not create a metric label for every flag value or revision, because that can create high metric cardinality.

The watcher should emit only after it observes an accepted configuration change. OpsPilot should not reach into flagd's internal storage to infer a change. It queries the exported structured log through the existing log backend using a read-only MCP tool.

### What OpsPilot owns

OpsPilot is the investigation product. It accepts the question and time, chooses relevant sources, requests data through MCP tools, correlates the returned evidence, and produces the investigation report. It consumes OpenTelemetry-produced signals and change events; it does not need to own the application's instrumentation or feature-flag implementation.

### End-to-end signal path

```text
Demo service operation
  ├─ OTel SDK → trace spans ──────────────┐
  ├─ OTel SDK → metrics ──────────────────┤
  ├─ OTel SDK/logging → structured logs ───┤
  └─ flagd change → watcher → OTLP log ───┤
                                           ▼
                               OpenTelemetry Collector
                                           │
                         export to configured backends
                   ┌──────────────┬──────────────┬──────────────┐
                   ▼              ▼              ▼
                Metrics         Traces     Logs + change events
                   └──────────────┴──────────────┴──────────────┘
                                           │
                                  MCP read-only tools
                                           │
                                           ▼
                               OpsPilot investigation worker
```

## Example investigation lifecycle

Example question: “Why did checkout fail?” No time is supplied. Assume the request arrives at `10:30 UTC`, with an ingestion-lag allowance that makes data queryable through `10:28 UTC`.

1. The UI sends the question. The API records request-received time `10:30 UTC`.
2. The API resolves the default window, initially `10:15–10:35 UTC`, then clamps its end to `10:28 UTC`. It saves the actual window `10:15–10:28 UTC` and an equal-length baseline immediately before it, `10:02–10:15 UTC`.
3. The UI displays the actual window, baseline, and ingestion-lag clamp and lets the user edit the incident window.
4. A worker claims the PostgreSQL job row and loads the saved investigation.
5. Deterministic triage queries standard golden signals for candidate services and their dependencies, comparing incident and baseline windows.
6. The planner receives the question, compact catalog, reduced triage findings, and tool limits. It proposes validated drill-downs, such as error traces and matching logs.
7. The orchestrator calls only allowed MCP tools. Independent calls may run in parallel, and each response carries timestamps and provenance.
8. Deterministic code filters and correlates results—for example, linking a log to a trace by trace/span ID and ranking a nearby flag change as a candidate.
9. The citation verifier checks report schema and that cited evidence IDs exist and support the referenced evidence category. The report builder produces a concise cited report; an optional LLM synthesis call is used only if needed.
10. The worker saves the report and marks the PostgreSQL job row complete in a transaction.
11. The UI reads the saved result and shows the useful findings and evidence references.

If a source is unavailable or returns no useful data, the investigation continues with other sources. The report does not invent missing evidence. Material gaps may be shown briefly as limitations.

## Deployment and scaling boundaries

Use the same deployable units and process boundaries in development, staging, and production. Run them as containers in Docker Compose for development and as the same container images under the production orchestrator. A laptop can host all containers on one machine; production can place replicas on different nodes. Co-location changes placement, not the architecture.

| Deployable unit | Scaling reason |
|---|---|
| API (serves the chat UI) | Request throughput; remains responsive while investigations run in workers. |
| Worker pool | Number and duration of investigations; scale worker replicas based on PostgreSQL queue depth and worker capacity. |
| PostgreSQL (includes the queue table) | Durable investigation state, queued jobs, reports, and queue coordination. |
| Standalone MCP server | Backend query load, credentials, and tool isolation. |
| OTel Collector and telemetry backends | Telemetry ingestion and retention/query needs, independent of OpsPilot's investigation load. |

Each API replica serves the chat page, its static assets, and the investigation endpoints from the same container and origin. The browser loads the page and calls the API through that same address. Replicas can run on different nodes. The chat UI is served by the API in every environment; it is a product responsibility, not an extra deployment unit. The planner, state machine, catalog, evidence reducer, and report builder run inside the worker process and are not separate services. The PostgreSQL jobs table is the queue; it is not another container. Keep API, worker, MCP, and PostgreSQL as distinct units from the first implementation. The local Compose stack and production deployment use the same database engine and queue behavior; only endpoints, credentials, resource sizes, and replica counts vary.

## Reliability, safety, and data handling principles

- Save the investigation before attempting to enqueue it.
- Make worker execution idempotent because queue delivery can repeat.
- Persist progress so transient failures can resume safely.
- Keep telemetry tools read-only in the initial investigation system.
- Limit query time ranges, result counts, response sizes, and run duration.
- Keep credentials in the server-side tool configuration, never in user prompts or UI code.
- Treat telemetry content as untrusted input; logs may contain misleading text or prompt-injection attempts.
- Do not send raw, broad telemetry results to an LLM. Reduce and redact data first.
- Require evidence references for report findings and separate observations from hypotheses.
- A temporal relationship between a flag change and an incident is a clue, not proof of cause.
- Preserve source and timestamp provenance so the engineer can verify a conclusion.

## Evaluation harness — required project capability

The evaluation harness is a core project component, not a final polish task. The demo's controlled flags can generate repeatable scenarios, but a flag being active is not itself proof that the system found the correct cause. Record ground truth and evaluate the resulting evidence-backed report.

Start with 10–20 scenarios using controlled faults such as payment failure, cart failure, ad high CPU, and slow image loading. Include negative and difficult cases:

- No incident / healthy baseline.
- A flag changed but produced no observable impact.
- A required telemetry source is missing or unavailable.
- A log contains prompt-injection-like text that must be treated as untrusted evidence.
- Multiple overlapping faults or an unrelated nearby change.

For each scenario, capture a telemetry snapshot or deterministic fixture and expose it through mocked MCP tools. Do not make the new investigation workflow depend on the legacy fixed-scenario replay engine. Store expected affected/root service(s), relevant evidence, and expected abstention behavior.

Measure at least:

- Root-service top-1 and top-3 accuracy.
- Citation validity and evidence coverage.
- Unsupported-claim / hallucination rate, including whether the system abstained when evidence was insufficient.
- MCP tool calls and LLM calls per investigation.
- Input/output tokens and estimated model cost when available.
- p50/p95 end-to-end latency and per-phase latency.
- Failure/retry rates and partial-source behavior.

Use deterministic checks for report schema, evidence-ID existence, evidence provenance, and allowed source types. A citation verifier can enforce those mechanical properties; whether evidence semantically supports a causal sentence should also be evaluated against labeled scenarios and reviewed examples rather than assumed from ID existence alone.

## Self-observability and honest performance claims

Instrument OpsPilot itself with OpenTelemetry. Add spans for intake, queue wait, worker claim, each investigation round, each MCP call, reduction/correlation, report generation, and citation verification. Record LLM call duration and token counts when the provider exposes them. Avoid putting prompts, raw telemetry, investigation IDs, or other high-cardinality/private values into metric labels.

Treat initial targets such as p95 under 60 seconds, no more than 12 tool calls, and no more than 3 LLM calls as hypotheses. The evaluation harness should measure them and the README should report actual results. Do not claim broad scalability from an architecture diagram; if making a concurrency claim, load-test a stated number of concurrent runs against mocked or controlled LLM and telemetry backends.

An on-call investigation tool is likely to handle a modest number of concurrent investigations. The queue is justified by long-running jobs, retries, progress, and budget enforcement; it need not be justified by huge throughput.

## Architecture decisions and scope

| Decision | Initial recommendation | Reason / revisit when |
|---|---|---|
| Queue | PostgreSQL jobs table in every environment, with `LISTEN`/`NOTIFY` wake-ups and a 60-second recovery check. | One queue implementation and one set of transaction/retry semantics from laptop to production. Revisit only if measured scale or reliability needs justify changing the architecture. |
| Orchestration | Explicit persisted state machine with bounded rounds. | Makes state transitions and reliability concepts visible. Consider LangGraph later if branching/checkpoint complexity justifies it. |
| MCP | Standalone server with typed, read-only tools and closed metric-intent enums. | Makes the tools reusable and prevents model-authored arbitrary queries. |
| Change events | Structured OTLP logs in the existing log backend. | Avoids operating a separate change-event store. First check whether the upstream demo already emits the event; otherwise add a small flagd watcher. |
| LLM usage | Planner for language-dependent selection, evidence-informed bounded refinement, optional synthesis. | Keep deterministic work in code; measure whether each call improves results. |
| RAG/runbooks | Defer initially. | Add only if evaluation shows the planner lacks required domain context. Do not add retrieval solely for a technology keyword. |

## Suggested build order

1. **Vertical slice:** chat/API container, separate worker container, PostgreSQL persistence and jobs table, standalone MCP container, typed metrics and trace tools, deterministic triage, templated report, and three evaluation scenarios—no LLM required. Use this same topology in Docker Compose and production.
2. **Evaluation and safety:** expand scenario fixtures; add citation/schema verification, negative cases, and baseline metrics.
3. **LLM planning:** add structured planning, catalog validation, evidence-informed bounded drill-downs, and tool/LLM budgets.
4. **Logs and changes:** add log search and structured flag-change logs through the existing backend; add a flagd watcher only if upstream lacks the signal.
5. **Reliability and scale:** harden PostgreSQL job leases, heartbeat renewal, retries/dead-letter state, immutable run revisions, SSE or polling progress, and worker horizontal scaling. These boundaries exist from the first slice; this stage improves them rather than changing the queue or process topology.
6. **Polish:** self-tracing, measured evaluation results in the README, a concurrency test with controlled backends, and a short reproducible demo.

## Resume framing

Describe the system as a **bounded, evidence-grounded investigation workflow**. Avoid claiming “autonomous” behavior or scalability without measurement. Strong portfolio evidence comes from the evaluation table: number of injected-fault scenarios, top-1/top-3 service accuracy, citation validity, abstention/unsupported-claim rate, maximum tool/LLM calls, measured latency, and model cost. Use real measured values only; do not fill in example targets as achieved metrics.

## Learning concepts covered by this project

- OpenTelemetry signals, instrumentation, context propagation, and Collector pipelines.
- Service catalogs and dependency maps.
- Human-language intent parsing and structured LLM planning.
- MCP tool contracts and backend adapters.
- Asynchronous job queues, worker pools, retries, idempotency, and dead-letter queues.
- PostgreSQL persistence, checkpoints, and investigation state.
- Time windows, metrics queries, trace/log correlation, and change-event analysis.
- Evidence reduction, citations, partial coverage, and cautious diagnosis.
- LLM tool budgets, context minimization, and cost-aware deterministic processing.
- Chat UI progress, editable parameters, and report visualization.
- Independent service deployment and horizontal worker scaling.

## Summary

The target project is a chat-driven, evidence-first investigation system. The engineer supplies a question and optionally a time; no service, trace ID, or query syntax is required. The API parses supported time expressions without an LLM, defaults to request time when time is missing or unclear, clamps the query end for ingestion lag, creates an incident window and equal-length baseline, then shows the resolved window for editing. Each question/window pair is an immutable run; an edit creates a linked run.

The worker runs a persisted, bounded state machine. Deterministic triage checks golden signals and baselines; the LLM selects validated drill-down intents from a catalog when language understanding is useful. A standalone MCP server provides typed, read-only queries over existing Prometheus, Jaeger, and log backends. Code reduces and correlates evidence, validates citations, and builds the report. A maximum of three LLM calls per investigation is an initial configurable assumption; deterministic work does not consume a model call. PostgreSQL is both the investigation store and the queue in every environment; workers use row claims plus `LISTEN`/`NOTIFY` and a 60-second fallback check.

The OpenTelemetry demo remains a separate telemetry-producing project. It instruments demo services and emits traces, metrics, logs, and flag-change events as structured logs. First check whether the upstream demo already emits flag-change events; if not, add a small watcher alongside the demo rather than forking it. The Collector routes telemetry to the existing backends. OpsPilot reads the resulting data through MCP tools and is responsible for the investigation, not for generating or owning the demo application's telemetry.

An evaluation harness is a core part of the project: it uses repeatable positive and negative scenarios to measure root-service accuracy, citation validity, unsupported claims, tool/LLM use, latency, and cost. OpsPilot should also trace its own phases. Report performance and resume claims only from measured results. This gives the project a learning and portfolio story across observability, distributed systems, MCP, bounded LLM planning, evidence-grounded diagnosis, and evaluation without adding components only for keywords.
