"""Standalone MCP server for OpsPilot telemetry tools."""

import os

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.routing import Route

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


def query_metrics(
    service: str, metric_name: str, baseline: list[str], incident: list[str]
) -> dict:
    """Query a catalog-approved metric over two bounded windows."""
    service_definition = CATALOG.get(service)
    if service_definition is None or metric_name not in service_definition.metric_names:
        raise ValueError("Service or metric is not in the service catalog")

    return query_catalog_metrics(service_definition, metric_name, baseline, incident)


def list_services() -> dict:
    """Expose safe catalog information without backend URLs or credentials."""
    return {"status": "ok", "services": CATALOG.public_services()}


def search_traces(
    service: str, start: str, end: str, limit: int = 20, errors_only: bool = False
) -> dict:
    """Search traces for one catalog service and bounded UTC interval."""
    definition = CATALOG.get(service)
    if definition is None or "traces" not in definition.telemetry_types:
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
    if definition is None or "logs" not in definition.telemetry_types:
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
        "List allowed service names, aliases, dependencies, telemetry types, "
        "and metric names."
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
