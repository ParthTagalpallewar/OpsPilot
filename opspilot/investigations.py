"""PostgreSQL repository for durable investigation and worker state.

Database transactions are deliberately kept inside this repository. Callers
perform slow MCP/network work only after a claim transaction has committed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from opspilot.config import JobSettings
from opspilot.evidence.redaction import redact_excerpt
from opspilot.time_window import ResolvedWindow

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
MIGRATION_LOCK_ID = 530411699


class InvestigationStore:
    """Owns PostgreSQL transactions and legal investigation state changes."""

    def __init__(
        self,
        dsn: str,
        migration_path: Path | None = None,
        *,
        settings: JobSettings | None = None,
    ):
        if not dsn.startswith(("postgres://", "postgresql://")):
            raise ValueError("OpsPilot requires PostgreSQL via OPSPILOT_DATABASE_DSN")
        self.dsn = dsn
        self.settings = (settings or JobSettings.from_env()).validate()
        # migration_path remains accepted for compatibility with local callers.
        self.migration_path = migration_path

    def _connect(self, *, row_factory=None, autocommit: bool = False):
        options = {
            "connect_timeout": self.settings.database_connect_timeout_seconds,
            "autocommit": autocommit,
        }
        if row_factory is not None:
            options["row_factory"] = row_factory
        return psycopg.connect(self.dsn, **options)

    def migrate(self) -> None:
        """Bring an existing database up to date by applying missing SQL files.

        Store each successful file name in schema_migrations. Run the file and
        record its name in the same transaction so they succeed or roll back
        together.
        """
        # Run numbered files in order so later changes can build on earlier ones.
        files = sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql"))
        if self.migration_path is not None:
            # A caller can supply one SQL file in place of the usual list.
            files = [self.migration_path]
        # Create the history table first so a fresh database has somewhere to
        # record its completed migrations.
        with self._connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )"""
            )
        for path in files:
            # Give each migration its own transaction.
            with self._connect() as conn:
                # Wait for any API or worker holding the shared migration lock.
                # PostgreSQL releases this lock when the transaction ends.
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
                # Check after taking the lock in case another process applied
                # this file while we were waiting. SELECT 1 checks for a row.
                applied = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version=%s", (path.name,)
                ).fetchone()
                if applied:
                    continue
                # Execute the SQL file, then record its name only if it succeeds.
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT INTO schema_migrations(version) VALUES (%s)",
                    (path.name,),
                )

    def accept(
        self,
        requester: str,
        key: str,
        question: str,
        received_at: datetime,
        window: ResolvedWindow,
        explicit_time: str | None,
    ) -> tuple[dict, bool]:
        normalized = json.dumps(
            {"question": question.strip(), "explicit_time": explicit_time},
            sort_keys=True,
        )
        fingerprint = hashlib.sha256(normalized.encode()).hexdigest()
        run_id = uuid4()
        with self._connect(row_factory=dict_row) as conn:
            row = conn.execute(
                """INSERT INTO investigation_runs
                (id, requester, idempotency_key, input_fingerprint, question,
                 received_at, anchor_at, anchor_source, requested_start, requested_end,
                 incident_start, incident_end, baseline_start, baseline_end,
                 ingestion_lag_seconds, status, root_investigation_id, revision)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s,1)
                ON CONFLICT (requester,idempotency_key) DO NOTHING RETURNING *""",
                self._run_values(
                    run_id,
                    requester,
                    key,
                    fingerprint,
                    question,
                    received_at,
                    window,
                    explicit_time,
                ),
            ).fetchone()
            created = row is not None
            if created:
                self._insert_job_event(
                    conn, run_id, "queued", "queued", "Request saved"
                )
                conn.execute("SELECT pg_notify('opspilot_jobs', %s)", (str(run_id),))
            else:
                row = conn.execute(
                    """SELECT * FROM investigation_runs
                    WHERE requester=%s AND idempotency_key=%s""",
                    (requester, key),
                ).fetchone()
                if row["input_fingerprint"] != fingerprint:
                    raise IdempotencyConflict
            return self._public(row), created

    @staticmethod
    def _run_values(
        run_id: UUID,
        requester: str,
        key: str,
        fingerprint: str,
        question: str,
        received_at: datetime,
        window: ResolvedWindow,
        explicit_time: str | None,
    ) -> tuple:
        del explicit_time  # included in fingerprint; not duplicated in the schema
        return (
            run_id,
            requester,
            key,
            fingerprint,
            question.strip(),
            received_at,
            window.anchor_at,
            window.anchor_source,
            window.requested_start,
            window.requested_end,
            window.incident_start,
            window.incident_end,
            window.baseline_start,
            window.baseline_end,
            window.ingestion_lag_seconds,
            run_id,
        )

    def _insert_job_event(
        self,
        conn,
        run_id: UUID,
        status: str,
        event_type: str,
        message: str,
        *,
        stage: str | None = None,
        attempt: int | None = None,
        metadata: dict | None = None,
    ) -> None:
        conn.execute(
            """INSERT INTO investigation_jobs(investigation_id,status,max_attempts)
            VALUES (%s,'ready',%s)""",
            (run_id, self.settings.max_attempts),
        )
        self._append_event(
            conn, run_id, status, event_type, message, stage, attempt, metadata
        )

    @staticmethod
    def _append_event(
        conn,
        run_id: UUID | str,
        status: str,
        event_type: str,
        message: str,
        stage: str | None = None,
        attempt: int | None = None,
        metadata: dict | None = None,
    ) -> None:
        conn.execute(
            """INSERT INTO run_events
            (investigation_id,status,event_type,stage,message,attempt,metadata)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                run_id,
                status,
                event_type,
                stage,
                message[:500],
                attempt,
                Jsonb(metadata or {}),
            ),
        )
        conn.execute("SELECT pg_notify('opspilot_run_events', %s)", (str(run_id),))

    @staticmethod
    def _public(row: dict) -> dict:
        """Prepare an investigation row for the API response.

        Copy the fields the API can expose, rename id to investigation_id,
        redact the question in both the row and the report, and convert
        top-level timestamps and UUIDs to strings for JSON.
        """
        fields = (
            "id",
            "question",
            "status",
            "report",
            "anchor_source",
            "anchor_at",
            "requested_start",
            "requested_end",
            "incident_start",
            "incident_end",
            "baseline_start",
            "baseline_end",
            "ingestion_lag_seconds",
            "received_at",
            "parent_investigation_id",
            "root_investigation_id",
            "revision",
        )
        result = {key: row[key] for key in fields if key in row}
        result["investigation_id"] = str(result.pop("id"))
        if isinstance(result.get("question"), str):
            result["question"] = redact_excerpt(result["question"])
        report = result.get("report")
        if isinstance(report, dict) and isinstance(report.get("question"), str):
            result["report"] = {
                **report,
                "question": redact_excerpt(report["question"]),
            }
        for key, value in list(result.items()):
            if hasattr(value, "isoformat"):
                result[key] = value.isoformat()
            elif isinstance(value, UUID):
                result[key] = str(value)
        return result

    def claim_next(self, worker_id: str, lease_seconds: int = 90) -> dict | None:
        """Claim one eligible or expired job and return its fencing token."""
        with self._connect(row_factory=dict_row) as conn:
            cancelled = conn.execute(
                """WITH expired AS (
                    SELECT investigation_id FROM investigation_jobs
                    WHERE status='cancel_requested' AND lease_expires_at <= now()
                    ORDER BY lease_expires_at LIMIT 50 FOR UPDATE SKIP LOCKED
                )
                UPDATE investigation_jobs j SET status='cancelled',finished_at=now(),
                    claim_token=NULL,claimed_by=NULL,lease_expires_at=NULL,heartbeat_at=NULL
                FROM expired e WHERE j.investigation_id=e.investigation_id
                RETURNING j.investigation_id,j.attempt"""
            ).fetchall()
            for item in cancelled:
                conn.execute(
                    "UPDATE investigation_runs SET status='cancelled' WHERE id=%s",
                    (item["investigation_id"],),
                )
                self._append_event(
                    conn,
                    item["investigation_id"],
                    "cancelled",
                    "cancelled",
                    "Cancelled worker lease expired.",
                    "cancel",
                    item["attempt"],
                )
            exhausted = conn.execute(
                """WITH expired AS (
                    SELECT investigation_id FROM investigation_jobs
                    WHERE status='running' AND lease_expires_at <= now()
                      AND attempt >= max_attempts
                    ORDER BY lease_expires_at LIMIT 50 FOR UPDATE SKIP LOCKED
                )
                UPDATE investigation_jobs j
                SET status='dead_letter', finished_at=now(), claim_token=NULL,
                    claimed_by=NULL, lease_expires_at=NULL, heartbeat_at=NULL,
                    last_error_code='lease_expired',
                    last_error_summary='Worker lease expired after the final attempt.'
                FROM expired e WHERE j.investigation_id=e.investigation_id
                RETURNING j.investigation_id,j.attempt"""
            ).fetchall()
            for item in exhausted:
                conn.execute(
                    """UPDATE investigation_runs
                    SET status='failed', report=%s WHERE id=%s""",
                    (
                        Jsonb(
                            {
                                "outcome": "failed",
                                "message": (
                                    "Investigation stopped after repeated worker "
                                    "interruptions."
                                ),
                            }
                        ),
                        item["investigation_id"],
                    ),
                )
                self._append_event(
                    conn,
                    item["investigation_id"],
                    "failed",
                    "failed",
                    "Worker lease expired after the final attempt.",
                    "worker",
                    item["attempt"],
                    {"error_code": "lease_expired"},
                )

            # Lock the selected row until commit. Skip rows another transaction
            # already holds so workers can claim different jobs concurrently.
            job = conn.execute(
                """SELECT * FROM investigation_jobs
                WHERE (status IN ('ready','retryable') AND available_at <= now())
                   OR (status='running' AND lease_expires_at <= now()
                       AND attempt < max_attempts)
                ORDER BY available_at, enqueued_at, investigation_id
                LIMIT 1 FOR UPDATE SKIP LOCKED"""
            ).fetchone()
            if not job:
                return None
            run = conn.execute(
                "SELECT * FROM investigation_runs WHERE id=%s FOR UPDATE",
                (job["investigation_id"],),
            ).fetchone()
            token = uuid4()
            attempt = job["attempt"] + 1
            recovered = job["status"] == "running"
            conn.execute(
                """UPDATE investigation_jobs SET status='running', attempt=%s,
                    claimed_at=now(), heartbeat_at=now(),
                    lease_expires_at=now() + (%s * interval '1 second'),
                    claimed_by=%s, claim_token=%s, cancel_requested_at=NULL
                WHERE investigation_id=%s""",
                (attempt, lease_seconds, worker_id, token, job["investigation_id"]),
            )
            conn.execute(
                "UPDATE investigation_runs SET status='running' WHERE id=%s",
                (job["investigation_id"],),
            )
            self._append_event(
                conn,
                job["investigation_id"],
                "running",
                "recovered" if recovered else "claimed",
                "A worker resumed this investigation."
                if recovered
                else "A worker started this investigation.",
                "claim",
                attempt,
            )
            run.update(
                {
                    "claim_token": token,
                    "attempt": attempt,
                    "worker_id": worker_id,
                    "tool_calls": job["tool_calls"],
                    "model_calls": job["model_calls"],
                }
            )
            return run

    def ready_queue_snapshot(self) -> tuple[int, float]:
        """Return the eligible job count and longest eligible wait in seconds."""
        with self._connect() as conn:
            depth, oldest = conn.execute(
                """SELECT count(*),
                          COALESCE(EXTRACT(EPOCH FROM now()-min(available_at)), 0)
                   FROM investigation_jobs
                   WHERE status IN ('ready','retryable') AND available_at <= now()"""
            ).fetchone()
            return depth, float(oldest)

    def seconds_until_work(self, fallback_seconds: int = 60) -> float:
        """Bound idle waits by the next persisted retry or lease deadline."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT EXTRACT(EPOCH FROM (MIN(wake_at) - now()))
                FROM (
                    SELECT available_at AS wake_at FROM investigation_jobs
                    WHERE status IN ('ready','retryable')
                    UNION ALL
                    SELECT lease_expires_at AS wake_at FROM investigation_jobs
                    WHERE status IN ('running','cancel_requested')
                ) deadlines"""
            ).fetchone()
            if not row or row[0] is None:
                return float(fallback_seconds)
            return max(0.05, min(float(fallback_seconds), float(row[0])))

    def heartbeat(self, run_id: UUID | str, token: UUID, lease_seconds: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """UPDATE investigation_jobs
                SET heartbeat_at=now(),
                    lease_expires_at=now() + (%s * interval '1 second')
                WHERE investigation_id=%s AND status IN ('running','cancel_requested')
                  AND claim_token=%s AND lease_expires_at > now()
                RETURNING investigation_id""",
                (lease_seconds, run_id, token),
            ).fetchone()
            return row is not None

    def is_cancel_requested(self, run_id: UUID | str, token: UUID) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT cancel_requested_at IS NOT NULL OR status='cancel_requested'
                FROM investigation_jobs
                WHERE investigation_id=%s AND claim_token=%s
                  AND lease_expires_at > now()""",
                (run_id, token),
            ).fetchone()
            return row is None or row[0]

    def cancel_claim(self, run_id: UUID | str, token: UUID) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """UPDATE investigation_jobs SET status='cancelled',finished_at=now(),
                    claim_token=NULL,claimed_by=NULL,lease_expires_at=NULL,heartbeat_at=NULL
                WHERE investigation_id=%s AND claim_token=%s
                    AND status IN ('running','cancel_requested')
                    AND lease_expires_at > now()
                    AND (status='cancel_requested' OR cancel_requested_at IS NOT NULL)
                RETURNING attempt""",
                (run_id, token),
            ).fetchone()
            if not row:
                return False
            conn.execute(
                "UPDATE investigation_runs SET status='cancelled' WHERE id=%s",
                (run_id,),
            )
            self._append_event(
                conn,
                run_id,
                "cancelled",
                "cancelled",
                "Investigation cancelled at a safe processing point.",
                "cancel",
                row[0],
            )
            return True

    def record_progress(
        self, run_id: UUID | str, token: UUID, stage: str, message: str
    ) -> bool:
        with self._connect() as conn:
            valid = conn.execute(
                """SELECT attempt FROM investigation_jobs WHERE investigation_id=%s
                AND status='running' AND claim_token=%s AND lease_expires_at > now()
                AND cancel_requested_at IS NULL""",
                (run_id, token),
            ).fetchone()
            if not valid:
                return False
            self._append_event(
                conn, run_id, "running", "stage", message, stage, valid[0]
            )
            return True

    def reserve_call(
        self, run_id: UUID | str, token: UUID, kind: str
    ) -> tuple[float, int, int] | None:
        """Commit a call slot before I/O, using the current claim and database clock."""
        if kind not in {"tool", "model"}:
            raise ValueError("Unknown call budget")
        tool, model = int(kind == "tool"), int(kind == "model")
        with self._connect() as conn:
            row = conn.execute(
                """UPDATE investigation_jobs
                   SET tool_calls=tool_calls+%s, model_calls=model_calls+%s,
                       planning_deadline=COALESCE(
                           planning_deadline, statement_timestamp()+interval '180s')
                   WHERE investigation_id=%s AND status='running' AND claim_token=%s
                       AND lease_expires_at > statement_timestamp()
                       AND cancel_requested_at IS NULL
                       AND (planning_deadline IS NULL
                            OR planning_deadline > statement_timestamp())
                       AND tool_calls+%s <= 12 AND model_calls+%s <= 3
                   RETURNING EXTRACT(EPOCH FROM
                       planning_deadline-statement_timestamp()),
                       tool_calls, model_calls""",
                (tool, model, run_id, token, tool, model),
            ).fetchone()
            if row is not None:
                return float(row[0]), row[1], row[2]
            active = conn.execute(
                """SELECT 1 FROM investigation_jobs
                   WHERE investigation_id=%s AND status='running' AND claim_token=%s
                      AND lease_expires_at > statement_timestamp()
                      AND cancel_requested_at IS NULL""",
                (run_id, token),
            ).fetchone()
            if not active:
                raise LostClaim
            return None

    def record_model_usage(
        self,
        run_id: UUID,
        token: UUID,
        input_tokens: int,
        output_tokens: int,
        cost: Decimal | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE investigation_jobs
                   SET model_input_tokens=model_input_tokens+%s,
                       model_output_tokens=model_output_tokens+%s,
                       model_usage_responses=model_usage_responses+1,
                       model_priced_responses=model_priced_responses+%s,
                       model_cost_usd=model_cost_usd+%s
                   WHERE investigation_id=%s AND claim_token=%s
                     AND lease_expires_at > statement_timestamp()
                     AND status IN ('running', 'cancel_requested')""",
                (
                    input_tokens,
                    output_tokens,
                    int(cost is not None),
                    cost or 0,
                    run_id,
                    token,
                ),
            )

    def model_usage(self, run_id: UUID) -> dict:
        with self._connect() as conn:
            calls, inputs, outputs, usage, priced, cost = conn.execute(
                """SELECT model_calls, model_input_tokens, model_output_tokens,
                          model_usage_responses, model_priced_responses, model_cost_usd
                   FROM investigation_jobs WHERE investigation_id=%s""",
                (run_id,),
            ).fetchone()
        return {
            "input_tokens": inputs,
            "output_tokens": outputs,
            "reported_calls": usage,
            "reserved_calls": calls,
            "estimated_cost_usd": str(cost) if priced or not calls else None,
            "cost_complete": priced == calls,
        }

    def complete(
        self, run_id: UUID | str, token: UUID, report: dict, evidence: list[dict]
    ) -> bool:
        """Atomically publish the report only if this worker still owns the job."""
        with self._connect() as conn:
            job = conn.execute(
                """SELECT status,claim_token,lease_expires_at,
                    cancel_requested_at,attempt
                FROM investigation_jobs WHERE investigation_id=%s FOR UPDATE""",
                (run_id,),
            ).fetchone()
            if not job or job[1] != token or job[2] is None:
                raise LostClaim
            if job[3] is not None or job[0] == "cancel_requested":
                conn.execute(
                    """UPDATE investigation_jobs
                    SET status='cancelled',finished_at=now(),
                        claim_token=NULL,claimed_by=NULL,lease_expires_at=NULL,heartbeat_at=NULL
                    WHERE investigation_id=%s""",
                    (run_id,),
                )
                conn.execute(
                    "UPDATE investigation_runs SET status='cancelled' WHERE id=%s",
                    (run_id,),
                )
                self._append_event(
                    conn,
                    run_id,
                    "cancelled",
                    "cancelled",
                    "Investigation cancelled before report publication.",
                    "cancel",
                    job[4],
                )
                return False
            valid = conn.execute(
                """SELECT 1 FROM investigation_jobs WHERE investigation_id=%s
                AND status='running' AND claim_token=%s AND lease_expires_at > now()""",
                (run_id, token),
            ).fetchone()
            if not valid:
                raise LostClaim
            for record in evidence:
                conn.execute(
                    """INSERT INTO run_evidence
                    (investigation_id,evidence_id,source,service,intent,window_start,
                     window_end,collected_at,payload)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (investigation_id,evidence_id) DO UPDATE
                    SET payload=EXCLUDED.payload""",
                    (
                        run_id,
                        record["id"],
                        record["source"],
                        record["service"],
                        record["intent"],
                        record["window_start"],
                        record["window_end"],
                        record["collected_at"],
                        Jsonb(record),
                    ),
                )
            conn.execute(
                """UPDATE investigation_runs SET status='completed',report=%s
                WHERE id=%s""",
                (Jsonb(report), run_id),
            )
            conn.execute(
                """UPDATE investigation_jobs SET status='completed',finished_at=now(),
                    claim_token=NULL,claimed_by=NULL,lease_expires_at=NULL,
                    heartbeat_at=NULL,last_error_code=NULL,last_error_summary=NULL
                WHERE investigation_id=%s""",
                (run_id,),
            )
            self._append_event(
                conn,
                run_id,
                "completed",
                "completed",
                "Investigation report is ready.",
                "report",
                job[4],
            )
            return True

    def fail(
        self,
        run_id: UUID | str,
        token: UUID,
        reason: str,
        *,
        error_code: str = "processing_error",
        retryable: bool = False,
    ) -> str:
        """Schedule a persisted retry or finish in the inspectable dead-letter state."""
        with self._connect(row_factory=dict_row) as conn:
            job = conn.execute(
                """SELECT * FROM investigation_jobs
                WHERE investigation_id=%s FOR UPDATE""",
                (run_id,),
            ).fetchone()
            valid_claim = conn.execute(
                """SELECT 1 FROM investigation_jobs WHERE investigation_id=%s
                AND status IN ('running','cancel_requested') AND claim_token=%s
                AND lease_expires_at > now()""",
                (run_id, token),
            ).fetchone()
            if not job or not valid_claim:
                raise LostClaim
            if job["cancel_requested_at"] is not None:
                state = "cancelled"
                conn.execute(
                    """UPDATE investigation_jobs
                    SET status='cancelled',finished_at=now(),
                        claim_token=NULL,claimed_by=NULL,lease_expires_at=NULL,heartbeat_at=NULL
                    WHERE investigation_id=%s""",
                    (run_id,),
                )
                conn.execute(
                    "UPDATE investigation_runs SET status='cancelled' WHERE id=%s",
                    (run_id,),
                )
                self._append_event(
                    conn,
                    run_id,
                    state,
                    state,
                    "Investigation cancelled.",
                    "cancel",
                    job["attempt"],
                )
                return state
            if retryable and job["attempt"] < job["max_attempts"]:
                base = min(
                    self.settings.retry_max_seconds,
                    self.settings.retry_base_seconds
                    * (2 ** max(0, job["attempt"] - 1)),
                )
                from random import uniform

                delay = base * uniform(0.8, 1.2)
                conn.execute(
                    """UPDATE investigation_jobs SET status='retryable',
                        available_at=now() + (%s * interval '1 second'),
                        last_error_code=%s,last_error_summary=%s,
                        claim_token=NULL,claimed_by=NULL,lease_expires_at=NULL,
                        heartbeat_at=NULL
                    WHERE investigation_id=%s""",
                    (delay, error_code[:100], reason[:500], run_id),
                )
                conn.execute(
                    "UPDATE investigation_runs SET status='retrying' WHERE id=%s",
                    (run_id,),
                )
                self._append_event(
                    conn,
                    run_id,
                    "retrying",
                    "retry_scheduled",
                    reason,
                    "retry_wait",
                    job["attempt"],
                    {"error_code": error_code, "delay_seconds": round(delay, 2)},
                )
                conn.execute("SELECT pg_notify('opspilot_jobs', %s)", (str(run_id),))
                return "retrying"
            state = "dead_letter"
            conn.execute(
                """UPDATE investigation_jobs SET status=%s,finished_at=now(),
                    last_error_code=%s,last_error_summary=%s,
                    claim_token=NULL,claimed_by=NULL,lease_expires_at=NULL,heartbeat_at=NULL
                WHERE investigation_id=%s""",
                (state, error_code[:100], reason[:500], run_id),
            )
            conn.execute(
                "UPDATE investigation_runs SET status='failed',report=%s WHERE id=%s",
                (
                    Jsonb(
                        {
                            "outcome": "failed",
                            "message": reason[:500],
                            "error_code": error_code[:100],
                        }
                    ),
                    run_id,
                ),
            )
            self._append_event(
                conn,
                run_id,
                "failed",
                "failed",
                reason,
                "worker",
                job["attempt"],
                {"error_code": error_code},
            )
            return state

    def request_cancel(self, run_id: str, requester: str) -> dict | None:
        with self._connect(row_factory=dict_row) as conn:
            identity = conn.execute(
                "SELECT requester FROM investigation_runs WHERE id=%s", (run_id,)
            ).fetchone()
            if not identity or identity["requester"] != requester:
                return None
            job = conn.execute(
                "SELECT * FROM investigation_jobs WHERE investigation_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            run = conn.execute(
                "SELECT * FROM investigation_runs WHERE id=%s FOR UPDATE", (run_id,)
            ).fetchone()
            if job["status"] in ("completed", "dead_letter", "cancelled"):
                return self._public(run)
            if job["status"] in ("ready", "retryable"):
                conn.execute(
                    """UPDATE investigation_jobs
                    SET status='cancelled',finished_at=now()
                    WHERE investigation_id=%s""",
                    (run_id,),
                )
                conn.execute(
                    "UPDATE investigation_runs SET status='cancelled' WHERE id=%s",
                    (run_id,),
                )
                status = "cancelled"
            else:
                conn.execute(
                    """UPDATE investigation_jobs SET status='cancel_requested',
                    cancel_requested_at=now() WHERE investigation_id=%s""",
                    (run_id,),
                )
                conn.execute(
                    """UPDATE investigation_runs SET status='cancel_requested',
                    cancel_requested_at=now() WHERE id=%s""",
                    (run_id,),
                )
                status = "cancel_requested"
            self._append_event(
                conn,
                run_id,
                status,
                status,
                "Cancellation requested."
                if status == "cancel_requested"
                else "Investigation cancelled.",
                "cancel",
                job["attempt"],
            )
            return self._public(run) | {"status": status}

    def create_revision(
        self,
        parent_id: str,
        requester: str,
        key: str,
        window: ResolvedWindow,
    ) -> tuple[dict, bool]:
        """Queue a new investigation for the same question with a new time window.

        Verify that the requester owns the parent run. Give the new run its own ID
        and link it to the parent and the first run in the chain.

        Cancel earlier jobs in the chain that are waiting. Ask running jobs to
        stop. Save the new run, its job, and the cancellation changes together,
        then notify the worker when the transaction commits.

        Return the investigation and True when a new run is created. If the same
        submission key and input are retried, return the existing run and False.
        """
        normalized = json.dumps(
            {
                "parent_id": parent_id,
                "start": window.incident_start.isoformat(),
                "end": window.incident_end.isoformat(),
            },
            sort_keys=True,
        )
        fingerprint = hashlib.sha256(normalized.encode()).hexdigest()
        new_id = uuid4()
        with self._connect(row_factory=dict_row) as conn:
            parent = conn.execute(
                "SELECT * FROM investigation_runs WHERE id=%s", (parent_id,)
            ).fetchone()
            if not parent or parent["requester"] != requester:
                raise RunNotFound
            existing = conn.execute(
                """SELECT * FROM investigation_runs
                WHERE requester=%s AND idempotency_key=%s""",
                (requester, key),
            ).fetchone()
            if existing:
                if existing["input_fingerprint"] != fingerprint:
                    raise IdempotencyConflict
                return self._public(existing), False
            root_id = parent["root_investigation_id"] or parent["id"]
            # Serialize all revisions in this investigation chain using the root
            # job. Lock jobs before run rows everywhere to avoid deadlocks with
            # worker completion and cancellation transactions.
            root_job = conn.execute(
                """SELECT investigation_id FROM investigation_jobs
                WHERE investigation_id=%s FOR UPDATE""",
                (root_id,),
            ).fetchone()
            if not root_job:
                raise RunNotFound
            active_jobs = conn.execute(
                """SELECT j.investigation_id,j.status,j.attempt
                FROM investigation_jobs j
                JOIN investigation_runs r ON r.id=j.investigation_id
                WHERE r.root_investigation_id=%s
                  AND j.status IN ('ready','retryable','running')
                ORDER BY j.investigation_id FOR UPDATE OF j""",
                (root_id,),
            ).fetchall()
            if not conn.execute(
                "SELECT id FROM investigation_runs WHERE id=%s FOR UPDATE", (root_id,)
            ).fetchone():
                raise RunNotFound
            parent = conn.execute(
                "SELECT * FROM investigation_runs WHERE id=%s FOR UPDATE", (parent_id,)
            ).fetchone()
            revision_row = conn.execute(
                """SELECT COALESCE(MAX(revision),1)+1
                FROM investigation_runs WHERE root_investigation_id=%s""",
                (root_id,),
            ).fetchone()
            revision = next(iter(revision_row.values()))
            received = datetime.now(UTC)
            row = conn.execute(
                """INSERT INTO investigation_runs
                (id,requester,idempotency_key,input_fingerprint,question,received_at,
                 anchor_at,anchor_source,requested_start,requested_end,incident_start,
                 incident_end,baseline_start,baseline_end,ingestion_lag_seconds,status,
                 parent_investigation_id,root_investigation_id,revision)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'explicit_time',%s,%s,%s,%s,%s,%s,%s,
                        'queued',%s,%s,%s)
                ON CONFLICT (requester,idempotency_key) DO NOTHING RETURNING *""",
                (
                    new_id,
                    requester,
                    key,
                    fingerprint,
                    parent["question"],
                    received,
                    window.anchor_at,
                    window.requested_start,
                    window.requested_end,
                    window.incident_start,
                    window.incident_end,
                    window.baseline_start,
                    window.baseline_end,
                    window.ingestion_lag_seconds,
                    parent_id,
                    root_id,
                    revision,
                ),
            ).fetchone()
            if row is None:
                existing = conn.execute(
                    """SELECT * FROM investigation_runs
                    WHERE requester=%s AND idempotency_key=%s""",
                    (requester, key),
                ).fetchone()
                if not existing or existing["input_fingerprint"] != fingerprint:
                    raise IdempotencyConflict
                return self._public(existing), False
            self._insert_job_event(
                conn,
                new_id,
                "queued",
                "queued",
                f"Window revision {revision} queued.",
                metadata={"parent_investigation_id": parent_id, "revision": revision},
            )
            for active_job in active_jobs:
                active_id = active_job["investigation_id"]
                if active_job["status"] in ("ready", "retryable"):
                    status = "cancelled"
                    conn.execute(
                        """UPDATE investigation_jobs
                        SET status='cancelled',finished_at=now()
                        WHERE investigation_id=%s""",
                        (active_id,),
                    )
                    conn.execute(
                        "UPDATE investigation_runs SET status='cancelled' WHERE id=%s",
                        (active_id,),
                    )
                else:
                    status = "cancel_requested"
                    conn.execute(
                        """UPDATE investigation_jobs SET status='cancel_requested',
                            cancel_requested_at=now() WHERE investigation_id=%s""",
                        (active_id,),
                    )
                    conn.execute(
                        """UPDATE investigation_runs SET status='cancel_requested',
                            cancel_requested_at=now() WHERE id=%s""",
                        (active_id,),
                    )
                self._append_event(
                    conn,
                    active_id,
                    status,
                    status,
                    "Superseded by a newer time-window revision.",
                    "cancel",
                    active_job["attempt"],
                    {"replacement_investigation_id": str(new_id)},
                )
            conn.execute("SELECT pg_notify('opspilot_jobs', %s)", (str(new_id),))
            return self._public(row), True

    def owns_run(self, run_id: str, principal: str) -> bool:
        with self._connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM investigation_runs WHERE id=%s AND requester=%s",
                    (run_id, principal),
                ).fetchone()
                is not None
            )

    def get(self, run_id: str) -> dict | None:
        with self._connect(row_factory=dict_row) as conn:
            row = conn.execute(
                """SELECT r.*,j.attempt,j.max_attempts,j.available_at,
                    j.last_error_code,j.last_error_summary,
                    j.cancel_requested_at AS job_cancel_requested_at
                FROM investigation_runs r JOIN investigation_jobs j
                    ON j.investigation_id=r.id WHERE r.id=%s""",
                (run_id,),
            ).fetchone()
            if not row:
                return None
            public = self._public(row)
            public.update(
                {
                    key: row[key]
                    for key in (
                        "attempt",
                        "max_attempts",
                        "last_error_code",
                        "last_error_summary",
                    )
                }
            )
            public["available_at"] = (
                row["available_at"].isoformat() if row["available_at"] else None
            )
            evidence = conn.execute(
                """SELECT payload FROM run_evidence
                WHERE investigation_id=%s ORDER BY evidence_id""",
                (run_id,),
            ).fetchall()
            public["evidence"] = [item["payload"] for item in evidence]
            children = conn.execute(
                """SELECT id,revision,status FROM investigation_runs
                WHERE root_investigation_id=%s ORDER BY revision""",
                (row["root_investigation_id"],),
            ).fetchall()
            public["revisions"] = [
                {
                    "investigation_id": str(item["id"]),
                    "revision": item["revision"],
                    "status": item["status"],
                }
                for item in children
            ]
            return public

    def get_status(self, run_id: str) -> str | None:
        """Return only the current run state for event-stream terminal checks."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM investigation_runs WHERE id=%s", (run_id,)
            ).fetchone()
            return row[0] if row else None

    def get_evidence(self, run_id: str, evidence_id: str):
        with self._connect(row_factory=dict_row) as conn:
            row = conn.execute(
                """SELECT payload FROM run_evidence
                WHERE investigation_id=%s AND evidence_id=%s""",
                (run_id, evidence_id),
            ).fetchone()
            return row["payload"] if row else None

    def events_after(self, run_id: str, cursor: int, limit: int = 100):
        with self._connect(row_factory=dict_row) as conn:
            return conn.execute(
                """SELECT sequence,status,event_type,stage,message,attempt,
                    metadata,recorded_at
                FROM run_events WHERE investigation_id=%s AND sequence>%s
                ORDER BY sequence LIMIT %s""",
                (run_id, cursor, limit),
            ).fetchall()


class IdempotencyConflict(Exception):
    """An idempotency key was reused for different request content."""


class LostClaim(Exception):
    """The worker no longer owns a valid, unexpired job lease."""


class RunNotFound(Exception):
    """The requested investigation does not exist."""
