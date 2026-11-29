# Phase 1 LLD — First live checkout investigation

**Delivery contract.** An engineer opens chat, asks “Why did checkout fail?”, sees the time windows used, and receives a saved observation about checkout's request error rate with clickable evidence. This slice answers whether errors increased. A rate alone cannot identify the cause.

**Status: implemented and verified.** The API serves the chat page, stores requests/jobs/events in PostgreSQL, the separate worker listens for PostgreSQL notifications and claims jobs, and the MCP server uses the official Python SDK to query the Demo's Prometheus data. A live run was followed through `queued → running → completed`; its saved evidence was opened through the API. The exact MCP-generated PromQL was also queried independently against Prometheus and returned matching counters. The code tests use mocked Prometheus responses for repeatable edge cases; the illustrative values below are examples, not live measurements.

[Implementation plan, steps 1–3](../implementation-phases.md) · [Architecture and environment parity](../HLD.md)

## One request through four deployable units

~~~mermaid
sequenceDiagram
    actor User
    participant A as API serving chat UI
    participant D as PostgreSQL
    participant W as Worker
    participant M as MCP server
    participant P as Demo Prometheus
    User->>A: Submit question and optional time
    A->>D: Commit investigation, ready job, queued event and NOTIFY
    A-->>User: 202, investigation ID and resolved windows
    W->>D: Claim ready row and commit
    W->>M: query_metrics for checkout and both windows
    M->>P: Read request and error counters for each window
    P-->>M: Counts or empty result
    M-->>W: Bounded observations with provenance
    W->>D: Commit evidence, report, job completion and event
    User->>A: Refresh status and open evidence
    A->>D: Read saved investigation or evidence
~~~

The API and browser assets ship in one image and use one origin. The worker calls the standalone MCP server through its service address. Only the MCP server needs the Prometheus endpoint and telemetry credentials. Use these same boundaries in development and production.

## Proposed implementation map

| Location | Owner and entry point |
|---|---|
| opspilot/apps/api | Serve chat, validate submission, resolve time, call storage, expose saved status and evidence. Browser retains the returned URL across refreshes. |
| opspilot/storage and migrations | Apply versioned PostgreSQL migrations. Own acceptance, claim and completion transactions and historical read compatibility. |
| opspilot/apps/worker | Listen for work, claim jobs, select the supported intent, call MCP, compare evidence, persist the outcome. |
| opspilot/apps/mcp | Publish the typed metrics tool, validate its arguments and execute reviewed Prometheus templates. |
| infra | Configure the four units, migration startup order, database connections, MCP address and telemetry endpoint. |
| OpenTelemetry Demo repository | Supply actual checkout telemetry and traffic. Flag-change event production belongs to Phase 4 in this separate repository. |

## Step 1a — Verify the live MCP tool first

Build the standalone MCP service with one tool, `query_metrics`, using the metrics contract in step 3. Inspect real checkout traffic in Prometheus and identify the service label, total request counter and error classification. Record the reviewed mapping. If telemetry is missing, resolve that dependency before integrating intake.

**Acceptance gate.** Invoke the tool from an MCP client for two fixed UTC windows. Compare the returned counts, units and calculated rates with independent Prometheus reads for those exact windows. Keep the tool arguments, template version and observed results with the demonstration.

## Step 1b — Intake and time

The chat form takes a question (trimmed, 1–10,000 characters) and optional timezone-aware point timestamp. The browser generates one Idempotency-Key per submission and reuses it if a network failure requires the same submission to be retried. The backend captures `received_at` once. Prefer the explicit timestamp, then an unambiguous ISO timestamp or supported relative phrase in the text, otherwise `received_at`. The current parser supports relative minutes, hours, and days such as “20 minutes ago”. For ambiguous text use the default and display that choice. Reject malformed explicit fields with 422. Explicit time ranges are not accepted in this Phase 1 slice.

Use UTC internally. For a point anchor, start 15 minutes before it and end 5 minutes after it. Clamp the end to `received_at` minus configured ingestion lag. Reject entirely unqueryable intervals. Use the actual effective incident duration for the immediately preceding baseline. Save the anchor source, requested and effective bounds and lag. Show the effective windows in the response and UI. The user can submit a corrected time as a fresh question. Linked edits and cancellation arrive in Phase 2.

**Worked submission** (IDs shortened for readability):

~~~http
POST /v1/chat
Idempotency-Key: demo-42
Content-Type: application/json

{"question":"Why did checkout fail?"}
~~~

At 10:30 UTC on 29 November with two minutes of lag, return HTTP 202, Location /v1/investigations/i42 and a body equivalent to:

~~~json
{"investigation_id":"i42","status":"queued","anchor_source":"request_time",
 "baseline":["2026-11-29T10:02:00Z","2026-11-29T10:15:00Z"],
 "incident":["2026-11-29T10:15:00Z","2026-11-29T10:28:00Z"]}
~~~

GET /v1/investigations/{id} returns the saved status, windows and nullable report. GET /v1/investigations/{id}/evidence/{evidence_id} looks up evidence within that investigation. Enforce existing API access controls on submit and reads. Return 404 for unknown records. Browser polling stops on completed or failed.

## Step 2 — Storage and handoff

| Proposed PostgreSQL record | Required fields and constraints |
|---|---|
| investigation_runs | UUID primary key, requester scope, submission key, original input fingerprint, question, received_at, immutable windows, status, nullable report JSON. Unique (scope, submission key). |
| investigation_jobs | investigation_id primary/foreign key, state, enqueued_at, claimed_at. Index ready rows by enqueued_at and ID. |
| run_events | Increasing cursor, investigation_id, status, recorded_at. Index by run and cursor. |
| run_evidence | Composite key (investigation_id, evidence_id), source, service, intent, unit, window, collected_at, normalized measurements and template version. |

Use additive tables so legacy records keep their existing shape. The API read layer dispatches to the new run store or the historical reader. A migration must run before new traffic is enabled.

**Acceptance transaction.** Insert the run using its unique submission key. On a conflict read the existing run and compare the fingerprint of normalized user input, excluding server-generated time. Identical input returns its original ID and windows even on a later day. Different input returns 409. For a new run insert its ready job and queued event, issue pg_notify on a fixed channel, then commit. Return 202 only after commit. A failure rolls back all inserts. A lost HTTP response is safe to retry.

**Worker transaction.** Commit LISTEN on a dedicated connection, then scan for work. Select the oldest ready row using FOR UPDATE SKIP LOCKED LIMIT 1, mark it and its run running, append a running event and commit. Call MCP outside that transaction. Drain available rows before sleeping. Scan on startup, reconnect, notification and a 60-second idle timeout. In the final transaction insert evidence, save the report, complete the job and append its event. Make terminal writes conditional on the running state. On a handled infrastructure failure record a safe failure reason and terminal event. A process crash after claim can leave a running row stranded in this first slice. Lease recovery and fenced retries are a Phase 2 release gate.

## Step 3 — Metrics tool and report contract

Expose `query_metrics(service, intent, baseline, incident)` over MCP using the official Python SDK's Streamable HTTP transport. Accept checkout and `request_error_rate` for this slice. Verify UTC bounds, ordering, non-overlap and configured range limits. The verified Demo mapping is `service_name="checkout"`, `span_name="oteldemo.CheckoutService/PlaceOrder"`, and `span_kind="SPAN_KIND_SERVER"` on `traces_span_metrics_calls_total`. The denominator selects this operation across status codes; the numerator selects `status_code="STATUS_CODE_ERROR"`. The Demo's provisioned RED dashboard uses the same status-code label to count error calls. A missing error-only series is treated as zero only when the corresponding total-call series is present. A missing total series remains unknown.

For each window compute estimated request and error counts from counter increases over that duration, evaluated at its end. Aggregate compatible series before dividing. Preserve unit, query parameters, source, times, template version and collection time. A missing error series is unknown unless the instrument's verified contract explicitly defines its absence as zero. A zero denominator yields insufficient evidence. Reject inconsistent counts. Bound backend timeout, response size and returned records.

| Illustrative tool result | Baseline | Incident |
|---|---:|---:|
| Requests | 200 | 100 |
| Errors | 2 | 8 |
| Error rate | 1% | 8% |
| Evidence reference | ev-base | ev-incident |

The deterministic renderer produces “Checkout's error rate rose from 1% to 8% (+7 percentage points). The metrics do not establish why individual requests failed.” Link both evidence records. For zero measured errors with positive traffic, display 0%. For missing comparable data, complete with an insufficient-evidence outcome. Distinguish that outcome from a backend timeout. Never render synthetic measurements as live findings.

### Worker decision and execution

Inside the worker, the planner uses `select_tool(question)` below to turn a supported question into a service and metric intent. The orchestrator checks that selection against the catalog, attaches the immutable windows, enforces the one-call budget, and invokes MCP. An unsupported question completes with an explanation and zero telemetry calls. The MCP server validates the arguments and executes the reviewed query template. The worker uses the returned observations to build the report.

In Phase 3 the same orchestrator can pass reduced results back to deterministic planning rules. Elevated errors can trigger a trace search, and a failed payment span can supply the service and trace ID for a log search. Phase 5 adds an LLM for ambiguous language and follow-up selection through that same validation path.

## Demo implementations of later dependencies

These illustrative Python functions are small enough to step through in a debugger when implementing Phase 1. They define replacement points without pulling later phases into the first release.

~~~python
def select_tool(question):
    # Temporary catalog and planner for the first supported question.
    words = question.casefold()
    if "checkout" in words and any(w in words for w in ("fail", "error")):
        return {"service": "checkout", "intent": "request_error_rate"}
    return None


def compare_rates(baseline, incident):
    # Inputs are validated normalized observations from the MCP tool.
    def percent(row):
        if row["requests"] in (None, 0) or row["errors"] is None:
            return None
        return 100 * row["errors"] / row["requests"]

    before, during = percent(baseline), percent(incident)
    if before is None or during is None:
        return {"outcome": "insufficient_evidence"}
    return {
        "before_pct": before,
        "during_pct": during,
        "delta_percentage_points": during - before,
        "citations": [baseline["id"], incident["id"]],
    }


# Evaluation example only. Live investigations use the real MCP tool.
example = compare_rates(
    {"id": "ev-base", "requests": 200, "errors": 2},
    {"id": "ev-incident", "requests": 100, "errors": 8},
)
~~~

| Later capability | Phase 1 behavior | Replacement milestone |
|---|---|---|
| Service discovery and multi-signal routing | Seed the one verified checkout entry. If select_tool returns None, return a clear unsupported-question outcome without querying an unrelated service. | Phase 3 catalog, traces and logs |
| Bounded LLM planner | One predetermined tool call for the selected intent, no model spend. | Phase 5 validated planning |
| Progress streaming | Poll saved status by ID while the page is open. Persist queued, running and terminal events. | Phase 2 cursor-based stream |
| Rich report and evaluation harness | Use the comparison function and three labeled examples: increase, measured zero, missing data. | Phases 5–6 expanded reporting and graders |
| Change correlation | Phase 1 reports measured impact only. No flag event is required to complete the demo. | Phase 4 Demo producer and OpsPilot change-search consumer |

## Implementation order and exit demonstration

1. Complete the live tool acceptance gate in step 1a before integrating the worker. The Phase 1 implementation has completed this check against the local Demo Prometheus service.
2. Deliver the form, API contract and time resolver. With a fixed clock reproduce the worked windows; repeat with explicit time, “20 minutes ago”, and ambiguous text.
3. Apply migrations and deliver transactional acceptance. With workers stopped submit twice using one key. Expect one job and one run. Inject a failure between inserts and expect neither. Retry a changed question with the old key and expect 409.
4. Start the worker with a queued request already present. Observe queued → running → completed through the API; open each citation and match its service, unit, timestamp and count to Prometheus.
5. Repeat with a missed notification, empty telemetry, a measured zero, an unsupported service and an unavailable backend. Confirm each follows the outcomes above. Restart the API and reopen the saved report.
6. Record the four image versions, Demo revision, metric mapping, request ID and independently checked evidence for the live demonstration. Passing the synthetic example alone does not complete Phase 1.
