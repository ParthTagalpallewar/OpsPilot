"""Small deterministic planner for catalog-based telemetry investigations."""

from __future__ import annotations

from dataclasses import dataclass

from opspilot.catalog import ServiceCatalog


@dataclass(frozen=True)
class InvestigationPlan:
    service_id: str
    metric_intent: str
    reason: str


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


def select_metric_intent(question: str, allowed: tuple[str, ...]) -> str:
    normalized = question.casefold()
    if any(term in normalized for term in LATENCY_TERMS):
        preferred = "latency_p95"
    elif any(term in normalized for term in TRAFFIC_TERMS):
        preferred = "request_rate"
    else:
        preferred = "request_error_rate"
    if preferred in allowed:
        return preferred
    return allowed[0]


def create_plan(question: str, catalog: ServiceCatalog) -> InvestigationPlan | None:
    service = catalog.resolve_question(question)
    if service is None or "metrics" not in service.signals:
        return None
    intent = select_metric_intent(question, service.metric_intents)
    return InvestigationPlan(
        service_id=service.id,
        metric_intent=intent,
        reason=f"Question matched the {service.display_name} catalog entry.",
    )


def should_search_traces(question: str, metrics: dict) -> bool:
    """Use traces when the question/evidence asks for deeper diagnosis."""
    normalized = question.casefold()
    if any(term in normalized for term in (*FAILURE_TERMS, *LATENCY_TERMS)):
        return True
    if metrics.get("status") in {"empty", "unavailable"}:
        return True
    records = metrics.get("records", [])
    values = [
        record.get("value") for record in records if record.get("value") is not None
    ]
    if len(values) < 2:
        return True
    before, during = values[0], values[1]
    intent = metrics.get("intent")
    if intent == "latency_p95":
        return during > before * 1.2 if before > 0 else during > 0
    return during > before
