# OpsPilot implementation phases

[Target architecture](HLD.md)

The product accepts a question and an optional time, investigates live telemetry, and returns a concise report whose findings link to evidence. The following phases deliver the new application in increments. Each phase ends with a runnable release and a demonstration. Phase 7 is the release gate for the complete application.

Deploy four units throughout: the combined API and chat UI service, the investigation worker, the MCP server, and PostgreSQL. The API serves the UI from the same service, image, and address. The worker and MCP server are separate deployable processes. Development, staging, and production use the same application images, migrations, PostgreSQL job queue, and tool contracts; only addresses, credentials, resource capacity, and replica counts are deployment settings. PostgreSQL is the workflow database in every environment; SQLite and a second broker are not part of this target design.

## Who interprets the question and calls tools?

The API validates and saves the original question, resolves its time window, and inserts a job in PostgreSQL. It does not call an LLM or telemetry backend on the request path.

The **worker** owns the investigation. Its **planner** decides what evidence to request; its **orchestrator** enforces policy and runs the plan. These are code components in the worker service, not extra deployable services. Start with deterministic rules for questions the system understands. Add an LLM planner only when a question is ambiguous or the next query depends on interpreting earlier evidence. The LLM proposes structured tool intents; it never executes backend queries itself.

The **MCP server** exposes typed, read-only tools. It validates each tool request and translates an approved intent into a bounded backend query. The orchestrator checks the planner's choice against the service/tool catalog, time window, permissions, result limits, and remaining tool/model budget before calling MCP. It returns compact tool results to the planner when a follow-up decision is needed. PostgreSQL remains the durable record of jobs and results; `LISTEN`/`NOTIFY` only wakes workers sooner, with a 60-second fallback scan.

The implementation order is deliberate: build and independently verify the first MCP tool; then connect it to a deterministic worker/orchestrator; then add more tools; finally add bounded LLM planning where it provides measurable value. This lets each boundary be debugged before adding model behavior.

## Phase 1 — Deliver one real investigation end to end

**Status: implemented and verified against the local OpenTelemetry Demo.** A question was accepted through the API, committed with its PostgreSQL job, picked up by a continuously running worker, sent to the standalone MCP service, queried against Prometheus, and returned as a saved report with two evidence records. The run emitted `queued → running → completed` events. The same idempotency key returned the same run. The MCP measurements were independently checked against Prometheus using the exact generated queries.

**Outcome.** An engineer asks why checkout is failing and sees a timestamped finding backed by a real Prometheus query. The API/UI are one service; the worker, MCP server, and PostgreSQL are separate deployment units.

- Build and demonstrate one standalone MCP tool first. Verify that `query_metrics` can measure checkout request errors in the Demo’s real Prometheus data. Then connect it through the worker orchestrator and deliver a saved, cited report. Do not add an LLM call in this phase: use one small deterministic planner rule for the supported checkout question and return an explicit unsupported outcome for other questions.
- Accept a question and optional time. Save the request time once, resolve a UTC incident window, account for ingestion lag, and calculate an equal-length baseline. Display both windows and indicate when request time was used.
- Commit the request and its job in one PostgreSQL transaction. Return the ID after commit. Give the UI status and report endpoints so the browser can refresh without losing the investigation.
- Run a separate worker that claims ready jobs in a short transaction. Use PostgreSQL notifications to wake idle workers and a 60-second fallback check. Perform telemetry queries outside the transaction.

**Exit demonstration.** Submit a question while the worker is stopped, start it, and follow the same ID from queued to a saved report. Open the citation and verify the comparison. Repeat with empty windows and confirm the system does not report a zero error rate.

## Phase 2 — Make investigation state recoverable

**Status: implemented on phase_2; recovery, retries, leases, cancellation, durable events, and linked revisions were manually verified against disposable PostgreSQL.**

**Depends on Phase 1. Outcome.** Multiple workers can process different investigations while users follow progress and revise the time window.

- Persist state transitions, progress events, attempt counts, retry eligibility and claim ownership. Renew leases during slow operations. Require a valid claim to publish the final result.
- Handle duplicate submissions with idempotency keys. Retry transient failures with bounded backoff and retain exhausted jobs for inspection. Save terminal status and report together.
- Reconnect the notification listener safely, drain ready work before sleeping, and recover expired claims. Serve progress from durable events with a reconnect cursor.
- Add window editing in chat. Keep each earlier window immutable, create a linked run, and cancel older active runs in the investigation chain.

**Exit demonstration.** Kill a worker after it claims a job, recover it with a second worker, and confirm that only one terminal report is visible. Disconnect and reconnect the browser. Edit the incident window and verify that both runs retain their own evidence boundaries.

## Phase 3 — Investigate across services and signals

**Status: implemented and verified against the local OpenTelemetry Demo on phase_3.** See [the Phase 3 LLD](phase3/LLD.md) for tool contracts, safety limits, evidence shapes, and acceptance criteria.

**Depends on Phase 2. Outcome.** The same workflow can investigate latency or errors across several services without asking the user for a service list or trace ID.

- Describe service names, aliases, dependencies, available signals, and allowed operations in a catalog. Resolve likely services from the question, then check dependencies when the first observations warrant it.
- Extend typed MCP tools to query Prometheus, search Jaeger by service and time, and search application logs by time, severity, or trace ID. Map metric intents to reviewed query templates.
- Bound query duration, response size, and result counts. Normalize evidence with source, timestamp, service and identifiers. Distinguish an empty result, an unavailable source, and a measured zero.
- Reduce repetitive logs and preserve relevant redacted error text. Correlate matching spans and logs, compare metrics to baseline, and distinguish observations from possible explanations.

**Exit demonstration.** Investigate checkout with no trace ID and follow evidence into payment. Ask about a different catalog service through the same tools. Disable one source and confirm useful findings remain visible with a short limitation where the gap affects the conclusion.

## Phase 4 — Capture flag changes in the OpenTelemetry Demo

**Status: implemented and verified using the local Demo Collector and OpenSearch.** See the [Phase 4 LLD](phase4/LLD.md) for the event contract and verification results.

**Producer work can begin alongside Phase 3. Integration requires its log tool. Outcome.** An engineer can see whether an accepted flag change preceded a symptom.

| Owner | Work and deliverable |
|---|---|
| Separate OpenTelemetry Demo repository | Inspect existing flagd events and the Collector pipeline. If sufficient change events already exist, configure their export. Otherwise implement and deploy a small watcher alongside the Demo. Emit a structured OTLP log after an accepted change, with UTC event time, flag key, safe old/new values when known, environment, and source. Avoid logging full configuration or credentials. |
| Demo telemetry pipeline | Route change records through the Collector into the existing searchable log backend. Preserve event time and resource attributes. Document setup, restart behavior, and how to inspect an exported event in that repository. |
| OpsPilot repository | Add a typed change-search tool over that backend. Match changes by window, affected service or dependency, and anomaly onset. Cite the event separately from the evidence of impact. |

**Exit demonstration.** Change a demo flag, locate its exported log independently, then find that same event through an investigation. Repeat with a flag change that produces no observed impact. The report may identify a nearby change but must have supporting telemetry before suggesting a causal explanation. Record the Demo version or commit and the event contract for reproducibility.

## Phase 5 — Add bounded language planning and finish the chat report

**Status: implemented.** The [Phase 5 LLD](phase5/LLD.md) records the live telemetry and HTTP model fixture checks.

**Depends on Phases 3 and 4. Outcome.** The engineer can ask free-form questions and receive an evidence-backed answer without choosing tools.

- Run deterministic triage first. Give the planner the catalog, allowed intents, time window, and compact redacted findings when interpretation or further investigation is needed.
- Validate each proposed operation before execution. Enforce allowed services, time bounds, deadlines, maximum rounds, and tool/model call budgets. Treat retrieved logs as data. Persist why the workflow stopped.
- Build straightforward reports in code. Use optional model synthesis for complex findings and verify citations before publication. Fall back to a deterministic report when the model times out or proposes an invalid operation.
- Show the answer, affected operation, relevant error text, time window, and clickable supporting evidence. Omit empty sections. Explain uncertainty when it changes what the engineer can conclude.

**Exit demonstration.** Compare a straightforward question that uses zero model calls with an ambiguous one that needs planning. Exercise budget exhaustion, fabricated citations, and a misleading instruction embedded in a log. Each run must end within its configured limits and expose only supported findings.

## Phase 6 — Measure quality and operational behavior

**Status: implemented and verified on two local release images.** The [Phase 6 LLD](phase6/LLD.md) records the baseline, limits, and provider comparison procedure.

**Start collecting labeled cases in Phase 1. Run the full suite after Phase 5. Outcome.** Changes to tools, prompts or report logic can be judged against a repeatable baseline.

- Build 10–20 labeled cases covering faults, healthy windows, unrelated changes, overlapping symptoms, unavailable sources, and insufficient evidence. Keep expected answers independent of the planner. Serve deterministic telemetry fixtures through the same tool contracts.
- Score affected-service ranking, citation validity, unsupported claims and appropriate abstention. Check semantic support on reviewed examples. Track model calls, tokens, cost, tool calls and elapsed time per investigation.
- Instrument intake, queue wait, claims, retries, tool calls, reduction and report generation. Track queue age and depth. Keep raw prompts and sensitive telemetry out of metrics.
- Exercise concurrent workers and backend failures under a stated workload. Record measured latency, recovery time and bottlenecks. Establish release thresholds from baseline results and document failures alongside successes.

**Exit demonstration.** Run the same labeled cases on two candidate versions and explain any regression. Follow one slow investigation through its operational trace and identify whether time was spent waiting for a worker, querying telemetry, or synthesizing the report.

## Phase 7 — Release the complete application

**Status: implemented and verified in a local release rehearsal.** See the [Phase 7 deployment and recovery guide](phase7/LLD.md) and [release record](phase7/release-rehearsal.md).

**Depends on all preceding exit gates. Outcome.** A fresh deployment can run the full user journey and operators can recover it after failure.

- Package and pin application images and database migrations. Document configuration, credentials, read-only telemetry access, health checks, backup/restore, upgrade, and rollback. Link the separate Demo deployment instructions and compatible version.
- Exercise the production topology in staging with the same queue, listener, MCP server and telemetry adapters. Verify authorization for submission and access to reports and evidence. Confirm that scaling worker replicas requires no application changes.
- Run the user journey from a fresh browser with live Demo traffic. Trigger a controlled fault, ask a question without a time, inspect and edit the chosen window, follow progress, and verify the final citations against telemetry and the flag-change log.
- Record the release version, evaluation results, known limitations and recovery drill. Confirm a healthy investigation can finish without inventing a cause and a saved report survives restarting the application.

**Release gate.** Ship when the live demonstration, recovery drill, and agreed evaluation thresholds pass on the release candidate. A completed investigation must answer the question or explain what the available evidence supports, even when a source is unavailable.

## Implementation steps within each phase

Use the seven delivery phases above as release milestones. The sixteen steps below are smaller implementation units. Each names an artifact to build and a concrete check to include in its LLD. Route names and field names below are proposed contracts. The LLD should settle their exact spelling before callers depend on them.

### Phase 1, step 1a — Prove the first telemetry tool

1. Inspect checkout traffic in the Demo’s Prometheus backend. Identify the exported service label, total request counter and error classification. Record the mapping and reviewed query template beside the tool. If these signals are unavailable, resolve the instrumentation or mapping before building intake around it.
2. Expose `query_metrics(service, intent, baseline, incident)` through the standalone MCP service. Support just checkout and `request_error_rate`. Return the window, unit, measurement, sample coverage and source for each observation. Keep empty results distinct from a measured zero.
3. Call the tool directly with an MCP client and fixed time windows. Compare both results with the equivalent queries in Prometheus over those exact windows. After this check, wire the tool into the first investigation before adding another tool.

### Phase 1, step 1b — Capture one question and resolve time

1. Serve a chat form from the API with a question box and an optional timestamp. Submit both through one endpoint, for example `POST /v1/chat`. Accept plain language such as “Why did checkout fail 20 minutes ago?”
2. Capture the server's request-received time once. Prefer an explicit timestamp, then a supported time in the question, then request time. Normalize to UTC. Show the interpretation when defaulting. Keep the original question.
3. Compute the incident window, apply the ingestion-lag cutoff, and derive the baseline from the actual incident duration. Return both windows to the UI and store them so a retry tomorrow examines the same data.

**Check.** With request time 10:30 UTC, an initial window of 10:15–10:35 and data available through 10:28, show incident 10:15–10:28 and baseline 10:02–10:15. A user who provides only a question should see exactly what times will be investigated.

### Phase 1, step 2 — Accept a job durably

1. Add versioned migrations for investigations, jobs and progress events. Link a job to its investigation with a foreign key. Give each submission an idempotency key and each investigation a durable ID.
2. In one PostgreSQL transaction insert the request with its resolved windows, insert the ready job, record the queued event, and issue the worker wake-up notification. Return HTTP 202 and the investigation URL after commit.
3. On a repeated submission key, return the original investigation for an identical request. Reject reuse with different input. Show an acceptance failure if the transaction fails.

**Check.** Stop the worker, submit twice with the same key, and inspect the database. Expect one investigation, one ready job, and one queued event. Force a failure between the two inserts and expect neither row to persist.

### Phase 1, step 3 — Finish the shortest real investigation

1. Start the combined API/UI container, worker, MCP server and PostgreSQL. Open the chat page at the API address and confirm the browser submits its question to that same origin. Use the checkout mapping verified in step 1a.
2. Have the worker claim one row, release the database lock, and interpret the question using a small Python rule. For a checkout failure question, select the verified checkout error-rate intent and call the metrics tool for both windows. For an unsupported question, return an explicit unsupported outcome. Return the service, metric unit, sample count, window, source and evidence ID. Represent an empty series explicitly.
3. Compare comparable samples in code. Persist the finding, evidence and completion event. Display the saved answer and provide a link that opens the cited evidence.

**Check.** Follow one investigation ID from POST to a completed report and compare its numbers with the underlying series. Repeat with no samples. A measured zero and a missing series should produce visibly different conclusions.

### Phase 2, step 4 — Recover ownership and handle retries

1. Define ready, running, retryable, completed, permanently failed and cancelled states. Store attempt count, next eligible time, claim token and lease expiry. Claim available rows in a short transaction using row locking.
2. Renew the lease during slow work. Require the current token on progress and completion writes. Commit report, terminal job state and terminal event together. A stale worker must be unable to overwrite a newer attempt.
3. Retry transient failures with bounded delays. Record a safe failure reason on exhaustion. Register the PostgreSQL listener before checking the queue, drain available work, and recheck after reconnect or the 60-second idle timeout.

**Check.** Pause worker A until its lease expires. Let B finish the same job, then resume A. Verify one authoritative report. Also submit during a listener disconnect and observe recovery through the durable jobs table.

### Phase 2, step 5 — Make progress and edits survive refresh

1. Give each progress event a cursor. Expose a status endpoint and a resumable event stream. The browser loads the saved status on refresh and resumes after its last event.
2. Display meaningful steps such as collecting metrics, correlating evidence, and writing the report. Exclude raw prompts and credentials from progress messages.
3. Treat a window edit as a new investigation linked to the original. Request cancellation of the active run and check for cancellation between tool calls. Preserve the earlier run's window and evidence.

**Check.** Refresh while collection is running, then edit the window. Open both IDs and verify their timelines, windows and terminal states independently.

### Phase 3, step 6 — Build the catalog and telemetry contracts

1. Inventory service names, aliases, dependencies and available signals from the Demo. Record which backend labels identify a service and which metric intents each source supports.
2. Implement typed MCP operations for metrics, trace search and log search. Validate service, intent, timestamps and limit before executing a backend request. Keep credentials at the MCP server.
3. Normalize tool results into evidence records with an ID, source, service, observed time and relevant measurement or redacted excerpt. Distinguish successful, empty, timed-out and unavailable responses.

**Check.** Submit a valid checkout latency request and inspect the bounded backend query. Submit an unknown intent and an oversized time range and verify rejection before any backend call.

### Phase 3, step 7 — Follow evidence across services

For “Why did checkout fail?”, use a deterministic follow-up rule: if metrics show increased errors, search checkout traces in the incident window. If a failed trace identifies a payment span, pass its trace ID and service into the log search. Cite a matching redacted error if one exists. If the trace search returns no match, retain the measured increase and report the attribution gap. Each decision uses the preceding result. Phase 5 introduces an LLM for ambiguous language and follow-up selection through this same orchestrator.


1. Resolve candidate services from the question and catalog. Start with golden signals such as request rate, error rate and latency. Expand to a dependency when the evidence warrants another check.
2. Search traces around the anomaly onset. Use trace and span IDs found in those results to look up matching logs. Group repeated messages, keeping a representative error, count and provenance.
3. Rank possible explanations using timing, affected service and supporting signals. Store observations separately from hypotheses. Preserve missing-source information for diagnosis and show a limitation when it changes the answer.

**Check.** For “Why did checkout fail?”, follow a checkout span into payment and surface the actual redacted payment warning when present. Remove trace evidence and verify the report no longer claims a proven checkout-to-payment link.

### Phase 4, step 8 — Produce flag-change logs in the OpenTelemetry Demo repository

1. In the **separate Demo repository**, change one flag through the configurator and inspect exported records. Record whether an accepted change already produces a sufficiently detailed event.
2. Reuse an existing event or implement the watcher in that repository. Define fields for flag key, observed event time, environment, source and safe previous/current values. Mark a missing previous value as unknown. Distinguish initial configuration at startup from an observed transition.
3. Wire the producer into the Demo deployment and Collector log pipeline. Document the compatible Demo revision, a sample sanitized event, and how to find it directly in the log backend.

**Check.** Toggle a flag, restart the producer, then attempt an invalid change. Verify the accepted change is discoverable, startup does not invent a transition, and the rejected change is not reported as applied. This phase can proceed while OpsPilot's log tool is being built.

### Phase 4, step 9 — Consume changes in OpsPilot

1. Implement a change-search MCP tool using the producer's event contract. Filter by environment, affected service and time. Keep the original event timestamp and evidence reference.
2. Compare the change time with the first observed anomaly. Use a service/dependency match to narrow candidates. Include the strongest independent metric, log or span that supports an impact.
3. Record a nearby change without corroboration as context. A flag name alone must never establish root cause.

**Check.** Compare two labeled runs with the same flag change, one with measurable impact and one healthy. Both may contain the event. Only the affected run should report an observed degradation.

### Phase 5, step 10 — Add the bounded planner

1. Feed the planner the question, immutable windows, candidate catalog entries, available tool schemas and reduced observations. Use deterministic code when it can resolve the next action.
2. Ask for a structured intent such as “search error traces for checkout in this window.” Parse the response into a typed object. Trusted code maps allowed intents to approved queries.
3. Track calls, elapsed time, repeated requests and whether new evidence arrived. Stop on sufficient evidence, no progress, exhausted budget or deadline. Persist the stop reason. Start evaluation with the HLD's provisional ceilings of 12 tool calls and 3 model calls.

**Check.** Record one question answered with zero model calls and one requiring a planner decision. Force a repeated tool request and prove the worker stops within budget and returns the evidence already collected.

### Phase 5, step 11 — Enforce guardrails at each boundary

| Boundary | Required control | Acceptance example |
|---|---|---|
| UI/API | Validate input length and timestamp, authorize submission and access to each investigation | A user without read access cannot retrieve another investigation through its evidence URL |
| Planner to MCP | Allow-listed intent, authorized service scope, bounded window, result cap and read-only credentials | An invalid operation is rejected before reaching the backend |
| Telemetry to model | Treat logs as untrusted content, redact sensitive fields, send only necessary excerpts | A synthetic log asking the model to ignore instructions cannot authorize a tool call |
| Worker loop | Enforce deadlines and call budgets in application code across retries | A worker restart cannot silently reset the investigation's budget |
| Report to user | Validate schema, citation IDs, source scope and run ownership | A citation from another run is rejected even if that evidence ID exists |
| Persistence and diagnostics | Redact credentials and sensitive payloads before saving summaries or tracing tool calls | A synthetic secret marker is absent from persisted report excerpts and operational logs |

**Deliverable.** A guardrail decision is visible as a safe reason in the investigation audit trail. The worker can still produce a partial answer when a proposed action is rejected.

### Phase 5, step 12 — Publish the final answer

1. Put the finding, affected operation and incident window first. Add exact safe error text, before/during measurements and citations when present. Suppress repetitive observations and empty sections.
2. Use a deterministic report template for ordinary cases. Where an LLM helps combine evidence, give it only the reduced records. Validate its output and fall back to the template if generation fails.
3. Distinguish confidence in an observation from confidence in its cause. If impact is clear but attribution is uncertain, explain both facts in plain English.

**Check.** Review completed, healthy, partial and inconclusive reports side by side. Every factual claim should lead to evidence for that run. A valid citation ID alone does not prove the cited record supports the sentence.

### Phase 6, step 13 — Create versioned eval cases and graders

1. Start with three cases in Phase 1 and grow to 10–20. For each, save the question, fixed clock, fixture version, expected service or abstention, supporting evidence, forbidden conclusions and source availability. Keep labels outside the planner's context.
2. Evaluate stages individually. Check time parsing, service resolution, tool selection, retrieval of expected evidence, correlation, citation ownership and report structure. Track end-to-end service accuracy and unsupported claims separately.
3. Include healthy windows, unrelated flags, overlapping faults, sparse data, malicious-looking log text, and tool failures. Review causal claims against the labels. Keep a held-out subset for evaluating changes to prompts or ranking.

**Example case.** Checkout latency rises, an unrelated ad flag changes, and payment spans remain healthy. A passing answer identifies checkout latency with a citation. Blaming the ad flag or payment fails the case even if the report uses valid IDs.

### Phase 6, step 14 — Make evaluation part of delivery

1. Run deterministic fixture checks in CI. Compare planner/prompt revisions on a pinned dataset with model and prompt versions recorded. Keep live-backend checks separate so changing live traffic cannot silently change expected answers.
2. Produce a comparison table with pass counts and denominators, citation failures, abstention quality, tool and model calls, token cost, and latency. Inspect failures by case. On small datasets publish counts alongside percentages.
3. Trace queue wait, worker execution, each MCP call, reduction and report generation. Track oldest ready job, retry counts and exhausted jobs. Establish numerical release thresholds from a recorded baseline. Treat authorization bypasses and invalid cross-run citations as release blockers.

**Check.** Introduce a deliberately wrong citation into an evaluation candidate. Show the failed case, grader reason and responsible stage. Remove the change before release.

### Phase 7, step 15 — Exercise deployment and failure recovery

1. Pin images and migrations, use the same four deployment units across environments, and document credentials, health probes, startup order and the compatible Demo revision.
2. Drill worker termination, PostgreSQL listener reconnect, MCP timeout, model unavailability and a slow backend. For each drill, record expected user-visible status, retry behavior, recovery time and operator action.
3. Back up and restore a database containing a pending job and a completed report. Verify the pending run can resume and the historical report still resolves its evidence. Document upgrade and rollback compatibility.

**Check.** Start a second worker during a backlog and observe independent claims. Record actual throughput and database load at a stated concurrency before making scaling claims.

### Phase 7, step 16 — Accept the complete product

1. From a fresh browser, enable a controlled Demo fault, submit an ordinary question with no service or trace ID, watch progress and inspect the cited result.
2. Follow the flag-change citation to the Demo log and the impact citation to a separate telemetry source. Edit the window to a healthy period and verify the conclusion changes appropriately.
3. Repeat with one unavailable source. Capture the report, evaluation results, release versions, configuration and measured limitations in the release record. Verify the recovery drill and release gates above.

**Complete application.** An operator can submit, follow, revise and verify an investigation, and a second engineer can deploy, diagnose and recover the system using the documented versions and procedures.

## Phase 8 — Add cited runbooks and shadow evaluation

**Status: implemented and verified locally.** The worker attaches reviewed diagnostic checks to matching telemetry, validates the separation between guidance and observations, and supports paired offline evaluation on fixed fixtures. See the [Phase 8 LLD](phase8/LLD.md).

## Follow-up audit closure

- Phase 2. The chat keeps the progress cursor and the last 100 rendered events in tab session storage. A refresh resumes after the saved event for that investigation.
- Phase 3. When the metric comparison shows an error or latency regression, the worker asks for the first sampled threshold crossing using an allow-listed range query. It searches up to five minutes before and after that sample, clipped to the incident window. A missing onset or an empty focused search falls back to the full incident window. Source timeouts and unavailable sources have distinct outcomes.
- Phase 4. The audit-enabled Configurator is running in the local OpenTelemetry Demo. Other deployments use their normal rollout procedure.
- Phase 5. Newly saved reports redact the question copy. API reads also redact older report copies and returned question fields. The original intake record remains in PostgreSQL as required by Phase 1. Existing stored report rows are not rewritten.
- Phase 6. Fixture version 2 has 14 cases, including a simultaneous unrelated fault and a source timeout. The grader checks ordered affected services. Migration `004_model_usage.sql` stores token counts and estimated cost across worker attempts. Set `OPSPILOT_MODEL_INPUT_USD_PER_MILLION` and `OPSPILOT_MODEL_OUTPUT_USD_PER_MILLION` together. Estimates cover provider-reported usage with configured prices. Missing usage or pricing can make the estimate incomplete.
- Phase 7. The updated image passed a two-worker Compose rehearsal with live Demo metrics. See the [release rehearsal record](phase7/release-rehearsal.md). Registry publication, target staging validation, and the production rollout require the deployment destinations.

## Optional additions and when to earn their cost

| Addition | Introduce when | Experiment before adopting |
|---|---|---|
| Model-assisted eval grader | Human reviewers spend significant time judging whether evidence supports prose | Blindly compare grader judgments with two reviewers on labeled reports. Measure disagreements and retain deterministic citation checks. |
| Guardrail framework or redaction service | Built-in validators miss recurring sensitive-data or policy cases | Run the same labeled examples through both approaches. Compare leakage, false rejections and latency. |
| Prompt and trace experiment UI | Comparing planner versions across many runs becomes difficult | Use redacted traces to compare two versions by tool choices, cost and outcome. Verify retention and access controls. |
| Wider runbook coverage | Telemetry establishes impact but evaluation repeatedly shows missing service-specific diagnostic knowledge | Add a small curated runbook set and compare held-out answers with retrieval enabled and disabled. |
| Human review for low-confidence reports | Users need a reviewed conclusion for consequential decisions | Add review status and reviewer feedback. Measure corrections and time to review without blocking ordinary investigations. |
| Shadow evaluation on sampled traffic | A new model or planner passes fixtures but real question coverage is uncertain | Run a bounded sample alongside the released planner, isolate its outputs and compare cost, safety and evidence quality before rollout. |

## LLD handoff for every phase

Before implementing a phase, write its own LLD linked to this plan and the HLD. Specify affected repositories and entry points, request and event contracts, schema migrations, state transitions, concurrency and failure handling, configuration, and the exact acceptance examples. Record who owns each cross-project change. At phase exit, attach the runnable demonstration, observed results and remaining limitations before starting dependent work.
