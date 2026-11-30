# Phase 4 flag change correlation

## User flow

Ask “Why did checkout fail?” and choose the incident time. OpsPilot searches for recent changes to checkout and its catalog dependencies. The chat shows a change only when there is an audit event in the selected environment and time range. Findings and possible explanations retain their independent evidence.

```mermaid
sequenceDiagram
    participant Operator
    participant Demo as Demo flagd UI
    participant Collector
    participant OS as OpenSearch
    participant Worker as OpsPilot worker
    participant MCP
    Operator->>Demo: Change a flag
    Demo->>Demo: Validate and atomically save configuration
    Demo->>Collector: Export a structured OTLP log
    Collector->>OS: Index the log
    Worker->>MCP: Collect metrics, traces, and logs
    Worker->>MCP: Search changes for the service and dependencies
    MCP->>OS: Read matching audit events
    MCP-->>Worker: Return bounded, validated event records
    Worker->>Worker: Compare event time with first observed impact
    Worker-->>Operator: Save event and impact citations for the chat
```

## Producer in the separate Demo repository

The Demo base commit is `155d637d`. The Configurator already had a local write hook for change spans and logger messages. Phase 4 uses that same post-write point to send structured OTLP logs directly to the existing Collector. The producer is in `src/flagd-ui/lib/flagd_ui/flag_audit.ex`. Its setup and event example are in `src/flagd-ui/FLAG_CHANGE_AUDIT.md` in the Demo repository.

Storage serializes the writes and rejects invalid flag or variant input before persistence. The audit routine compares the before and after maps only after a successful save. A bounded supervisor sends at most eight concurrent export requests. Each write exports one batch of changed allow-listed Demo flags.

The event body contains a version, event ID, UTC event time, deployment environment, known flag key, change action, and optional safe variant labels. The OTLP resource identifies `flagd-ui` and the environment. Variant labels outside the allow-list are unknown. Startup, identical configuration, and rejected writes produce no event. A persisted change says what the Configurator accepted. The flag evaluator may observe it later. Delivery is best effort.

## Consumer in OpsPilot

| Component | Responsibility |
|---|---|
| `search_changes` | Validate up to 16 catalog services, a deployment environment, a UTC window up to one hour, and a limit from 1 to 50. |
| OpenSearch adapter | Filter the Demo's `flagd-ui` logs by the query time range and requested flag keys. Validate the version, environment, key, ID, and timestamp again against the parsed body. |
| Worker | Make at most one additional MCP call. Search from the baseline start through the incident end, capped to the most recent hour. Include up to two levels of catalog dependencies. |
| Report correlation | Cite the change event and any independent evidence of subsequent degradation using separate IDs. |

Set `OPSPILOT_ENVIRONMENT` on the worker to match `DEPLOYMENT_ENVIRONMENT_NAME` on the Demo flagd UI. Both default to `demo`. The MCP service uses the same `OPSPILOT_OPENSEARCH_URL` used for Demo application logs. Service and deployment values come from configuration and the catalog. Chat inputs stay the question and optional time.

A matching failed span from the affected service provides a time for the first observed error in the sampled traces. A matching application log can provide another citation when both trace and span IDs agree. For a window-level metric comparison, the change must affect the selected service and precede the start of the incident window. The report uses an increase in error rate or a greater than 20% increase in p95 latency as metric evidence.

A nearby change without supporting impact evidence appears as context. Correlation records temporal order in the sampled evidence and does not promote a flag change into a cause. The evidence endpoint returns the original UTC event time, safe variant labels, and stable audit ID. The report's `change_search_status` distinguishes an empty search, an unavailable source, and an older MCP server without this tool. Empty change results leave the chat section hidden.

## Local acceptance results

The rebuilt flagd UI passed its 47 existing tests. A temporary instance used a copy of the Demo flag file and sent logs to the running Collector. Updating `paymentFailure` from `off` to `25%` yielded one event in OpenSearch. Reading it independently and calling `search_changes` returned the same event ID. The same value written again, an invalid variant, and restarting the UI yielded no additional event. Queries for another environment or unrelated service returned empty results.

The API and actual worker saved two investigations through MCP HTTP and disposable PostgreSQL. Both cited the same event. The healthy window had zero impact citations. After separate synthetic checkouts failed with invalid card data, the second window cited the matching failed Payment span and application log as independent impact evidence. This isolates the correlation check from fault generation. The test changed a copy of the flag configuration and left the running Demo configuration intact. All cited records opened through the evidence endpoint.
