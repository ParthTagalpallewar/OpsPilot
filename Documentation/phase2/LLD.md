# Phase 2 LLD: Recoverable Investigations

**Status:** Implemented on phase_2 and manually verified against disposable PostgreSQL; this document records the design contract.
**Depends on:** Phase 1 implementation and schema (`001_phase1.sql`).  
**Purpose:** Make queued investigations recoverable after worker crashes, safe with multiple workers, visible while running, and editable through a new time-window run.

## 1. Phase 2 goal

Phase 1 can accept an investigation, put a job in PostgreSQL, let a worker claim it, collect one telemetry source, and save a report. Phase 2 strengthens that flow so that:

- more than one worker can safely process different jobs at the same time;
- if a worker crashes, another worker can take over after its lease expires;
- a worker whose lease expired cannot overwrite the new worker's result;
- temporary failures retry with a delay, while exhausted work stays inspectable;
- the user can follow durable progress and reconnect without losing events;
- a user can revise the time window by creating a linked run, while the original run remains unchanged;
- cancellation is recorded and respected at safe points in processing.

This is a reliability phase. The investigation still uses the Phase 1 deterministic planner and MCP tool. It does not add LLM-based planning, additional telemetry sources, flag-change collection, evaluations, or guardrails.

## 2. Deployment and infrastructure decisions

Phase 2 keeps the agreed deployment shape:

| Deployable unit | Responsibility |
|---|---|
| API + UI service | Serves the chat interface and HTTP endpoints; accepts requests and exposes run, evidence, and event data. |
| Worker service | Runs one or more worker processes that claim and execute jobs. Scale this service horizontally when needed. |
| MCP service | Exposes the Phase 1 telemetry tool to the worker. |
| PostgreSQL | Stores investigation runs, jobs, evidence, durable events, and coordination state. |

PostgreSQL is both the durable job store and the coordination point. Workers use `FOR UPDATE SKIP LOCKED` to claim jobs and PostgreSQL `LISTEN/NOTIFY` as a wake-up hint. There is no separate SQS, Kafka, or Redis queue in this phase. The jobs table remains the source of truth; a notification can be missed without losing a job.

All environments use this same topology. Environment-specific values such as database URL, lease duration, retry limit, and worker identity are configuration, not different queue designs.

## 3. Boundaries and non-goals

### Included

- Additive PostgreSQL migration for leases, retries, cancellation, run revisions, and event details.
- Safe concurrent job claiming and fenced worker writes.
- Lease renewal during slow MCP work.
- Retry scheduling and a terminal dead-letter state in PostgreSQL.
- Listener reconnect and queue rescanning.
- Durable, resumable progress events.
- New immutable run when the user changes a time window.
- Cancellation requests and worker cancellation checks.
- Tests for concurrency, crash recovery, retries, event replay, and run revisions.

### Not included

- Replacing PostgreSQL jobs with SQS, Kafka, Redis, or another broker.
- LLM-generated query plans or an agent choosing tools.
- New Prometheus, Jaeger, or log collection capabilities.
- OpenTelemetry flag-change instrumentation (that work belongs in the OpenTelemetry demo project).
- Evaluation frameworks, model guardrails, or a generic multi-agent framework.
- Editing the time window of an existing run in place.

## 4. Current Phase 1 baseline

The current Phase 1 flow is:

```text
POST /v1/chat
    │
    ├─ PostgreSQL transaction:
    │    insert investigation_runs
    │    insert investigation_jobs (ready)
    │    insert run_events (queued)
    │    pg_notify('opspilot_jobs', investigation_id)
    │
    └─ return investigation_id

Worker:
    LISTEN opspilot_jobs
    claim_next() ── if ready job exists ──> mark running
    call MCP tool outside transaction
    save evidence + report + completed event
```

Phase 1 already has idempotent request acceptance, a job table, row-lock-based claiming, a durable event sequence, and a PostgreSQL notification. It does not yet persist claim ownership, lease expiry, retry timing, or a cancellation state. If a process dies after a job becomes `running`, the row can remain there. A worker can also finish work after another worker has taken over unless writes are fenced. The current event endpoint returns a JSON list and the UI polls; it does not yet provide a resumable stream.

The Phase 2 migration must preserve existing Phase 1 rows. It must not drop and recreate the database or reset user data.

## 5. Proposed end-to-end workflow

### 5.1 Accept and claim

```mermaid
sequenceDiagram
    actor User
    participant API as API + UI
    participant DB as PostgreSQL
    participant W as Worker
    participant MCP as MCP service

    User->>API: Submit question and time
    API->>DB: Transaction: insert run + ready job + queued event
    API->>DB: NOTIFY opspilot_jobs
    API-->>User: investigation_id, queued
    W->>DB: LISTEN, then scan eligible jobs
    W->>DB: Short claim transaction: lock job, set lease + claim token
    W->>MCP: Collect telemetry (outside DB transaction)
    MCP-->>W: Evidence result
    W->>DB: Fenced transaction: save evidence + report + terminal states + event
    API->>DB: Read run/events
    API-->>User: Current status and progress
```

### 5.2 Worker crashes and another worker recovers

```mermaid
sequenceDiagram
    participant W1 as Worker A
    participant DB as PostgreSQL
    participant W2 as Worker B

    W1->>DB: Claim job with token A and lease expiry
    W1->>DB: Renew lease while collecting
    Note over W1: Worker A crashes; renewals stop
    Note over DB: Lease expires
    W2->>DB: Scan expired running job
    W2->>DB: Schedule retry or reclaim with new token B
    W2->>DB: Collect and save result using token B
    W1-->>DB: Late completion with token A
    DB-->>W1: Reject; token A is stale
```

The second sequence is the core safety guarantee: a worker's ability to write is tied to its current claim token and lease, not merely to knowing an investigation ID.

## 6. State model

The run is the user-facing investigation. The job is the internal unit of work. Keep their states related but distinct: a job can be waiting for a retry while the run is shown as `retrying`.

### 6.1 Job states

| Job state | Meaning | Allowed next states |
|---|---|---|
| `ready` | Accepted and eligible to be claimed. | `running`, `cancelled` |
| `running` | Owned by a worker with a current lease. | `retryable`, `completed`, `dead_letter`, `cancel_requested`, `cancelled` |
| `retryable` | A temporary error occurred; wait until `available_at`. | `running`, `cancelled`, `dead_letter` |
| `cancel_requested` | A worker may still be between operations; it must stop at the next safe check. | `cancelled`, `completed`, `retryable`, `dead_letter` |
| `completed` | Work and report were saved. Terminal. | none |
| `dead_letter` | Retry limit exhausted or a non-retryable execution failure occurred. Terminal, inspectable. | none |
| `cancelled` | Work was stopped before successful completion. Terminal. | none |

An invalid transition is rejected in the repository/state-transition layer and should not be silently coerced.

### 6.2 User-facing run states

| Run state | Meaning |
|---|---|
| `queued` | Job is ready and has not started. |
| `running` | A worker currently owns the job. |
| `retrying` | A retry is scheduled for a future time. |
| `cancel_requested` | Cancellation was requested; worker has not yet reached a safe stop point. |
| `completed` | Report is available. |
| `failed` | Processing ended unsuccessfully; failure details are available. |
| `cancelled` | Processing was cancelled. |

`dead_letter` is an internal job state; the API maps it to the user-facing run state `failed` and returns a stable error code and safe summary. Do not expose stack traces, secrets, database URLs, or raw provider responses.

### 6.3 Transition rules

- Accept: create run `queued`, job `ready`, and first event in one transaction.
- Claim: change job to `running`, run to `running`, increment attempt, assign owner/token/expiry, and append an event in one short transaction.
- Retry: clear ownership, set job `retryable` and `available_at`, set run `retrying`, persist safe failure details, and append an event atomically.
- Success: after verifying current ownership, save evidence, report, job `completed`, run `completed`, and event in one transaction.
- Exhaustion: set job `dead_letter`, run `failed`, and append an event atomically.
- Cancellation: queued/retryable jobs can be cancelled immediately; running work is first marked `cancel_requested` and is stopped at a worker safe point.

## 7. PostgreSQL schema and migration design

Implement Phase 2 as a new additive migration, for example `002_phase2_recovery.sql`. Keep `001_phase1.sql` as historical baseline. The migration should be versioned and applied once using a migration ledger and the existing migration advisory lock. Do not depend on re-running a single Phase 1 schema file as the migration strategy grows.

Exact names should follow the repository's naming conventions when implementation begins. The following describes required data, not mandatory SQL spelling.

### 7.1 `investigation_jobs` additions

| Field | Suggested type | Purpose |
|---|---|---|
| `attempt` | `INTEGER NOT NULL DEFAULT 0` | Number of claims/attempts already made. Increment when a worker claims. |
| `max_attempts` | `INTEGER NOT NULL DEFAULT 5` | Maximum attempts before terminal failure. |
| `available_at` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | Earliest eligible claim time; used for backoff. |
| `claimed_by` | `TEXT NULL` | Stable worker instance identifier for diagnosis. |
| `claim_token` | `UUID NULL` | New random token for each claim; fences stale workers. |
| `claimed_at` | `TIMESTAMPTZ NULL` | When the current claim began. |
| `lease_expires_at` | `TIMESTAMPTZ NULL` | Deadline by which the worker must renew. |
| `heartbeat_at` | `TIMESTAMPTZ NULL` | Most recent successful lease renewal. |
| `last_error_code` | `TEXT NULL` | Stable machine-readable error category. |
| `last_error_summary` | `TEXT NULL` | Sanitized, bounded human-readable failure summary. |
| `cancel_requested_at` | `TIMESTAMPTZ NULL` | Durable cancellation request time. |
| `finished_at` | `TIMESTAMPTZ NULL` | Completion, terminal failure, or cancellation time. |

Update the job status constraint to support the Phase 2 states. Ensure ownership/lease fields are cleared when a job leaves `running`.

### 7.2 `investigation_runs` additions

- Add a self-reference such as `parent_investigation_id` and a stable `root_investigation_id` so a revised window is clearly linked to the original chain.
- Add a monotonically increasing `revision` per chain, protected by a transaction/unique constraint.
- Add `cancel_requested_at` if cancellation is exposed primarily on the run resource; avoid duplicate sources of truth if this is instead stored only on the job.
- Extend the run status constraint to include `retrying`, `cancel_requested`, and `cancelled`.
- Store the chosen anchor and window bounds as immutable data. A revision inserts a new run instead of changing the old run's time values.

Keep Phase 1 question, requester, idempotency key, input fingerprint, report, and creation fields. If the run input is normalized into additional columns, preserve the original input needed to explain what was investigated.

### 7.3 `run_events` additions

The existing sequence ID remains the reconnect cursor. Add structured fields needed to show progress without exposing telemetry payloads:

- `event_type` (for example `status`, `stage_started`, `stage_completed`, `retry_scheduled`, `cancel_requested`, `completed`, `failed`);
- `stage` (for example `claim`, `collect`, `analyze`, `report`);
- safe `message` for the UI;
- `attempt` when relevant;
- optional small JSON metadata with a strict allowlist.

Do not put full log lines, raw spans, credentials, prompt contents, or unbounded error text in progress events. Detailed evidence remains in the evidence endpoint/table.

### 7.4 Indexes and constraints

- Add an index that supports finding eligible `ready`/`retryable` jobs ordered by `available_at` and enqueue time.
- Add an index that supports finding expired `running` leases by `lease_expires_at`.
- Keep/ensure `(investigation_id, sequence)` or equivalent event lookup is indexed for cursor replay.
- Add a uniqueness rule for `(root_investigation_id, revision)` if revisions are stored this way.
- Use foreign keys and checks for non-negative attempts and valid lease ownership combinations where practical.
- Consider partial indexes for active job states so terminal rows do not slow queue scans.

## 8. Job claim, lease, heartbeat, and fencing

### 8.1 Claim transaction

The worker claim operation is short and never includes telemetry collection:

1. Start a database transaction.
2. Select one eligible job using `FOR UPDATE SKIP LOCKED` where it is `ready` or `retryable` and `available_at <= database_now`; alternatively select an expired `running` job for recovery.
3. Lock the associated run row when changing its visible state.
4. Increment `attempt`; generate a new random `claim_token`; record `claimed_by`, `claimed_at`, `heartbeat_at`, and `lease_expires_at` using PostgreSQL time.
5. Set job/run state and append a progress event.
6. Commit, returning the claim data to the worker.

Workers must not hold a row lock or open transaction while they call MCP. This avoids tying up database connections and blocking other work during network waits.

### 8.2 Lease renewal

The worker renews a lease while processing. Suggested initial configuration:

- lease length: 90 seconds;
- heartbeat interval: 30 seconds;
- all comparisons use database time where possible;
- values are configuration and can be tuned after measuring actual tool duration.

Heartbeat updates only succeed if job ID, `running` state, current `claim_token`, and unexpired lease still match. A failed renewal means ownership is lost. The worker must stop making external calls as soon as practical and must not publish a report.

Keep heartbeat execution isolated from the main work path so a blocking MCP call cannot prevent renewals. Use a dedicated database connection for heartbeat activity. Stop and join the heartbeat task when processing ends, including error and cancellation paths.

### 8.3 Fenced writes

Every progress update that represents worker ownership, retry scheduling, final evidence/report commit, or completion must verify the current claim token and lease in the same transaction as the write. A token from a previous attempt cannot update the run.

Final success transaction:

1. Lock/read the job and verify status, `claim_token`, and unexpired lease.
2. If the check fails, abort without writing authoritative evidence/report or marking complete.
3. Insert evidence rows (deduplicated by existing evidence ID/key rules).
4. Save the report.
5. Mark job and run completed, clear lease ownership, append completed event.
6. Commit all final state together.

This makes the report and terminal state atomic: readers do not see `completed` with a missing report or a report while the run still appears to be running.

## 9. Retry policy and dead-letter handling

Retry is for temporary execution failures, not for invalid user input.

| Failure class | Example | Action |
|---|---|---|
| Transient | MCP timeout, telemetry backend temporary 5xx, temporary connection error | Retry if attempts remain. |
| Permanent execution/configuration | Invalid MCP response contract, missing required server configuration | Do not retry automatically; fail with a safe diagnostic. |
| User/input issue | Invalid time range or unsupported request | Return validation/unsupported result; do not create repeated retries. |
| Worker crash | Process stops before completion and lease expires | Treat as recoverable attempt; reclaim or schedule retry. |

Suggested starting policy: up to 5 attempts, exponential delay `min(5 seconds × 2^(attempt - 1), 300 seconds)` plus small random jitter. Persist the chosen `available_at`; do not keep sleeping inside the worker. These are tunable defaults, not values embedded throughout code.

When retrying, save a stable error code and sanitized summary, clear the current claim, set `retryable`, schedule `available_at`, set the run to `retrying`, and append `retry_scheduled` in one transaction. When attempts are exhausted, mark the job `dead_letter` and the run `failed`, retain all relevant metadata, and let an operator inspect it. Phase 2 does not require a separate dead-letter queue service.

The claim/lease protocol gives at-least-once execution: a tool operation may run again after a crash. Phase 1 telemetry reads should be safe to repeat. Do not claim exactly-once execution of remote tool calls.

## 10. PostgreSQL notification and worker loop resilience

`NOTIFY` is only a hint that new work may exist. PostgreSQL does not retain notifications for a disconnected listener, so the worker must always rescan the durable jobs table.

Worker loop order:

```text
connect listener
LISTEN opspilot_jobs
scan and drain all currently eligible work
if no work:
    wait for notification or 60-second fallback timeout
    scan again
if listener connection fails:
    reconnect with bounded exponential backoff and jitter
    LISTEN again
    immediately scan the jobs table
```

Registering `LISTEN` before the initial scan closes the gap where a job arrives between scanning and listening. Draining ready jobs before waiting ensures a burst of queued jobs is not limited to one job per notification. The 60-second timeout is a recovery check, not a database busy loop. It is acceptable for a missed notification to add up to 60 seconds of queue delay.

Expired-lease recovery should be part of normal claim scanning or an explicit bounded reaper operation. There must not be two independent mechanisms racing without row locks and fencing.

On shutdown, stop accepting new claims, finish or relinquish current ownership safely, stop heartbeat tasks, close listener/database connections, and leave unfinished work recoverable by lease expiry. Do not mark work completed just because shutdown started.

## 11. Durable progress and reconnectable events

### 11.1 API shape

Keep the current run and evidence read endpoints. Upgrade the events endpoint to support a resumable stream, preferably Server-Sent Events (SSE):

```http
GET /v1/investigations/{investigation_id}/events
Accept: text/event-stream
Last-Event-ID: 104
```

The server loads durable events with sequence greater than 104, emits each event using its sequence as the SSE `id`, then streams newly inserted events. If the client reconnects, it sends the last received event ID and asks for the remaining events. If the browser client needs bearer authorization, use `fetch()` streaming or the project's established authenticated transport; do not put access tokens in query strings.

Illustrative event:

```text
id: 105
event: progress
data: {"status":"running","stage":"collect","message":"Collecting telemetry","attempt":1}

```

### 11.2 Stream implementation

- PostgreSQL `run_events` is the durable source of truth.
- The API reads events after the cursor before waiting, then uses notification/wait with a heartbeat timeout and reads the table again.
- A notification may be missed; cursor-based database reads recover the event.
- Send periodic SSE comments/heartbeat frames so proxies do not silently close an idle connection.
- Close the stream after a terminal state, or after a bounded connection duration and let the client reconnect with its last cursor.
- The UI reconnects automatically and can also load the run's current state to reconcile the latest snapshot.
- Replayed events are safe: clients track sequence IDs and ignore already-applied IDs.

The event log is append-only for run progress. If retention is added later, define a cursor-expired response and snapshot recovery behavior before deleting old events.

### 11.3 Event content and privacy

Progress should say what stage is happening, not embed all collected telemetry. Example stages: `queued`, `claim`, `collect`, `analyze`, `report`, `retry_wait`, and terminal states. Never log secrets or raw authorization headers. Bound message length and JSON metadata size.

## 12. Revised time window and cancellation

### 12.1 Immutable revisions

Changing the time range creates another investigation run. It does not mutate the old run's selected time range, evidence, or report.

Suggested endpoint:

```http
POST /v1/investigations/{investigation_id}/revisions
Idempotency-Key: <client-generated-key>
Content-Type: application/json

{
  "window_start": "2026-11-30T09:00:00Z",
  "window_end": "2026-11-30T10:00:00Z"
}
```

The question and other investigation context are inherited from the parent run. The user still supplies only the natural-language question and time/window controls; they do not need to provide service names, trace IDs, or telemetry query syntax.

Validation should ensure timestamps include a timezone, start is before end, range is within configured limits, and the selected time is not beyond allowed ingestion lag. Preserve the existing Phase 1 MCP time-range constraints unless the product explicitly changes them.

In one transaction, the API:

1. validates the parent run and revision request;
2. checks the idempotency key and request fingerprint;
3. allocates the next revision under the same root;
4. inserts a new run linked to parent/root, with immutable window bounds;
5. inserts its ready job and first event;
6. requests cancellation of older active runs in the same root investigation chain because the new window revision supersedes them;
7. notifies workers and commits.

Same idempotency key and same input returns the existing revision. Same key with different input returns `409 Conflict`.

### 12.2 Cancellation

Suggested endpoint:

```http
POST /v1/investigations/{investigation_id}/cancel
```

- `ready` or `retryable`: mark job/run `cancelled` immediately and append an event.
- `running`: persist `cancel_requested`; worker checks before each tool call, after a tool call, before retry scheduling, and before final commit.
- If the worker observes cancellation, it clears ownership and marks `cancelled` with an event.
- If success and cancellation race, row locking and a single transition transaction decide one terminal outcome. A worker must not commit a report after cancellation has won.
- Cancellation cannot undo telemetry reads already completed, but it prevents additional stages and authoritative completion after cancellation is accepted.

The UI displays the new revision as a separate run and retains a link to the earlier run for comparison.

## 13. Module responsibilities

| Module/area | Phase 2 responsibility |
|---|---|
| API routes | Validate inputs; expose run/revision/cancel/event endpoints; return stable status and errors. No direct multi-step SQL. |
| Investigation repository/store | Own transactions, row locks, state transitions, event append, claim/retry/lease fencing, and idempotency. |
| Worker entry point | Connect/listen, drain claims, recover listener, respond to shutdown. It orchestrates but does not implement SQL state rules itself. |
| Job processor | Run investigation stages and call MCP outside DB transactions; check cancellation and ownership between stages. |
| Lease heartbeat | Renew a claim with a dedicated connection; communicate lease loss to the processor. |
| Event stream route | Read durable events by cursor and stream them; notifications only wake the reader. |
| UI | Show current state, progress, retry attempt, selected time window, reconnect state, cancellation, and linked revisions. |
| Migration runner | Apply ordered versioned schema migrations once and safely preserve existing data. |

### Design concepts used

- **Repository pattern:** code asks a storage component to claim or transition a job instead of repeating SQL in routes and workers.
- **Unit of Work/transaction:** related rows (job, run, event, evidence/report) change atomically.
- **State machine:** legal status transitions are explicit and validated.
- **Lease:** time-limited ownership that can recover after a process crash.
- **Fencing token:** unique claim generation prevents an old worker from writing after takeover.
- **Idempotency:** retries of an API request do not create duplicate runs.
- **At-least-once processing:** work may execute more than once; safe operations and fenced commits prevent duplicate authoritative outcomes.
- **Append-only event log:** durable event sequence supports progress history and reconnect.
- **Backoff:** persisted retry time avoids workers sleeping while holding jobs or spinning on failure.

## 14. Configuration

Use typed configuration with validation and documented defaults. Suggested initial settings:

| Setting | Initial value | Notes |
|---|---:|---|
| `JOB_LEASE_SECONDS` | `90` | Must exceed normal heartbeat interval and tolerate brief scheduling delays. |
| `JOB_HEARTBEAT_SECONDS` | `30` | Must be materially shorter than lease duration. |
| `JOB_MAX_ATTEMPTS` | `5` | Can be overridden per job only if there is a clear product need. |
| `JOB_RETRY_BASE_SECONDS` | `5` | Exponential retry base. |
| `JOB_RETRY_MAX_SECONDS` | `300` | Upper bound before jitter. |
| `WORKER_ID` | generated per process | Include hostname/pod plus unique process suffix; do not use as the fencing token. |
| `WORKER_IDLE_SCAN_SECONDS` | `60` | Fallback rescan interval when notifications are missing. |
| `EVENT_STREAM_HEARTBEAT_SECONDS` | `15` | SSE keepalive interval; subject to proxy configuration. |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | `5` | Bounds worker heartbeat, listener, and API database connection attempts. |

Validate `heartbeat < lease`, all durations are positive, retry max is not lower than retry base, and attempt limit is at least one. Store operational values in deployment configuration; do not fork application logic by environment.

## 15. Failure handling and observability

Record structured application logs for:

- claim acquired/rejected, investigation ID, attempt, worker ID (never claim token in ordinary logs);
- lease renewal success/loss and detected expired lease;
- retry scheduled with error code and next eligible time;
- listener connection failure/reconnect and scan result;
- terminal success/failure/cancellation;
- event stream reconnect/cursor and disconnect reason.

Use investigation ID and attempt as correlation fields. Do not log user secrets, bearer tokens, raw telemetry payloads, or full exception details returned by external services. Keep full stack traces only in protected server logs with appropriate retention; user-facing errors remain sanitized.

Useful operational metrics include queue depth by state, oldest eligible job age, job duration, attempt count, expired leases, retry/dead-letter counts, listener reconnects, active event streams, and lease-renewal failures. These metrics describe Phase 2 reliability and do not add telemetry sources to the investigation itself.

## 16. API behavior summary

Phase 2 retains the existing endpoints and adds or upgrades behavior:

| Endpoint | Phase 2 behavior |
|---|---|
| `POST /v1/chat` | Same acceptance contract; run + job + queued event remain atomic and idempotent. |
| `GET /v1/investigations/{id}` | Includes retrying/cancellation state, attempt summary where appropriate, selected immutable window, and revision links. |
| `GET /v1/investigations/{id}/evidence` | Existing evidence behavior, only available evidence shown. |
| `GET /v1/investigations/{id}/events` | Supports durable cursor replay and resumable SSE; define compatibility for current JSON-list clients during rollout. |
| `POST /v1/investigations/{id}/revisions` | Creates a new linked run with a new immutable time window. |
| `POST /v1/investigations/{id}/cancel` | Cancels queued work or requests cancellation of running work. |

Use stable HTTP error responses for invalid window, conflicting idempotency key, missing run, terminal run, and authorization failure. Do not return raw database or MCP exceptions.

## 17. Implementation order within Phase 2

1. **Migration groundwork:** introduce migration ledger and additive schema; verify Phase 1 data survives migration.
2. **State repository:** centralize transitions, job eligibility, claim, lease renewal, retry scheduling, cancellation, and event appends.
3. **Fencing and heartbeat:** update worker processing so no transaction spans MCP calls and only the current token can publish.
4. **Crash recovery/retries:** recover expired leases, classify errors, persist backoff, and retain exhausted jobs.
5. **Listener resilience:** LISTEN-before-scan, drain loop, reconnect, immediate rescan, shutdown handling.
6. **Resumable progress:** durable cursor stream and UI reconnection/replay.
7. **Window revisions and cancellation:** linked immutable run, API and UI state, safe cancellation points.
8. **Operational metrics and hardening:** logs/metrics, bounds, migration tests, and acceptance scenarios.

Each increment should keep the application usable. Until retries are implemented, do not advertise automatic retry. Until event streaming is deployed, retain the current polling response for compatibility. Add capabilities behind coherent API/schema changes rather than leaving a half-wired feature in the UI.

## 18. Acceptance criteria

### Database and concurrency

- Applying Phase 2 migrations to a populated Phase 1 database preserves all runs, jobs, evidence, and event history.
- Two workers cannot simultaneously own the same active claim.
- Different ready investigations can be processed in parallel by different workers.
- Claiming is a short transaction; MCP work does not keep database row locks open.
- Terminal report, evidence, run state, job state, and terminal event commit atomically.

### Lease and crash recovery

- A worker renews during a deliberately slow operation.
- If Worker A stops renewing, its lease expires and another worker can recover the job.
- Worker A's late heartbeat, retry, progress write, or completion using its old token is rejected after Worker B takes over.
- An orderly shutdown leaves work either completed, safely released, or recoverable by lease expiration.

### Retry and terminal failure

- A transient failure schedules a future `available_at` and does not busy-loop.
- The run visibly moves to `retrying` and the event describes the next attempt without leaking internal details.
- A permanent/invalid request failure is not retried.
- Reaching the attempt limit produces a retained dead-letter job and user-facing failed run with a safe diagnostic.

### Notification and listener recovery

- A job arriving while the listener is disconnected is found on reconnect scan.
- Worker listens before its first scan, avoiding the scan/listen race.
- Multiple queued jobs are drained without requiring one notification per job.
- Missing notifications are recovered by the configured fallback scan.

### Events and UI

- A client reconnects with a cursor and receives all later durable events.
- A notification loss does not lose event history.
- Duplicate replay is handled by sequence ID; event order is stable.
- The UI shows queued, running, retrying, cancellation, completion, and failure states clearly.

### Revisions and cancellation

- Revised window creates a linked run and leaves original input, window, evidence, and report unchanged.
- Duplicate revision request with the same idempotency key returns the same run; conflicting input returns `409`.
- Cancellation of queued work is immediate; running work stops at documented safe points.
- A cancelled or stale worker cannot later publish a successful authoritative report.

### Project operation

- API/UI, worker, MCP, and PostgreSQL topology is the same in local, staging, and production deployments; only configuration changes.
- Logs and metrics expose queue health while protecting user data and credentials.
- Phase 1 flows continue to work after the migration and rollout.

## 19. Rollout and compatibility notes

1. Back up the database using the project's normal operational process before applying the migration in a deployed environment.
2. Apply the additive migration before deploying workers that require new columns.
3. Deploy code that understands both existing Phase 1 rows and new Phase 2 states; initialize lease/retry fields safely for existing ready/running jobs.
4. Ensure any existing `running` jobs without a lease are reconciled by a deliberate migration rule (for example, make them immediately eligible for recovery after deployment), and record that action.
5. Deploy the API/UI event-stream compatibility behavior; keep existing JSON polling clients functional during rollout if they are still in use.
6. Observe claim, lease, retry, and event-stream metrics before removing legacy polling behavior.

No destructive reset is part of this phase. Rollback should normally be an application rollback while retaining additive columns/tables; do not drop Phase 2 data as part of an ordinary rollback.

## 20. Implementation decisions

- The initial lease is 90 seconds, with a 30-second heartbeat. The current MCP request timeout is 45 seconds, leaving time for renewal and final persistence. Tune these values only after observing real job durations.
- Automatic retries cover transport/connectivity failures and HTTP `429`/`5xx` responses. Other HTTP status errors and invalid tool/configuration responses are terminal. Retries use persisted exponential backoff with jitter.
- The existing events URL serves JSON for ordinary requests and resumable SSE when `Accept: text/event-stream` is sent. SSE resumes through `Last-Event-ID`.
- Creating a window revision cancels ready/retryable older runs and requests cancellation of running older runs in the same root chain. Terminal runs remain unchanged.
- Phase 2 retains progress events; introduce retention only with a documented cursor-expiration and snapshot-recovery behavior.

