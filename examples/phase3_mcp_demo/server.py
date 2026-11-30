"""Fixture-backed MCP tools demonstrating metric, trace, and log contracts.

This server is an isolated Phase 3 learning demo. It does not query production
telemetry backends and is not imported by OpsPilot's API or worker.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("opspilot-phase3-fixture-tools")
ERROR_AT = datetime.now(UTC) - timedelta(minutes=3)
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"


def _parse_window(start: str, end: str) -> tuple[datetime, datetime]:
    try:
        start_at = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end_at = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Window timestamps must be valid ISO-8601 values") from exc
    if start_at.utcoffset() is None or end_at.utcoffset() is None:
        raise ValueError("Window timestamps must include a timezone")
    start_at, end_at = start_at.astimezone(UTC), end_at.astimezone(UTC)
    if start_at >= end_at:
        raise ValueError("Window start must be before window end")
    if end_at - start_at > timedelta(hours=1):
        raise ValueError("Demo tools limit each query to one hour")
    return start_at, end_at


@mcp.tool()
def query_error_rate(service: str, windows: dict[str, list[str]]) -> dict:
    """Compare error rates for baseline and incident windows."""
    if service != "checkout":
        raise ValueError("The demo metrics tool supports checkout only")
    if set(windows) != {"baseline", "incident"}:
        raise ValueError("Supply exactly baseline and incident windows")
    parsed: dict[str, tuple[datetime, datetime]] = {}
    for name in ("baseline", "incident"):
        bounds = windows[name]
        if len(bounds) != 2:
            raise ValueError(f"{name} must contain a start and end")
        parsed[name] = _parse_window(bounds[0], bounds[1])
    baseline_start, baseline_end = parsed["baseline"]
    incident_start, incident_end = parsed["incident"]
    if not baseline_start < baseline_end <= incident_start < incident_end:
        raise ValueError("Baseline must end before the incident window begins")

    measurements = []
    for name, (start, end) in parsed.items():
        has_sample = start <= ERROR_AT < end
        requests, errors = (125, 4) if has_sample else (100, 0)
        measurements.append(
            {
                "window": name,
                "service": service,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "requests": requests,
                "errors": errors,
                "error_rate_percent": round(100 * errors / requests, 2),
                "source": "fixture-prometheus",
            }
        )
    return {"status": "ok", "measurements": measurements}


@mcp.tool()
def search_traces(service: str, start: str, end: str, limit: int = 20) -> dict:
    """Find a bounded example failed trace touching the requested service."""
    start_at, end_at = _parse_window(start, end)
    if service not in {"checkout", "payment"}:
        raise ValueError("The demo trace tool supports checkout and payment")
    if not 1 <= limit <= 50:
        raise ValueError("limit must be between 1 and 50")
    if not start_at <= ERROR_AT < end_at:
        return {"status": "ok", "traces": []}
    return {
        "status": "ok",
        "traces": [
            {
                "trace_id": TRACE_ID,
                "root_service": "checkout",
                "root_operation": "PlaceOrder",
                "start_time": ERROR_AT.isoformat(),
                "status": "error",
                "spans": [
                    {
                        "service": "checkout",
                        "operation": "PlaceOrder",
                        "status": "error",
                        "parent_span_id": None,
                    },
                    {
                        "service": "payment",
                        "operation": "Charge",
                        "status": "error",
                        "parent_span_id": "c19a7f6d2b4e8103",
                    },
                ],
            }
        ][:limit],
        "source": "fixture-jaeger",
    }


@mcp.tool()
def search_logs(
    service: str,
    start: str,
    end: str,
    trace_id: str | None = None,
    contains: str | None = None,
    limit: int = 20,
) -> dict:
    """Find bounded log examples, optionally correlated by trace ID."""
    start_at, end_at = _parse_window(start, end)
    if service not in {"checkout", "payment"}:
        raise ValueError("The demo log tool supports checkout and payment")
    if not 1 <= limit <= 50:
        raise ValueError("limit must be between 1 and 50")
    if trace_id is not None and trace_id.lower() != TRACE_ID:
        return {"status": "ok", "logs": []}
    if not start_at <= ERROR_AT < end_at:
        return {"status": "ok", "logs": []}

    candidates = [
        {
            "timestamp": ERROR_AT.isoformat(),
            "service": "checkout",
            "severity": "ERROR",
            "trace_id": TRACE_ID,
            "message": "Checkout failed while charging the payment method.",
        },
        {
            "timestamp": (ERROR_AT + timedelta(milliseconds=18)).isoformat(),
            "service": "payment",
            "severity": "WARN",
            "trace_id": TRACE_ID,
            "message": "Credit card info is invalid.",
        },
    ]
    matches = [
        record
        for record in candidates
        if record["service"] == service
        and (contains is None or contains.casefold() in record["message"].casefold())
    ]
    return {"status": "ok", "logs": matches[:limit], "source": "fixture-logs"}


if __name__ == "__main__":
    mcp.run(transport="stdio")
