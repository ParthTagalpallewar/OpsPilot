"""Standalone MCP server for the Phase 1 Prometheus metrics tool."""

import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.routing import Route

from opspilot.apps.mcp.backends import (
    BackendUnavailable,
    _instant_query,
    backend_status,
)
from opspilot.apps.mcp.backends import (
    query_metrics as query_catalog_metrics,
)
from opspilot.apps.mcp.backends import (
    search_logs as search_catalog_logs,
)
from opspilot.apps.mcp.backends import (
    search_traces as search_catalog_traces,
)
from opspilot.apps.mcp.flag_changes import find_changes
from opspilot.apps.mcp.onset import query_onset
from opspilot.catalog import CATALOG

TEMPLATE_VERSION = "checkout-span-errors-v1"
CHECKOUT_SPAN = "oteldemo.CheckoutService/PlaceOrder"


def _query(prometheus_url: str, promql: str) -> float | None:
    """Issue one bounded instant query against the configured Prometheus API."""
    return _instant_query(prometheus_url.rstrip("/"), promql)


def _prometheus_duration(value: timedelta) -> str:
    return f"{round(value.total_seconds() * 1000)}ms"


def query_metrics(
    service: str, intent: str, baseline: list[str], incident: list[str]
) -> dict:
    """Query a catalog-approved metric intent over two bounded windows."""
    service_definition = CATALOG.get(service)
    if service_definition is None or intent not in service_definition.metric_intents:
        raise ValueError("Service or metric intent is not in the service catalog")

    # Keep the Phase 1 checkout template byte-for-byte compatible with its
    # established Prometheus mapping while other catalog services use the
    # generic span-metrics adapter.
    if service != "checkout" or intent != "request_error_rate":
        return query_catalog_metrics(service_definition, intent, baseline, incident)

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

    if any(
        (end - start).total_seconds() < 1 or (end - start).total_seconds() > 3600
        for start, end in parsed_windows.values()
    ):
        raise ValueError("Window duration must be 1 second to 1 hour")

    prometheus_url = os.environ.get("OPSPILOT_PROMETHEUS_URL", "").strip()
    if not prometheus_url:
        return {
            "status": "unavailable",
            "service": service,
            "intent": intent,
            "source": "prometheus",
            "reason": "source_not_configured",
            "records": [],
        }
    parsed_url = urlsplit(prometheus_url)
    if (
        parsed_url.scheme not in {"http", "https"}
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
    ):
        return {
            "status": "unavailable",
            "service": service,
            "intent": intent,
            "source": "prometheus",
            "reason": "source_configuration_invalid",
            "records": [],
        }

    records = []
    for phase, bounds in (("baseline", baseline), ("incident", incident)):
        start, end = parsed_windows[phase]
        elapsed = end - start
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
        try:
            requests = _query(prometheus_url, request_query)
        except BackendUnavailable as exc:
            return {
                "status": backend_status(exc),
                "service": service,
                "intent": intent,
                "source": "prometheus",
                "reason": str(exc),
                "records": [],
            }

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
            try:
                errors = _query(prometheus_url, error_query)
            except BackendUnavailable as exc:
                return {
                    "status": backend_status(exc),
                    "service": service,
                    "intent": intent,
                    "source": "prometheus",
                    "reason": str(exc),
                    "records": [],
                }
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
                "value": measurements["rate_percent"],
                "status": "ok" if measurements["rate_percent"] is not None else "empty",
            }
        )

    has_data = any(record["status"] == "ok" for record in records)
    return {
        "status": "ok" if has_data else "empty",
        "service": "checkout",
        "intent": intent,
        "records": records,
    }


def list_services() -> dict:
    """Expose safe catalog information without backend URLs or credentials."""
    return {"status": "ok", "services": CATALOG.public_services()}


def search_traces(
    service: str, start: str, end: str, limit: int = 20, errors_only: bool = False
) -> dict:
    """Search traces for one catalog service and bounded UTC interval."""
    definition = CATALOG.get(service)
    if definition is None or "traces" not in definition.signals:
        raise ValueError("Trace search is not enabled for this catalog service")
    return search_catalog_traces(definition, start, end, limit, errors_only)


def search_logs(
    service: str,
    start: str,
    end: str,
    severity: str = "all",
    trace_id: str | None = None,
    limit: int = 20,
) -> dict:
    """Search redacted logs by service, severity, time, and optional trace ID."""
    definition = CATALOG.get(service)
    if definition is None or "logs" not in definition.signals:
        raise ValueError("Log search is not enabled for this catalog service")
    return search_catalog_logs(definition, start, end, severity, trace_id, limit)


def search_changes(
    services: list[str], environment: str, start: str, end: str, limit: int = 20
) -> dict:
    """Find read-only flag change events for catalog services and a time range."""
    if not 1 <= len(services) <= 16 or any(
        CATALOG.get(service) is None for service in services
    ):
        raise ValueError("Specify 1 to 16 catalog services")
    return find_changes(services, environment, start, end, limit)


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
        "Query an allow-listed service metric over baseline and incident windows. "
        "Returns measurements with time, source, and template provenance."
    ),
)(query_metrics)
mcp_server.tool(
    name="list_services",
    description=(
        "List allowed service names, aliases, dependencies, signals, "
        "and metric intents."
    ),
)(list_services)
mcp_server.tool(
    name="search_traces",
    description="Search bounded Jaeger traces for a catalog service and time range.",
)(search_traces)
mcp_server.tool(
    name="search_logs",
    description=(
        "Search bounded redacted application logs by service, severity, time, "
        "and optional trace ID."
    ),
)(search_logs)
mcp_server.tool(
    name="search_changes",
    description="Find flag changes by environment, service, and time window.",
)(search_changes)
mcp_server.tool(name="query_onset")(query_onset)
app = mcp_server.streamable_http_app()


def _health(_request):
    return JSONResponse({"status": "ok"})


app.routes.insert(0, Route("/health", _health, methods=["GET"]))
