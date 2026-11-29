"""Standalone MCP server for the Phase 1 Prometheus metrics tool."""

import json
import math
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.routing import Route

TEMPLATE_VERSION = "checkout-span-errors-v1"
CHECKOUT_SPAN = "oteldemo.CheckoutService/PlaceOrder"


def _query(prometheus_url: str, promql: str) -> float | None:
    """Issue one bounded instant query against the configured Prometheus API."""
    params = urlencode({"query": promql})
    with urlopen(
        f"{prometheus_url.rstrip('/')}/api/v1/query?{params}", timeout=12
    ) as response:
        body = response.read(1_000_001)
    if len(body) > 1_000_000:
        raise ValueError("Prometheus response exceeded the response limit")
    payload = json.loads(body)
    if payload.get("status") != "success":
        raise ValueError("Prometheus query failed")
    result = payload["data"]["result"]
    if not result:
        return None
    value = float(result[0]["value"][1])
    if not math.isfinite(value):
        raise ValueError("Prometheus returned a non-finite sample")
    return value


def _prometheus_duration(value: timedelta) -> str:
    return f"{round(value.total_seconds() * 1000)}ms"


def query_metrics(
    service: str, intent: str, baseline: list[str], incident: list[str]
) -> dict:
    """Measure checkout request error rate for two non-overlapping UTC windows."""
    if service != "checkout" or intent != "request_error_rate":
        raise ValueError("Phase 1 supports checkout request_error_rate only")

    prometheus_url = os.environ.get("OPSPILOT_PROMETHEUS_URL", "").strip()
    if not prometheus_url:
        raise ValueError("OPSPILOT_PROMETHEUS_URL is not configured")
    parsed_url = urlsplit(prometheus_url)
    if (
        parsed_url.scheme not in {"http", "https"}
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise ValueError("OPSPILOT_PROMETHEUS_URL must be a plain HTTP(S) base URL")

    if any(
        not isinstance(bounds, list)
        or len(bounds) != 2
        or not all(isinstance(value, str) for value in bounds)
        for bounds in (baseline, incident)
    ):
        raise ValueError("Each window requires two timestamp strings")

    parsed_windows = {}
    for name, bounds in (("baseline", baseline), ("incident", incident)):
        try:
            parsed = [
                datetime.fromisoformat(value.replace("Z", "+00:00")) for value in bounds
            ]
        except ValueError as exc:
            raise ValueError(f"{name} window has an invalid timestamp") from exc
        if any(value.utcoffset() is None for value in parsed):
            raise ValueError("Window timestamps must include a timezone")
        parsed_windows[name] = [value.astimezone(UTC) for value in parsed]

    baseline_start, baseline_end = parsed_windows["baseline"]
    incident_start, incident_end = parsed_windows["incident"]
    if not baseline_start < baseline_end <= incident_start < incident_end:
        raise ValueError("Windows must be ordered and must not overlap")

    records = []
    for phase, bounds in (("baseline", baseline), ("incident", incident)):
        start, end = parsed_windows[phase]
        elapsed = end - start
        if elapsed.total_seconds() < 1 or elapsed.total_seconds() > 3600:
            raise ValueError("Window duration must be 1 second to 1 hour")

        selector = (
            '{service_name="checkout",'
            f'span_name="{CHECKOUT_SPAN}",'
            'span_kind="SPAN_KIND_SERVER"}'
        )
        duration = _prometheus_duration(elapsed)
        end_epoch = f"{end.timestamp():.3f}"
        request_query = (
            "sum(increase(traces_span_metrics_calls_total"
            f"{selector}[{duration}] @ {end_epoch}))"
        )
        requests = _query(prometheus_url, request_query)

        if requests is None:
            measurements = {
                "requests": None,
                "errors": None,
                "rate_percent": None,
                "reason": "no_samples",
            }
        elif requests <= 0:
            measurements = {
                "requests": 0.0,
                "errors": None,
                "rate_percent": None,
                "reason": "zero_requests",
            }
        else:
            error_selector = selector[:-1] + ',status_code="STATUS_CODE_ERROR"}'
            error_query = (
                "sum(increase(traces_span_metrics_calls_total"
                f"{error_selector}[{duration}] @ {end_epoch}))"
            )
            errors = _query(prometheus_url, error_query)
            absent_error_series_means_zero = errors is None
            errors = 0.0 if absent_error_series_means_zero else errors
            if errors < 0 or errors > requests:
                raise ValueError(
                    "Prometheus returned inconsistent request/error counts"
                )
            measurements = {
                "requests": round(requests, 3),
                "errors": round(errors, 3),
                "rate_percent": round(100 * errors / requests, 3),
                "reason": None,
                "absent_error_series_means_zero": absent_error_series_means_zero,
                "request_query": request_query,
                "error_query": error_query,
            }

        records.append(
            {
                **measurements,
                "phase": phase,
                "id": f"ev_checkout_{phase}",
                "service": "checkout",
                "source": "prometheus",
                "intent": intent,
                "unit": "requests and percent",
                "window_start": bounds[0],
                "window_end": bounds[1],
                "collected_at": datetime.now(UTC).isoformat(),
                "template_version": TEMPLATE_VERSION,
                "promql_window": duration,
            }
        )

    return {"service": "checkout", "intent": intent, "records": records}


mcp_server = FastMCP(
    name="opspilot-telemetry",
    instructions=(
        "Read-only, time-bounded telemetry queries for OpsPilot investigations."
    ),
    streamable_http_path="/mcp",
    json_response=True,
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        allowed_hosts=[
            host.strip()
            for host in os.environ.get(
                "OPSPILOT_MCP_ALLOWED_HOSTS",
                "mcp:8001,127.0.0.1:8001,localhost:8001",
            ).split(",")
            if host.strip()
        ]
    ),
)
mcp_server.tool(
    name="query_metrics",
    description=(
        "Compare checkout request error rates over baseline and incident windows. "
        "Returns measurements with time, source, and query-template provenance."
    ),
)(query_metrics)
app = mcp_server.streamable_http_app()


def _health(_request):
    return JSONResponse({"status": "ok"})


app.routes.insert(0, Route("/health", _health, methods=["GET"]))
