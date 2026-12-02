# OpsPilot database and state diagrams

Follow one question through PostgreSQL. You click **Investigate** and ask **“Why did checkout fail?”** The API saves the question, a worker picks it up, and the browser reads the progress and report.

## The five tables

| Table | What one row means | What to look at first |
|---|---|---|
| `investigation_runs` | One investigation. This is where the API keeps the question and where the worker saves the finished report. | `id`, `question`, `requester`, `status`, the time windows, and `report` |
| `investigation_jobs` | One job for an investigation. The worker uses this row to find work, claim it, and record whether it should retry. | `investigation_id`, `status`, `attempt`, `available_at`, `claimed_by`, and `lease_expires_at` |
| `run_events` | One entry in the progress history, such as “Request saved” or “A worker started this investigation.” | `sequence`, `status`, `event_type`, `stage`, and `message` |
| `run_evidence` | One saved piece of evidence the user can open from the report. | `investigation_id`, `evidence_id`, `source`, the time window, and `payload` |
| `schema_migrations` | One database setup file that has already been applied. The API and worker use this record during startup. | `version` and `applied_at` |

The run's `id` is the `investigation_id` in the job, event, and evidence tables. The same ID lets you follow your question across all four tables. [Initial schema](../migrations/001_phase1.sql) · [Recovery and revision schema](../migrations/002_phase2_recovery.sql)

```mermaid
erDiagram
    investigation_runs ||--|| investigation_jobs : "has one job"
    investigation_runs ||--o{ run_events : "has progress entries"
    investigation_runs ||--o{ run_evidence : "has evidence records"
```

A time-window revision creates a new run with its own job, events, and evidence. Its `parent_investigation_id` points to the run it revises. Its `root_investigation_id` points to the first run in the chain. `schema_migrations` keeps a separate system-wide record. [Revision code](../opspilot/investigations.py#L802)

---

## Table structure

Each row below describes one database column. A **primary key** identifies a row. A **foreign key** points to a row in another table or to another row in the same table. `TIMESTAMPTZ` stores a point in time, and `JSONB` stores structured data such as the report or evidence details.

### `investigation_runs`

One row stores the question, its time windows, and its eventual answer.

| Column | Type | What it stores |
|---|---|---|
| `id` | UUID | The investigation ID shown to the browser. Primary key. |
| `requester` | TEXT | The identity of the person who submitted the question. |
| `idempotency_key` | TEXT | The submission key. Together with `requester`, it lets OpsPilot recognize a retry. |
| `input_fingerprint` | TEXT | A hash of the question and optional explicit time. It lets OpsPilot check whether a retry contains the same input. |
| `question` | TEXT | The question the user typed. |
| `received_at` | TIMESTAMPTZ | When the API received the question. |
| `anchor_at` | TIMESTAMPTZ | The time chosen as the starting point for calculating the windows. |
| `anchor_source` | TEXT | Where that time came from: the time picker, the question, or the request arrival time. |
| `requested_start` | TIMESTAMPTZ | The planned start of the incident period. |
| `requested_end` | TIMESTAMPTZ | The planned end of the incident period before applying the data cutoff. |
| `incident_start` | TIMESTAMPTZ | The start of the period the worker checks for the problem. |
| `incident_end` | TIMESTAMPTZ | The end of the period the worker can check after applying the data cutoff. |
| `baseline_start` | TIMESTAMPTZ | The start of the earlier period the worker uses for comparison. |
| `baseline_end` | TIMESTAMPTZ | The end of that earlier period, which is also when the incident period starts. |
| `ingestion_lag_seconds` | INTEGER | How many seconds OpsPilot allows for fresh data to arrive. |
| `status` | TEXT | The overall run state, such as `queued`, `running`, or `completed`. |
| `report` | JSONB | The saved report or failure details. It can be empty while the job runs. |
| `created_at` | TIMESTAMPTZ | When PostgreSQL created the row. |
| `parent_investigation_id` | UUID | The run this revision was made from. Empty on the original run. |
| `root_investigation_id` | UUID | The first run in the revision chain. The original run points to itself. |
| `revision` | INTEGER | The run's number in its revision chain, starting at 1. |
| `cancel_requested_at` | TIMESTAMPTZ | When cancellation was requested for an active run, when recorded. |

### `investigation_jobs`

One row tells the worker when to start, who owns the claim, and whether it can try again.

| Column | Type | What it stores |
|---|---|---|
| `investigation_id` | UUID | The run this job belongs to. Both the primary key and a foreign key to `investigation_runs.id`. |
| `status` | TEXT | The worker's job state, such as `ready`, `running`, or `retryable`. |
| `enqueued_at` | TIMESTAMPTZ | When the job entered the queue. |
| `claimed_at` | TIMESTAMPTZ | When a worker last claimed the job. |
| `attempt` | INTEGER | How many times the job has been claimed. Starts at 0. |
| `max_attempts` | INTEGER | The maximum number of attempts allowed. |
| `available_at` | TIMESTAMPTZ | The earliest time a waiting job can be picked up. A retry can move this time forward. |
| `claimed_by` | TEXT | The ID of the worker that holds the current claim. |
| `claim_token` | UUID | The ID for this particular claim. The worker presents it when publishing a result. |
| `lease_expires_at` | TIMESTAMPTZ | When the current worker's claim expires unless renewed. |
| `heartbeat_at` | TIMESTAMPTZ | When the worker last confirmed it was still processing the job. |
| `last_error_code` | TEXT | A short code for the last recorded worker error. |
| `last_error_summary` | TEXT | A short description of that error. |
| `cancel_requested_at` | TIMESTAMPTZ | When an active job was asked to stop, when recorded. |
| `finished_at` | TIMESTAMPTZ | When the job completed, failed permanently, or was cancelled. |
| `planning_deadline` | TIMESTAMPTZ | The cutoff for reserving more tool or model calls. |
| `tool_calls` | SMALLINT | How many MCP calls were reserved for this job. |
| `model_calls` | SMALLINT | How many calls to the optional model were reserved. |
| `model_input_tokens` | BIGINT | Total input tokens reported by the optional model. |
| `model_output_tokens` | BIGINT | Total output tokens reported by the optional model. |
| `model_usage_responses` | INTEGER | How many model responses reported token counts. |
| `model_priced_responses` | INTEGER | How many of those responses had an estimated cost. |
| `model_cost_usd` | NUMERIC | The total estimated model cost in US dollars when pricing is configured. |

The optional model counters start at zero. [Call budget columns](../migrations/003_phase5_budget.sql) · [Model usage columns](../migrations/004_model_usage.sql)

### `run_events`

One row records one moment in the run's history.

| Column | Type | What it stores |
|---|---|---|
| `sequence` | BIGINT | A number PostgreSQL generates for the event. Primary key. The browser uses it to read newer events in order. |
| `investigation_id` | UUID | The run this event belongs to. |
| `status` | TEXT | The run's state when the event was written. |
| `recorded_at` | TIMESTAMPTZ | When the event was recorded. |
| `event_type` | TEXT | What happened, such as `claimed` or `retry_scheduled`. |
| `stage` | TEXT | The step involved, such as `claim` or `metrics`, when applicable. |
| `message` | TEXT | A short message the browser can show, such as “Request saved.” |
| `attempt` | INTEGER | Which worker attempt the event belongs to, when applicable. |
| `metadata` | JSONB | Extra details, such as the retry delay or the replacement run ID. |

### `run_evidence`

One row stores one record that the report can link to. The primary key is the pair `(investigation_id, evidence_id)`, so the same evidence ID can appear in two different runs.

| Column | Type | What it stores |
|---|---|---|
| `investigation_id` | UUID | The run this evidence belongs to. |
| `evidence_id` | TEXT | The ID the report uses to link to this record. |
| `source` | TEXT | Where the evidence came from, such as Prometheus or Jaeger. |
| `service` | TEXT | The service the evidence is about, such as checkout. |
| `intent` | TEXT | What the evidence was collected for, such as request error rate. |
| `window_start` | TIMESTAMPTZ | The beginning of the period this record covers. |
| `window_end` | TIMESTAMPTZ | The end of that period. |
| `collected_at` | TIMESTAMPTZ | When the record was collected. |
| `payload` | JSONB | The evidence details, such as the measured error rate and its units. |

### `schema_migrations`

One row records one database setup file that OpsPilot already applied.

| Column | Type | What it stores |
|---|---|---|
| `version` | TEXT | The migration file name, such as `001_phase1.sql`. Primary key. |
| `applied_at` | TIMESTAMPTZ | When PostgreSQL recorded the migration as applied. |

---

## What happens when the worker picks up a job?

| Moment | Run status (`investigation_runs.status`) | Job status (`investigation_jobs.status`) | New event (`run_events.event_type`) |
|---|---|---|---|
| You click **Investigate** | `queued` | `ready` | `queued` · “Request saved” |
| The worker takes the job | `running` | `running` | `claimed` · “A worker started this investigation.” |
| The worker starts checking metrics | `running` | `running` | `stage` · stage name `metrics` |
| The report is saved | `completed` | `completed` | `completed` · “Investigation report is ready.” |

The first three rows written at submission are the run, the job, and the first event. They are saved in one database transaction. At pickup the worker updates the existing run and job, increases `attempt` from 0 to 1, and **adds** a claim event. The earlier “Request saved” event stays in the history. [Submission](../opspilot/investigations.py#L80) · [Worker claim](../opspilot/investigations.py#L319) · [Report publication](../opspilot/investigations.py#L550)

### How PostgreSQL wakes up the worker

After saving a new job, the API runs this line inside the database transaction.

```python
conn.execute("SELECT pg_notify('opspilot_jobs', %s)", (str(run_id),))
```

| Part | What it does |
|---|---|
| `conn.execute(...)` | Sends a SQL command through the current PostgreSQL connection. |
| `SELECT pg_notify(...)` | Calls a PostgreSQL function that sends a short notification to listeners. |
| `'opspilot_jobs'` | The channel name. The worker subscribes to this same name with `LISTEN opspilot_jobs`. |
| `%s` | A placeholder. Psycopg binds the supplied value as a SQL parameter. |
| `(str(run_id),)` | A one-item Python tuple. The comma makes it a tuple. Its item is the investigation ID converted to text, which becomes the notification message. |

1. **The API saves the job.** It inserts a `ready` row into `investigation_jobs` and calls `pg_notify`. PostgreSQL delivers the notification after the transaction commits, so the job is visible when the worker checks. If the transaction rolls back, the notification is discarded.
2. **An idle worker wakes up.** The worker subscribes with `LISTEN opspilot_jobs`. When `_wait_for_work()` receives a notification, it returns so the worker can scan again.
3. **The worker picks an eligible job.** It calls `process_one()`, which uses `claim_next()` to select a job from the table. The worker treats the notification as a signal to check for work. It chooses the job using the queue rules, so it may claim a different job from the one named in the message.

For example, imagine you just created investigation **A**. The notification carries **A**'s ID, but if an older job **B** is already eligible, the worker can pick **B** first. The job table holds the saved work, so a worker that was offline can still find **A** when it starts and scans. An idle worker also scans again on a timer. The default idle scan interval is 60 seconds. [Send the notification](../opspilot/investigations.py#L120) · [Listen and scan](../opspilot/apps/worker/main.py#L319) · [Choose an eligible job](../opspilot/investigations.py#L319)

---

## Job state diagram

Follow the arrows from `ready`. Each box is a value you can find in `investigation_jobs.status`.

```mermaid
stateDiagram-v2
    [*] --> ready: Request saved
    ready --> running: Worker claims the job
    running --> completed: Worker publishes the report
    running --> retryable: Temporary failure with attempts left
    retryable --> running: Retry time arrives and worker claims the job
    running --> running: Lease expires and another claim is allowed
    running --> dead_letter: Permanent failure or attempts exhausted
    ready --> cancelled: Cancel before pickup
    retryable --> cancelled: Cancel while waiting for retry
    running --> cancel_requested: Cancellation requested
    cancel_requested --> cancelled: Worker stops or lease expires
    completed --> [*]
    dead_letter --> [*]
    cancelled --> [*]
```

| Job status | What it means |
|---|---|
| `ready` | A new job is waiting to be picked up. |
| `running` | A worker has claimed the job. A **lease** gives it a limited time to work. While the job runs, the worker renews the lease. If it expires and attempts remain, a worker can claim the job again. |
| `retryable` | A temporary failure stopped the attempt. `available_at` says when another attempt can start. |
| `cancel_requested` | A running job has been asked to stop. The worker can stop at a safe point, or the job can be marked cancelled after its lease expires. |
| `completed` | The worker saved the report and finished the job. |
| `dead_letter` | The job stopped after a permanent failure or after it ran out of attempts. |
| `cancelled` | Work has stopped or was cancelled while waiting. |

Each claim has a new `claim_token`. The worker must present the current token when it saves the report. This keeps an old worker from publishing after another worker has taken over. [Claim and lease recovery](../opspilot/investigations.py#L248) · [Publish a report](../opspilot/investigations.py#L550) · [Retry or fail](../opspilot/investigations.py#L635) · [Cancel](../opspilot/investigations.py#L749)


### Why a claim token changes

The **lease** says how long a worker's claim is valid. The **claim token** identifies that specific claim. The investigation ID stays the same when a worker takes over.

| Time | What happens | Token in `investigation_jobs.claim_token` |
|---|---|---|
| 10:00:00 | Worker 1 claims the job with a 90-second lease. | `token-1` |
| 10:01:30 | Worker 1 has stopped renewing the lease, so it expires. | `token-1` |
| 10:01:35 | Worker 2 claims the job after the lease expires. The attempt number increases. | `token-2` |
| 10:01:40 | Worker 1 resumes and tries to save its report using `token-1`. | `token-2` |

When Worker 1 calls `store.complete(...)`, the function reads the job row and tries to match the two tokens.

```python
if not job or job[1] != token or job[2] is None:
    raise LostClaim
```

Here, `job[1]` is **`token-2`**, the current token in PostgreSQL. The `token` argument is **`token-1`**, the token Worker 1 got when it claimed the job. The mismatch raises `LostClaim` before the report is written. Worker 2 can publish while its claim is current, its lease is active, and the job has not been cancelled. [Claim code](../opspilot/investigations.py#L333) · [Report save checks](../opspilot/investigations.py#L550)

---

## Investigation state diagram

These are the values in `investigation_runs.status`. This is the overall state the API returns to the browser.

```mermaid
stateDiagram-v2
    [*] --> queued: Request or revision saved
    queued --> running: Worker claims the job
    running --> completed: Report saved
    running --> retrying: Retry scheduled
    retrying --> running: Worker starts another attempt
    running --> running: Worker reclaims an expired lease
    running --> failed: Job moves to dead_letter
    queued --> cancelled: Cancel before pickup
    retrying --> cancelled: Cancel while waiting
    running --> cancel_requested: Cancellation requested
    cancel_requested --> cancelled: Worker stops or lease expires
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

Three names are different across the two tables. A job that is `ready` belongs to a `queued` run. A `retryable` job belongs to a `retrying` run. A `dead_letter` job belongs to a `failed` run. The other four status names are shared. [Status constraints](../migrations/002_phase2_recovery.sql)

---

## How to read `run_events`

An event is a history entry. Its **`status`** tells you the run's state at that moment. Its **`event_type`** tells you what happened. For example, a `claimed` event and a `stage` event can both have status `running`.

| `event_type` | `status` on the event | When it appears |
|---|---|---|
| `queued` | `queued` | A new investigation or revision is saved. |
| `claimed` | `running` | A worker starts a new job or a scheduled retry. |
| `recovered` | `running` | A worker takes over a job whose lease expired. |
| `stage` | `running` | The worker reports a step such as `plan`, `metrics`, `traces`, `logs`, or `report`. |
| `retry_scheduled` | `retrying` | A temporary failure schedules another attempt. |
| `cancel_requested` | `cancel_requested` | A running job is asked to stop. |
| `cancelled` | `cancelled` | A waiting job is cancelled or a running job finishes cancelling. |
| `completed` | `completed` | The report has been saved. |
| `failed` | `failed` | The worker cannot continue the investigation. |
| `status` | Varies | Older events can have this default type from the schema migration. |

The browser reads the history in `sequence` order. If it reconnects, it can pass its last event ID and get the newer entries. [Event insert and query](../opspilot/investigations.py) · [Events API](../opspilot/apps/api/main.py#L156)

### Follow one live job in the debugger

1. In the API, pause inside `store.accept()` after it inserts the run. Look at `run_id`. This is the ID used in the job and event rows. [Submission code](../opspilot/investigations.py#L80)
2. In the worker, pause at `attempt = job["attempt"] + 1` inside `claim_next()`. Read `job["status"]` to see the value **before** the worker's update. Then step over the update to see where the database sets it to `running`. [Claim code](../opspilot/investigations.py#L333)
3. Step over the call to `_append_event()`. For a new job, the event is `claimed`. After the transaction finishes, PostgreSQL has one updated job row and two history entries for the run. [Claim event](../opspilot/investigations.py#L348)
