"""Validated runtime configuration shared by the API and worker services."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

# Per-investigation limits used by the worker and PostgreSQL reservations.
# schema.sql also enforces the call ceilings in the database schema.
INVESTIGATION_TIMEOUT_SECONDS = 180
MAX_MCP_CALLS_PER_INVESTIGATION = 12
MAX_MODEL_CALLS_PER_INVESTIGATION = 3


@dataclass(frozen=True)
class JobSettings:
    lease_seconds: int = 90
    heartbeat_seconds: int = 30
    idle_scan_seconds: int = 60
    max_attempts: int = 5
    retry_base_seconds: int = 5
    retry_max_seconds: int = 300
    event_stream_heartbeat_seconds: int = 15
    database_connect_timeout_seconds: int = 5

    @classmethod
    def from_env(cls) -> JobSettings:
        """Load one consistent configuration contract for every service."""
        return cls(
            lease_seconds=int(os.environ.get("JOB_LEASE_SECONDS", "90")),
            heartbeat_seconds=int(os.environ.get("JOB_HEARTBEAT_SECONDS", "30")),
            idle_scan_seconds=int(os.environ.get("WORKER_IDLE_SCAN_SECONDS", "60")),
            max_attempts=int(os.environ.get("JOB_MAX_ATTEMPTS", "5")),
            retry_base_seconds=int(os.environ.get("JOB_RETRY_BASE_SECONDS", "5")),
            retry_max_seconds=int(os.environ.get("JOB_RETRY_MAX_SECONDS", "300")),
            event_stream_heartbeat_seconds=int(
                os.environ.get("EVENT_STREAM_HEARTBEAT_SECONDS", "15")
            ),
            database_connect_timeout_seconds=int(
                os.environ.get("DATABASE_CONNECT_TIMEOUT_SECONDS", "5")
            ),
        ).validate()

    def validate(self) -> JobSettings:
        positive_values = {
            "JOB_LEASE_SECONDS": self.lease_seconds,
            "JOB_HEARTBEAT_SECONDS": self.heartbeat_seconds,
            "WORKER_IDLE_SCAN_SECONDS": self.idle_scan_seconds,
            "JOB_MAX_ATTEMPTS": self.max_attempts,
            "JOB_RETRY_BASE_SECONDS": self.retry_base_seconds,
            "JOB_RETRY_MAX_SECONDS": self.retry_max_seconds,
            "EVENT_STREAM_HEARTBEAT_SECONDS": self.event_stream_heartbeat_seconds,
            "DATABASE_CONNECT_TIMEOUT_SECONDS": self.database_connect_timeout_seconds,
        }
        invalid = [name for name, value in positive_values.items() if value < 1]
        if invalid:
            raise ValueError(f"Settings must be positive: {', '.join(invalid)}")
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError("JOB_HEARTBEAT_SECONDS must be shorter than the lease")
        if self.retry_max_seconds < self.retry_base_seconds:
            raise ValueError("JOB_RETRY_MAX_SECONDS must be >= JOB_RETRY_BASE_SECONDS")
        return self


def database_dsn() -> str:
    """Connect from an explicit DSN or the Compose database password secret."""
    dsn = os.getenv("OPSPILOT_DATABASE_DSN")
    if dsn:
        return dsn
    path = os.getenv("OPSPILOT_DB_PASSWORD_FILE")
    if not path:
        raise RuntimeError("Configure the PostgreSQL DSN or database password file")
    password = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    if not password:
        raise RuntimeError("The PostgreSQL password file is empty")
    username = quote(os.getenv("OPSPILOT_DB_USER", "opspilot"), safe="")
    name = quote(os.getenv("OPSPILOT_DB_NAME", "opspilot"), safe="")
    return f"postgresql://{username}:{quote(password, safe='')}@postgres:5432/{name}"
