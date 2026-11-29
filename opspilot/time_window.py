"""Deterministic Phase 1 time resolution."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import AwareDatetime


@dataclass(frozen=True)
class ResolvedWindow:
    anchor_at: datetime
    anchor_source: str
    requested_start: datetime | None
    requested_end: datetime | None
    incident_start: datetime
    incident_end: datetime
    baseline_start: datetime
    baseline_end: datetime
    ingestion_lag_seconds: int


ISO_TIME = re.compile(
    r"\b\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)\b"
)
AGO = re.compile(
    r"\b(\d{1,4})\s+(minute|minutes|min|hour|hours|day|days)\s+ago\b", re.I
)


def resolve_window(
    question: str,
    received_at: datetime,
    explicit_at: AwareDatetime | None,
    *,
    ingestion_lag_seconds: int = 120,
) -> ResolvedWindow:
    received_at = received_at.astimezone(UTC)
    requested_start = requested_end = None
    if explicit_at:
        anchor = explicit_at.astimezone(UTC)
        source = "explicit_time"
    else:
        absolute = ISO_TIME.search(question)
        relative = AGO.search(question)
        if absolute:
            anchor = datetime.fromisoformat(
                absolute.group().replace("Z", "+00:00")
            ).astimezone(UTC)
            source = "question_time"
        elif relative:
            amount = int(relative.group(1))
            unit = relative.group(2).lower()
            delta = (
                timedelta(minutes=amount)
                if unit.startswith("min")
                else timedelta(hours=amount)
                if unit.startswith("hour")
                else timedelta(days=amount)
            )
            anchor, source = received_at - delta, "question_time"
        else:
            anchor, source = received_at, "request_time"
    requested_start, requested_end = (
        anchor - timedelta(minutes=15),
        anchor + timedelta(minutes=5),
    )
    latest = received_at - timedelta(seconds=ingestion_lag_seconds)
    start, end = requested_start, min(requested_end, latest)
    if start >= end:
        raise ValueError("The requested time window is not queryable yet")
    duration = end - start
    return ResolvedWindow(
        anchor,
        source,
        requested_start,
        requested_end,
        start,
        end,
        start - duration,
        start,
        ingestion_lag_seconds,
    )
