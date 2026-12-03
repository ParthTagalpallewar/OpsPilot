"""Small deterministic planner for catalog-based telemetry investigations."""

from __future__ import annotations

from dataclasses import dataclass

from opspilot.catalog import ServiceCatalog, ServiceDefinition


@dataclass(frozen=True)
class InvestigationPlan:
    services: tuple[ServiceDefinition, ...]
    metric_names: list[str]
    reason: str

    @property
    def metric_targets(self) -> list[tuple[ServiceDefinition, str]]:
        targets = []
        for service in self.services:
            if "metrics" not in service.telemetry_types:
                continue
            supported = [
                metric_name
                for metric_name in self.metric_names
                if metric_name in service.metric_names
            ]
            for metric_name in supported or service.metric_names[:1]:
                targets.append((service, metric_name))
        return targets


LATENCY_TERMS = ("slow", "latency", "response time", "taking too long", "sluggish")
TRAFFIC_TERMS = ("traffic", "request volume", "request rate", "throughput")
FAILURE_TERMS = (
    "fail",
    "error",
    "down",
    "outage",
    "broken",
    "unavailable",
    "not working",
)
METRIC_TERMS = (
    ("latency_p95", LATENCY_TERMS),
    ("request_rate", TRAFFIC_TERMS),
    ("request_error_rate", FAILURE_TERMS),
)


def select_metric_names(question: str, allowed: tuple[str, ...]) -> list[str]:
    """Return each requested metric in priority order."""
    normalized = question.casefold()
    requested_metrics = [
        metric_name
        for metric_name, terms in METRIC_TERMS
        if any(term in normalized for term in terms)
    ] or ["request_error_rate"]
    allowed_metrics = set(allowed)
    return [
        metric_name
        for metric_name in requested_metrics
        if metric_name in allowed_metrics
    ] or list(allowed[:1])


def create_plan(question: str, catalog: ServiceCatalog) -> InvestigationPlan | None:
    mentioned_services = catalog.resolve_question(question)
    services = catalog.expand_dependencies(mentioned_services)
    supported_metrics = tuple(
        metric_name
        for service in services
        if "metrics" in service.telemetry_types
        for metric_name in service.metric_names
    )
    if not supported_metrics:
        return None
    return InvestigationPlan(
        services=services,
        metric_names=select_metric_names(question, supported_metrics),
        reason="Matched named catalog services and expanded their dependencies.",
    )


def select_trace_check(question: str, checks: list[dict]) -> dict | None:
    """Prefer an observed increase, then missing data, then a diagnostic question."""
    missing = None
    for check in checks:
        if check["status"] == "skipped":
            continue
        values = {
            row["phase"]: row["value"]
            for row in check.get("records", [])
            if row.get("value") is not None
        }
        if check["status"] != "ok" or not {"baseline", "incident"} <= values.keys():
            if missing is None:
                missing = check
            continue
        threshold = 1.2 if check["metric_name"] == "latency_p95" else 1
        if values["incident"] > values["baseline"] * threshold:
            return check
    if missing is not None:
        return missing
    normalized = question.casefold()
    if any(term in normalized for term in (*FAILURE_TERMS, *LATENCY_TERMS)):
        return next((check for check in checks if check["status"] != "skipped"), None)
    return None
