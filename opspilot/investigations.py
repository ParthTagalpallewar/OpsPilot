"""PostgreSQL persistence for Phase 1 investigation runs and jobs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from opspilot.time_window import ResolvedWindow


class InvestigationStore:
    def __init__(self, dsn: str, migration_path: Path | None = None):
        if not dsn.startswith(("postgres://", "postgresql://")):
            raise ValueError("Phase 1 requires PostgreSQL via OPSPILOT_DATABASE_DSN")
        self.dsn = dsn
        self.migration_path = (
            migration_path
            or Path(__file__).resolve().parents[1] / "migrations" / "001_phase1.sql"
        )

    def migrate(self) -> None:
        sql = self.migration_path.read_text(encoding="utf-8")
        with psycopg.connect(self.dsn) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(530411699)")
            conn.execute(sql)

    def accept(
        self,
        requester: str,
        key: str,
        question: str,
        received_at,
        window: ResolvedWindow,
        explicit_time: str | None,
    ) -> tuple[dict, bool]:
        normalized = json.dumps(
            {"question": question.strip(), "explicit_time": explicit_time},
            sort_keys=True,
        )
        fingerprint = hashlib.sha256(normalized.encode()).hexdigest()
        run_id = uuid4()
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                """INSERT INTO investigation_runs
                (id, requester, idempotency_key, input_fingerprint, question,
                 received_at, anchor_at, anchor_source, requested_start, requested_end,
                 incident_start, incident_end, baseline_start, baseline_end,
                 ingestion_lag_seconds, status)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'queued')
                ON CONFLICT (requester,idempotency_key) DO NOTHING RETURNING *""",
                (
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
                ),
            ).fetchone()
            created = row is not None
            if created:
                conn.execute(
                    """INSERT INTO investigation_jobs(investigation_id,status)
                    VALUES (%s,'ready')""",
                    (run_id,),
                )
                conn.execute(
                    """INSERT INTO run_events(investigation_id,status)
                    VALUES (%s,'queued')""",
                    (run_id,),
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
    def _public(row: dict) -> dict:
        result = {
            k: row[k]
            for k in (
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
            )
        }
        result["investigation_id"] = str(result.pop("id"))
        for key, value in result.items():
            if hasattr(value, "isoformat"):
                result[key] = value.isoformat()
        return result

    def claim_next(self):
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            row = conn.execute("""SELECT j.investigation_id FROM investigation_jobs j
                WHERE j.status='ready' ORDER BY j.enqueued_at,j.investigation_id
                LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
            if not row:
                return None
            run = conn.execute(
                "SELECT * FROM investigation_runs WHERE id=%s FOR UPDATE",
                (row["investigation_id"],),
            ).fetchone()
            conn.execute(
                """UPDATE investigation_jobs SET status='running',claimed_at=now()
                WHERE investigation_id=%s""",
                (row["investigation_id"],),
            )
            conn.execute(
                "UPDATE investigation_runs SET status='running' WHERE id=%s",
                (row["investigation_id"],),
            )
            conn.execute(
                "INSERT INTO run_events(investigation_id,status) VALUES (%s,'running')",
                (row["investigation_id"],),
            )
            return run

    def complete(self, run_id, report: dict, evidence: list[dict]) -> None:
        with psycopg.connect(self.dsn) as conn:
            for record in evidence:
                conn.execute(
                    """INSERT INTO run_evidence
                (investigation_id,evidence_id,source,service,intent,window_start,window_end,collected_at,payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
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
                """UPDATE investigation_jobs SET status='completed'
                WHERE investigation_id=%s""",
                (run_id,),
            )
            conn.execute(
                """INSERT INTO run_events(investigation_id,status)
                VALUES (%s,'completed')""",
                (run_id,),
            )

    def fail(self, run_id, reason: str) -> None:
        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                "UPDATE investigation_runs SET status='failed',report=%s WHERE id=%s",
                (Jsonb({"outcome": "failed", "message": reason}), run_id),
            )
            conn.execute(
                """UPDATE investigation_jobs SET status='failed'
                WHERE investigation_id=%s""",
                (run_id,),
            )
            conn.execute(
                "INSERT INTO run_events(investigation_id,status) VALUES (%s,'failed')",
                (run_id,),
            )

    def get(self, run_id: str):
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                "SELECT * FROM investigation_runs WHERE id=%s", (run_id,)
            ).fetchone()
            if not row:
                return None
            public = self._public(row)
            evidence = conn.execute(
                """SELECT payload FROM run_evidence
                WHERE investigation_id=%s ORDER BY evidence_id""",
                (run_id,),
            ).fetchall()
            public["report"] = row["report"]
            public["evidence"] = [e["payload"] for e in evidence]
            return public

    def get_evidence(self, run_id: str, evidence_id: str):
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                """SELECT payload FROM run_evidence
                WHERE investigation_id=%s AND evidence_id=%s""",
                (run_id, evidence_id),
            ).fetchone()
            return row["payload"] if row else None

    def events_after(self, run_id: str, cursor: int):
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            return conn.execute(
                """SELECT sequence,status,recorded_at FROM run_events
                WHERE investigation_id=%s AND sequence>%s
                ORDER BY sequence LIMIT 100""",
                (run_id, cursor),
            ).fetchall()


class IdempotencyConflict(Exception):
    pass
