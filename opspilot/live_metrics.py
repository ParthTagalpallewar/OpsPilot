"""Generic Prometheus snapshot collection, independent of demo scenarios."""

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

from opspilot.evidence.prometheus import capture_comparison

_SERVICE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")


def capture_incident_comparison(
    url: str, query: str, incident_time: datetime, path: Path
) -> None:
    """Capture a baseline window and an incident window around one timestamp."""
    windows = [incident_time - timedelta(minutes=offset) for offset in (25, 15, 10, 0)]
    capture_comparison(url, query, [stamp.isoformat() for stamp in windows], 30, path)


class LiveMetrics:
    """Run an explicitly supplied PromQL query for a selected service."""

    def __init__(self, url: str, root: Path):
        self.url = url
        self.root = root

    def collect(
        self,
        investigation_id: str,
        service: str,
        query: str,
        incident_time: datetime,
    ) -> Path:
        if not _SERVICE_NAME.fullmatch(service):
            raise ValueError("Invalid service name")
        if not query.strip():
            raise ValueError("PromQL query is required")
        captures = self.root / investigation_id
        path = captures / f"{service}-prometheus.json"
        if not path.is_file():
            capture_incident_comparison(self.url, query, incident_time, path)
        return captures


def configured_live_metrics() -> LiveMetrics | None:
    """Create the collector when a Prometheus URL and service query map exist.

    Configure ``OPSPILOT_PROMQL_QUERIES`` as a JSON object, for example
    ``{"payment": "sum(rate(http_requests_total{status=~'5..'}[5m]))"}``.
    Query selection will move to the generic planner/tool layer.
    """
    url = os.environ.get("OPSPILOT_PROMETHEUS_URL", "").strip()
    raw_queries = os.environ.get("OPSPILOT_PROMQL_QUERIES", "").strip()
    if not url or not raw_queries:
        return None
    try:
        queries = json.loads(raw_queries)
    except json.JSONDecodeError as exc:
        raise ValueError("OPSPILOT_PROMQL_QUERIES must be a JSON object") from exc
    if not isinstance(queries, dict) or any(
        not isinstance(service, str)
        or not _SERVICE_NAME.fullmatch(service)
        or not isinstance(query, str)
        or not query.strip()
        for service, query in queries.items()
    ):
        raise ValueError("OPSPILOT_PROMQL_QUERIES must map service names to queries")
    return LiveMetrics(
        url, Path(os.environ.get("OPSPILOT_LIVE_CAPTURES", "live-captures"))
    )
