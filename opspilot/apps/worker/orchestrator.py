"""Deterministically orchestrate bounded MCP telemetry tool calls."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Callable

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from opspilot.apps.worker.language import (
    ModelGateway,
    PlanningUnavailable,
    choose_followup,
    choose_service,
)
from opspilot.apps.worker.planner import create_plan, should_search_traces
from opspilot.catalog import CATALOG, ServiceCatalog
from opspilot.evidence.redaction import redact_excerpt
from opspilot.telemetry import instrument

logger = logging.getLogger(__name__)
MAX_LOG_SEARCHES = 5
TOOL_LIMIT = 20
TRANSPORT_ERRORS = (httpx.TransportError, TimeoutError, OSError)


class BudgetStopped(Exception):
    """A call would exceed the investigation budget."""


class CallBudget:
    def __init__(self, reserve: Callable[[str], tuple[float, int, int] | None] | None):
        self.reserve = reserve
        self.deadline = monotonic() + 180
        self.tools = self.models = 0

    def take(self, kind: str, timeout: float) -> float:
        if self.reserve is not None:
            slot = self.reserve(kind)
            if slot is None:
                raise BudgetStopped
            remaining, self.tools, self.models = slot
        else:
            remaining = self.deadline - monotonic()
            if (
                remaining <= 0
                or (kind == "tool" and self.tools >= 12)
                or (kind == "model" and self.models >= 3)
            ):
                raise BudgetStopped
            self.tools += int(kind == "tool")
            self.models += int(kind == "model")
        return min(timeout, remaining)


@instrument("mcp.call")
async def _tool_result(
    budget: CallBudget, session: ClientSession, name: str, arguments: dict
) -> dict:
    timeout = budget.take("tool", 55)
    try:
        async with asyncio.timeout(timeout):
            result = await session.call_tool(name, arguments=arguments)
    except TimeoutError as exc:
        if timeout < 55:
            raise BudgetStopped from exc
        raise
    if result.isError:
        raise ValueError("MCP tool rejected the planned request")
    structured = result.structuredContent
    if isinstance(structured, dict):
        return structured
    content = next(
        (item.text for item in result.content if hasattr(item, "text")), None
    )
    if content is None:
        raise ValueError("MCP tool returned no structured result")
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("MCP tool returned an invalid result")
    return value


def _window(run: dict, key: str) -> list[str]:
    start, end = (run[f"{key}_start"], run[f"{key}_end"])
    return [value.astimezone(UTC).isoformat() for value in (start, end)]


def _incident_window(run: dict) -> tuple[str, str]:
    return tuple(_window(run, "incident"))


def _service_scope(plan_service: str, catalog: ServiceCatalog) -> set[str]:
    allowed_services = {plan_service}
    frontier = {plan_service}
    for _ in range(2):
        next_frontier = set()
        for service_id in frontier:
            definition = catalog.get(service_id)
            if definition:
                next_frontier.update(definition.dependencies)
        next_frontier -= allowed_services
        allowed_services.update(next_frontier)
        frontier = next_frontier
    return allowed_services


def _log_targets(
    traces: dict, plan_service: str, catalog: ServiceCatalog
) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    allowed_services = _service_scope(plan_service, catalog)
    for trace in traces.get("traces", []):
        trace_id = trace.get("trace_id")
        if not trace_id:
            continue
        error_spans = [
            span for span in trace.get("spans", []) if span.get("status") == "error"
        ]
        for span in error_spans:
            service = catalog.resolve_backend_name(str(span.get("service", "")))
            if service and service.id in allowed_services and "logs" in service.signals:
                target = (service.id, trace_id)
                if target not in targets:
                    targets.append(target)
            if len(targets) >= MAX_LOG_SEARCHES:
                return targets
    return targets


async def _refine(
    model: ModelGateway,
    budget: CallBudget,
    session: ClientSession,
    run: dict,
    report: dict,
    catalog: ServiceCatalog,
    stage: Callable[[str, str], None],
) -> str:
    service_id = report["service"]
    root = catalog.get(service_id)
    affected = {
        service.id
        for trace in report["traces"].get("traces", [])
        for span in trace.get("spans", [])
        if span.get("status") == "error"
        and (service := catalog.resolve_backend_name(span["service"])) is not None
    } & _service_scope(service_id, catalog)
    services = [root, *(catalog.get(key) for key in sorted(affected - {service_id}))]
    checks = {
        (service.id, intent): {"service": service.id, "intent": intent}
        for service in services
        if service and "metrics" in service.signals
        for intent in service.metric_intents
        if (service.id, intent) != (service_id, report["intent"])
    }
    choices = dict(enumerate(checks.values(), 1))
    seen = set()
    for _ in range(2):
        if not choices:
            return "evidence_collected"
        stage("model_refine", "Considering a bounded follow-up measurement.")
        try:
            selected = await choose_followup(
                model,
                {
                    "question": redact_excerpt(run["question"]),
                    "available_checks": choices,
                    "measurements": [
                        {
                            "service": result.get("service"),
                            "intent": result.get("intent"),
                            "values": [
                                row.get("value") for row in result.get("records", [])
                            ],
                        }
                        for result in [report["metrics"], *report["extra_metrics"]]
                    ],
                    "failed_span_services": sorted(affected),
                    "collected_log_count": len(report["logs"]),
                },
                budget.take("model", 12),
            )
        except PlanningUnavailable:
            stage("guardrail", "Follow-up model proposal failed validation.")
            return "model_fallback"
        if selected is None:
            return "model_stopped"
        if selected in seen or selected not in choices:
            stage("guardrail", "Follow-up was repeated or outside the approved checks.")
            return "repeated_or_invalid_action"
        seen.add(selected)
        args = choices.pop(selected)
        stage("metrics", "Measuring an additional catalog signal.")
        result = await _tool_result(
            budget,
            session,
            "query_metrics",
            {
                **args,
                "baseline": _window(run, "baseline"),
                "incident": _window(run, "incident"),
            },
        )
        if not any(row.get("value") is not None for row in result.get("records", [])):
            return "no_new_evidence"
        report["extra_metrics"].append(result)
    return "round_limit"


async def _trace_search(
    session: ClientSession,
    budget: CallBudget,
    run: dict,
    report: dict,
    *,
    locate_onset: bool,
) -> dict:
    start, end = _incident_window(run)
    intent = report["intent"]
    values = {
        row["phase"]: row["value"]
        for row in report["metrics"].get("records", [])
        if row.get("value") is not None
    }
    args = {
        "service": report["service"],
        "start": start,
        "end": end,
        "limit": TOOL_LIMIT,
        "errors_only": intent == "request_error_rate",
    }
    if (
        locate_onset
        and intent in {"request_error_rate", "latency_p95"}
        and {"baseline", "incident"} <= values.keys()
        and values["incident"]
        > values["baseline"] * (1.2 if intent == "latency_p95" else 1)
    ):
        result = await _tool_result(
            budget,
            session,
            "query_onset",
            {
                "service": args["service"],
                "intent": intent,
                "baseline_value": values["baseline"],
                "start": start,
                "end": end,
            },
        )
        if result.get("status") == "ok":
            try:
                observed = datetime.fromisoformat(result["observed_at"])
                first, last = run["incident_start"], run["incident_end"]
                if first <= observed <= last:
                    near = {
                        **args,
                        "start": max(
                            first, observed - timedelta(minutes=5)
                        ).isoformat(),
                        "end": min(last, observed + timedelta(minutes=5)).isoformat(),
                    }
                    if near != args:
                        traces = await _tool_result(
                            budget, session, "search_traces", near
                        )
                        if traces.get("status") != "empty":
                            report["trace_search"] = {
                                "start": near["start"],
                                "end": near["end"],
                                "first_sample_above_threshold": observed.isoformat(),
                            }
                            return traces
            except (KeyError, TypeError, ValueError):
                pass
    report["trace_search"] = {"start": start, "end": end}
    return await _tool_result(budget, session, "search_traces", args)


async def _collect(
    run: dict,
    *,
    catalog: ServiceCatalog = CATALOG,
    mcp_url: str | None = None,
    on_stage: Callable[[str, str], None] | None = None,
    model: ModelGateway | None = None,
    reserve: Callable[[str], tuple[float, int, int] | None] | None = None,
) -> dict:
    budget = CallBudget(reserve)
    budget.tools, budget.models = run.get("tool_calls", 0), run.get("model_calls", 0)
    stage = on_stage or (lambda _name, _message: None)
    plan = create_plan(run["question"], catalog)
    stop_reason = "evidence_collected"
    assisted = plan is None and model is not None
    if assisted:
        stage("model_plan", "Resolving the question against the service catalog.")
        try:
            plan = await choose_service(
                model,
                catalog,
                {
                    "question": redact_excerpt(run["question"]),
                    "incident": _window(run, "incident"),
                    "baseline": _window(run, "baseline"),
                    "catalog": catalog.public_services(),
                },
                budget.take("model", 12),
            )
            if plan is None:
                stop_reason = "ambiguous_question"
        except PlanningUnavailable:
            stage(
                "guardrail",
                "Model proposal was unavailable or did not pass validation.",
            )
            stop_reason = "model_fallback"
        except BudgetStopped:
            stop_reason = "budget_or_deadline"
    elif plan is None:
        stop_reason = "ambiguous_question"
    if plan is None:
        return {
            "status": "unsupported",
            "summary": (
                "I could not match the question to a service in the telemetry catalog."
            ),
            "service": None,
            "metrics": {"status": "skipped", "records": []},
            "traces": {"status": "skipped", "traces": []},
            "logs": [],
            "source_issues": [],
            "tool_calls": budget.tools,
            "model_calls": budget.models,
            "stop_reason": stop_reason,
        }

    start, end = _incident_window(run)
    report = {
        "status": "completed",
        "service": plan.service_id,
        "intent": plan.metric_intent,
        "metrics": {"status": "unavailable", "records": []},
        "traces": {"status": "skipped", "traces": []},
        "logs": [],
        "source_issues": [],
        "tool_calls": 0,
        "extra_metrics": [],
        "change_search": {"status": "skipped", "changes": []},
    }
    url = mcp_url or os.environ.get("OPSPILOT_MCP_URL", "http://mcp:8001/mcp")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(45.0)) as client:
            async with streamable_http_client(url, http_client=client) as (
                read_stream,
                write_stream,
                _session_id,
            ):
                async with ClientSession(read_stream, write_stream) as session:
                    async with asyncio.timeout(10):
                        await session.initialize()
                        tools = await session.list_tools()
                    available = {tool.name for tool in tools.tools}
                    required = {"query_metrics", "search_traces", "search_logs"}
                    if not required.issubset(available):
                        raise ValueError(
                            "MCP server is missing Phase 3 telemetry tools"
                        )
                    stage("metrics", "Comparing baseline and incident metrics.")
                    try:
                        report["metrics"] = await _tool_result(
                            budget,
                            session,
                            "query_metrics",
                            {
                                "service": plan.service_id,
                                "intent": plan.metric_intent,
                                "baseline": _window(run, "baseline"),
                                "incident": _window(run, "incident"),
                            },
                        )
                    except (BudgetStopped, *TRANSPORT_ERRORS):
                        raise
                    except Exception:
                        logger.exception("Metric tool call failed")
                        report["metrics"] = {
                            "status": "unavailable",
                            "source": "prometheus",
                            "records": [],
                        }
                    if should_search_traces(run["question"], report["metrics"]):
                        stage("traces", "Searching traces for the incident window.")
                        try:
                            report["traces"] = await _trace_search(
                                session,
                                budget,
                                run,
                                report,
                                locate_onset="query_onset" in available,
                            )
                        except (BudgetStopped, *TRANSPORT_ERRORS):
                            raise
                        except Exception:
                            logger.exception("Trace tool call failed")
                            report["traces"] = {
                                "status": "unavailable",
                                "source": "jaeger",
                                "traces": [],
                            }
                    targets = _log_targets(report["traces"], plan.service_id, catalog)
                    if report["traces"].get("status") != "skipped":
                        targets = [
                            *targets[: MAX_LOG_SEARCHES - 1],
                            (plan.service_id, ""),
                        ]
                    for service_id, trace_id in targets:
                        if not trace_id and any(
                            row["service"] == service_id for row in report["logs"]
                        ):
                            continue
                        stage(
                            "logs",
                            "Searching a related service for warning and error logs.",
                        )
                        try:
                            result = await _tool_result(
                                budget,
                                session,
                                "search_logs",
                                {
                                    "service": service_id,
                                    "start": start,
                                    "end": end,
                                    "severity": "all",
                                    "trace_id": trace_id or None,
                                    "limit": TOOL_LIMIT,
                                },
                            )
                        except (BudgetStopped, *TRANSPORT_ERRORS):
                            raise
                        except Exception:
                            logger.exception("Log tool call failed")
                            result = {
                                "status": "unavailable",
                                "source": "logs",
                                "service": service_id,
                                "logs": [],
                            }
                        report["logs"].extend(result.get("logs", []))
                        if result.get("status") in {"unavailable", "timed_out"}:
                            report["source_issues"].append(
                                {
                                    "source": result.get("source", "logs"),
                                    "service": service_id,
                                    "status": result["status"],
                                }
                            )
                    if "search_changes" in available:
                        stage("changes", "Looking for recent flag changes.")
                        change_end = run["incident_end"]
                        change_start = max(
                            run["baseline_start"], change_end - timedelta(hours=1)
                        )
                        scope = _service_scope(plan.service_id, catalog) - {
                            plan.service_id
                        }
                        try:
                            report["change_search"] = await _tool_result(
                                budget,
                                session,
                                "search_changes",
                                {
                                    "services": [plan.service_id, *sorted(scope)[:15]],
                                    "environment": (
                                        os.getenv("OPSPILOT_ENVIRONMENT") or "demo"
                                    ),
                                    "start": change_start.isoformat(),
                                    "end": change_end.isoformat(),
                                    "limit": TOOL_LIMIT,
                                },
                            )
                        except (BudgetStopped, *TRANSPORT_ERRORS):
                            raise
                        except ValueError:
                            logger.warning("Flag change tool rejected the request")
                            report["change_search"] = {
                                "status": "unavailable",
                                "changes": [],
                            }
                    if model is not None and (
                        assisted
                        or (
                            report["metrics"].get("status") != "ok"
                            and report["traces"].get("status") == "ok"
                        )
                    ):
                        try:
                            stop_reason = await _refine(
                                model, budget, session, run, report, catalog, stage
                            )
                        except ValueError:
                            stage(
                                "guardrail",
                                "Follow-up tool returned an unusable response.",
                            )
                            stop_reason = "model_fallback"
    except* BudgetStopped:
        stage("guardrail", "Investigation reached its tool or time budget.")
        stop_reason = "budget_or_deadline"
    report.update(
        tool_calls=budget.tools, model_calls=budget.models, stop_reason=stop_reason
    )
    for result in (report["metrics"], report["traces"]):
        if result.get("status") in {"unavailable", "timed_out"}:
            issue = {"source": result.get("source"), "status": result["status"]}
            if issue not in report["source_issues"]:
                report["source_issues"].append(issue)
    report["source_issues"] = list(
        {
            (item["source"], item.get("service")): item
            for item in report["source_issues"]
        }.values()
    )
    return report


async def collect_async(
    run: dict,
    *,
    catalog: ServiceCatalog = CATALOG,
    mcp_url: str | None = None,
    on_stage: Callable[[str, str], None] | None = None,
    model: ModelGateway | None = None,
    reserve: Callable[[str], tuple[float, int, int] | None] | None = None,
) -> dict:
    return await _collect(
        run,
        catalog=catalog,
        mcp_url=mcp_url,
        on_stage=on_stage,
        model=model,
        reserve=reserve,
    )


def collect(
    run: dict,
    *,
    catalog: ServiceCatalog = CATALOG,
    mcp_url: str | None = None,
    on_stage: Callable[[str, str], None] | None = None,
    model: ModelGateway | None = None,
    reserve: Callable[[str], tuple[float, int, int] | None] | None = None,
) -> dict:
    """Synchronous worker entry point for one planned telemetry collection."""
    return asyncio.run(
        _collect(
            run,
            catalog=catalog,
            mcp_url=mcp_url,
            on_stage=on_stage,
            model=model,
            reserve=reserve,
        )
    )
