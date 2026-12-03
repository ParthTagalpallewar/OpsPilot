"""orchestrator.py coordinates the worker’s investigation. It uses the question to
choose what to measure,
calls MCP tools to collect evidence, and keeps track of call limits. It returns that
evidence to the worker, which then builds the report."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Callable, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from opspilot.apps.worker.language import (
    ModelGateway,
    PlanningUnavailable,
    choose_followup,
    choose_service,
)
from opspilot.apps.worker.planner import create_plan, select_trace_check
from opspilot.catalog import CATALOG, ServiceCatalog
from opspilot.config import (
    INVESTIGATION_TIMEOUT_SECONDS,
    MAX_MCP_CALLS_PER_INVESTIGATION,
    MAX_MODEL_CALLS_PER_INVESTIGATION,
)
from opspilot.evidence.redaction import redact_excerpt
from opspilot.investigation_states import ProgressStage
from opspilot.telemetry import instrument

logger = logging.getLogger(__name__)
MAX_LOG_SEARCHES = 5
TOOL_LIMIT = 20
TRANSPORT_ERRORS = (httpx.TransportError, TimeoutError, OSError)


class InvestigationLimitReached(Exception):
    """A call would exceed the investigation limits."""


class InvestigationLimits:
    """Track the investigation deadline and reserved MCP and model calls."""

    def __init__(
        self,
        reserve_investigation_call: Callable[[str], tuple[float, int, int] | None]
        | None,
    ):
        self.reserve_investigation_call = reserve_investigation_call
        self.deadline = monotonic() + INVESTIGATION_TIMEOUT_SECONDS
        self.tools = self.models = 0

    def take(self, call_type: str, timeout: float) -> float:
        if self.reserve_investigation_call is not None:
            slot = self.reserve_investigation_call(call_type)
            if slot is None:
                raise InvestigationLimitReached
            remaining, self.tools, self.models = slot
        else:
            remaining = self.deadline - monotonic()
            if (
                remaining <= 0
                or (
                    call_type == "tool"
                    and self.tools >= MAX_MCP_CALLS_PER_INVESTIGATION
                )
                or (
                    call_type == "model"
                    and self.models >= MAX_MODEL_CALLS_PER_INVESTIGATION
                )
            ):
                raise InvestigationLimitReached
            self.tools += int(call_type == "tool")
            self.models += int(call_type == "model")
        return min(timeout, remaining)


@instrument("mcp.call")
async def _tool_result(
    limits: InvestigationLimits, session: ClientSession, name: str, arguments: dict
) -> dict:
    timeout = limits.take("tool", 55)
    try:
        async with asyncio.timeout(timeout):
            result = await session.call_tool(name, arguments=arguments)
    except TimeoutError as exc:
        if timeout < 55:
            raise InvestigationLimitReached from exc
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


def _window(investigation: dict, key: str) -> list[str]:
    start, end = (investigation[f"{key}_start"], investigation[f"{key}_end"])
    return [value.astimezone(UTC).isoformat() for value in (start, end)]


def _incident_window(investigation: dict) -> tuple[str, str]:
    return tuple(_window(investigation, "incident"))


def _log_targets(
    traces: dict, allowed_services: set[str], catalog: ServiceCatalog
) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for trace in traces.get("traces", []):
        trace_id = trace.get("trace_id")
        if not trace_id:
            continue
        error_spans = [
            span for span in trace.get("spans", []) if span.get("status") == "error"
        ]
        for span in error_spans:
            service = catalog.resolve_backend_name(str(span.get("service", "")))
            if (
                service
                and service.id in allowed_services
                and "logs" in service.telemetry_types
            ):
                target = (service.id, trace_id)
                if target not in targets:
                    targets.append(target)
            if len(targets) >= MAX_LOG_SEARCHES:
                return targets
    return targets


async def _refine(
    model: ModelGateway,
    limits: InvestigationLimits,
    session: ClientSession,
    investigation: dict,
    report: dict,
    catalog: ServiceCatalog,
    stage: Callable[[ProgressStage, str], None],
    allowed_services: set[str],
) -> str:
    service_id = report["root_service"]
    root = catalog.get(service_id)
    affected = {
        service.id
        for trace in report["traces"].get("traces", [])
        for span in trace.get("spans", [])
        if span.get("status") == "error"
        and (service := catalog.resolve_backend_name(span["service"])) is not None
    } & allowed_services
    services = [root, *(catalog.get(key) for key in sorted(affected - {service_id}))]
    attempted = {
        (check["service"], check["metric_name"])
        for check in report["metric_checks"]
        if check["status"] != "skipped"
    }
    checks = {
        (service.id, metric_name): {"service": service.id, "metric_name": metric_name}
        for service in services
        if service and "metrics" in service.telemetry_types
        for metric_name in service.metric_names
        if (service.id, metric_name) not in attempted
    }
    choices = dict(enumerate(checks.values(), 1))
    seen = set()
    for _ in range(2):
        if not choices:
            return "evidence_collected"
        stage(
            ProgressStage.MODEL_REFINE, "Considering a bounded follow-up measurement."
        )
        try:
            selected = await choose_followup(
                model,
                {
                    "question": redact_excerpt(investigation["question"]),
                    "available_checks": choices,
                    "measurements": [
                        {
                            "service": result.get("service"),
                            "metric_name": result.get("metric_name"),
                            "values": [
                                row.get("value") for row in result.get("records", [])
                            ],
                        }
                        for result in report["metric_checks"]
                    ],
                    "failed_span_services": sorted(affected),
                    "collected_log_count": len(report["logs"]),
                },
                limits.take("model", 12),
            )
        except PlanningUnavailable:
            stage(
                ProgressStage.GUARDRAIL, "Follow-up model proposal failed validation."
            )
            return "model_fallback"
        if selected is None:
            return "model_stopped"
        if selected in seen or selected not in choices:
            stage(
                ProgressStage.GUARDRAIL,
                "Follow-up was repeated or outside the approved checks.",
            )
            return "repeated_or_invalid_action"
        seen.add(selected)
        args = choices.pop(selected)
        stage(ProgressStage.METRICS, "Measuring an additional catalog signal.")
        result = await _tool_result(
            limits,
            session,
            "query_metrics",
            {
                **args,
                "baseline": _window(investigation, "baseline"),
                "incident": _window(investigation, "incident"),
            },
        )
        report["metric_checks"].append({**args, **result})
        if not any(row.get("value") is not None for row in result.get("records", [])):
            return "no_new_evidence"
    return "round_limit"


async def _trace_search(
    session: ClientSession,
    limits: InvestigationLimits,
    investigation: dict,
    report: dict,
    *,
    check: dict,
    locate_onset: bool,
) -> dict:
    start, end = _incident_window(investigation)
    metric_name = check["metric_name"]
    values = {
        row["phase"]: row["value"]
        for row in check.get("records", [])
        if row.get("value") is not None
    }
    args = {
        "service": check["service"],
        "start": start,
        "end": end,
        "limit": TOOL_LIMIT,
        "errors_only": metric_name == "request_error_rate",
    }
    if (
        locate_onset
        and metric_name in {"request_error_rate", "latency_p95"}
        and {"baseline", "incident"} <= values.keys()
        and values["incident"]
        > values["baseline"] * (1.2 if metric_name == "latency_p95" else 1)
    ):
        result = await _tool_result(
            limits,
            session,
            "query_onset",
            {
                "service": args["service"],
                "metric_name": metric_name,
                "baseline_value": values["baseline"],
                "start": start,
                "end": end,
            },
        )
        if result.get("status") == "ok":
            try:
                observed = datetime.fromisoformat(result["observed_at"])
                first, last = (
                    investigation["incident_start"],
                    investigation["incident_end"],
                )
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
                            limits, session, "search_traces", near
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
    return await _tool_result(limits, session, "search_traces", args)


class CollectionState(TypedDict):
    report: dict
    trace_check: dict | None


@dataclass
class CollectionContext:
    session: ClientSession
    limits: InvestigationLimits
    investigation: dict
    stage: Callable[[ProgressStage, str], None]
    catalog: ServiceCatalog
    service_scope: list[str]
    available: set[str]


async def collect_metrics(
    state: CollectionState, runtime: Runtime[CollectionContext]
) -> dict:
    ctx = runtime.context
    report = state["report"]
    baseline = _window(ctx.investigation, "baseline")
    incident = _window(ctx.investigation, "incident")

    # Compare each planned service and metric across both time windows.
    for check in report["metric_checks"]:
        service_id, metric_name = check["service"], check["metric_name"]
        ctx.stage(
            ProgressStage.METRICS,
            f"Comparing both time windows for {service_id}.",
        )
        try:
            result = await _tool_result(
                ctx.limits,
                ctx.session,
                "query_metrics",
                {
                    "service": service_id,
                    "metric_name": metric_name,
                    "baseline": baseline,
                    "incident": incident,
                },
            )
        except (InvestigationLimitReached, *TRANSPORT_ERRORS):
            raise
        except Exception:
            logger.exception("Metric tool call failed")
            result = {"status": "unavailable", "records": []}
        result = {
            "service": service_id,
            "metric_name": metric_name,
            "source": "prometheus",
            **result,
        }
        check.update(result)
        if result["status"] in {"unavailable", "timed_out"}:
            report["source_issues"].append(
                {
                    "source": result["source"],
                    "status": result["status"],
                    "service": service_id,
                }
            )
    return {
        "report": report,
        "trace_check": select_trace_check(
            ctx.investigation["question"], report["metric_checks"]
        ),
    }


async def collect_traces(
    state: CollectionState, runtime: Runtime[CollectionContext]
) -> dict:
    ctx = runtime.context
    report = state["report"]
    trace_check = state["trace_check"]
    report["trace_target"] = {
        "service": trace_check["service"],
        "metric_name": trace_check["metric_name"],
    }
    ctx.stage(
        ProgressStage.TRACES,
        "Searching traces for the incident window.",
    )
    try:
        # TODO: review trace selection in the debugger.
        report["traces"] = await _trace_search(
            ctx.session,
            ctx.limits,
            ctx.investigation,
            report,
            check=trace_check,
            locate_onset="query_onset" in ctx.available,
        )
    except (InvestigationLimitReached, *TRANSPORT_ERRORS):
        raise
    except Exception:
        logger.exception("Trace tool call failed")
        report["traces"] = {
            "status": "unavailable",
            "source": "jaeger",
            "traces": [],
        }
    return {"report": report}


async def collect_logs(
    state: CollectionState, runtime: Runtime[CollectionContext]
) -> dict:
    ctx = runtime.context
    report = state["report"]
    start, end = _incident_window(ctx.investigation)
    targets = _log_targets(report["traces"], set(ctx.service_scope), ctx.catalog)
    if report["traces"].get("status") != "skipped":
        targets = [
            *targets[: MAX_LOG_SEARCHES - 1],
            (report["trace_target"]["service"], ""),
        ]
    for service_id, trace_id in targets:
        if not trace_id and any(row["service"] == service_id for row in report["logs"]):
            continue
        ctx.stage(
            ProgressStage.LOGS,
            "Searching a related service for warning and error logs.",
        )
        try:
            result = await _tool_result(
                ctx.limits,
                ctx.session,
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
        except (InvestigationLimitReached, *TRANSPORT_ERRORS):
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
    return {"report": report}


async def collect_changes(
    state: CollectionState, runtime: Runtime[CollectionContext]
) -> dict:
    ctx = runtime.context
    report = state["report"]
    if "search_changes" not in ctx.available:
        return {}
    ctx.stage(ProgressStage.CHANGES, "Looking for recent flag changes.")
    change_end = ctx.investigation["incident_end"]
    change_start = max(
        ctx.investigation["baseline_start"],
        change_end - timedelta(hours=1),
    )
    try:
        report["change_search"] = await _tool_result(
            ctx.limits,
            ctx.session,
            "search_changes",
            {
                "services": ctx.service_scope[:16],
                "environment": (os.getenv("OPSPILOT_ENVIRONMENT") or "demo"),
                "start": change_start.isoformat(),
                "end": change_end.isoformat(),
                "limit": TOOL_LIMIT,
            },
        )
    except (InvestigationLimitReached, *TRANSPORT_ERRORS):
        raise
    except ValueError:
        logger.warning("Flag change tool rejected the request")
        report["change_search"] = {
            "status": "unavailable",
            "changes": [],
        }
    return {"report": report}


def next_after_metrics(state: CollectionState) -> str:
    return "traces" if state["trace_check"] is not None else "changes"


def build_collection_graph():
    graph = StateGraph(CollectionState, context_schema=CollectionContext)
    graph.add_node("metrics", collect_metrics)
    graph.add_node("traces", collect_traces)
    graph.add_node("logs", collect_logs)
    graph.add_node("changes", collect_changes)
    
    graph.add_edge(START, "metrics")
    graph.add_conditional_edges("metrics", next_after_metrics, ["traces", "changes"])
    graph.add_edge("traces", "logs")
    graph.add_edge("logs", "changes")
    graph.add_edge("changes", END)
    return graph.compile()


collection_graph = build_collection_graph()


async def _collect(
    investigation: dict,
    *,
    catalog: ServiceCatalog = CATALOG,
    mcp_url: str | None = None,
    on_stage: Callable[[ProgressStage, str], None] | None = None,
    model: ModelGateway | None = None,
    reserve_investigation_call: Callable[[str], tuple[float, int, int] | None]
    | None = None,
) -> dict:
    """Track limits. Keep count of MCP tool calls and model calls. If the investigation
    reaches a call limit or its deadline, stop making calls and return what was
    collected.

    Build a plan from the question. Choose the services, their relevant dependencies,
    and the metrics to check. If the built-in planner can’t match a service, a
    configured model can help.

    Collect metrics. For each planned service–metric pair, ask MCP for measurements
    during the baseline and incident windows. Store the result in metric_checks.

    Search traces if needed. Use the question and metric results to choose a service
    for the trace search.

    Search related logs. Use the trace results to decide which services or trace IDs
    to look up.

    Check recent changes. If MCP offers search_changes, look for recent flag changes
    in the services being investigated.

    Return the collected data. Before returning, _collect() may use a configured model
    to choose a follow-up measurement.
    """
    limits = InvestigationLimits(reserve_investigation_call)
    limits.tools, limits.models = (
        investigation.get("tool_calls", 0),
        investigation.get("model_calls", 0),
    )
    stage = on_stage or (lambda _name, _message: None)
    plan = create_plan(investigation["question"], catalog)
    stop_reason = "evidence_collected"
    # buildin panner if failded to find services and language-model is also configured
    assisted = plan is None and model is not None
    if assisted:
        stage(
            ProgressStage.MODEL_PLAN,
            "Resolving the question against the service catalog.",
        )
        try:
            plan = await choose_service(
                model,
                catalog,
                {
                    "question": redact_excerpt(investigation["question"]),
                    "incident": _window(investigation, "incident"),
                    "baseline": _window(investigation, "baseline"),
                    "catalog": catalog.public_services(),
                },
                limits.take("model", 12),
            )
            if plan is None:
                stop_reason = "ambiguous_question"
        except PlanningUnavailable:
            stage(
                ProgressStage.GUARDRAIL,
                "Model proposal was unavailable or did not pass validation.",
            )
            stop_reason = "model_fallback"
        except InvestigationLimitReached:
            stop_reason = "call_limit_or_deadline"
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
            "tool_calls": limits.tools,
            "model_calls": limits.models,
            "stop_reason": stop_reason,
        }

    service_scope = [service.id for service in plan.services]
    allowed_services = set(service_scope)
    metric_checks = [
        {
            "service": service.id,
            "metric_name": metric_name,
            "status": "skipped",
            "records": [],
        }
        for service, metric_name in plan.metric_targets
    ]
    report = {
        "status": "completed",
        "root_service": plan.services[0].id,
        "metric_checks": metric_checks,
        "traces": {"status": "skipped", "traces": []},
        "logs": [],
        "source_issues": [],
        "tool_calls": 0,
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
                    # Keep partial evidence if a node reaches the call limit.
                    collected = await collection_graph.ainvoke(
                        {"report": report, "trace_check": None},
                        context=CollectionContext(
                            session,
                            limits,
                            investigation,
                            stage,
                            catalog,
                            service_scope,
                            available,
                        ),
                    )
                    report = collected["report"]
                    if model is not None and (
                        assisted
                        or (
                            any(check["status"] != "ok" for check in metric_checks)
                            and report["traces"].get("status") == "ok"
                        )
                    ):
                        try:
                            stop_reason = await _refine(
                                model,
                                limits,
                                session,
                                investigation,
                                report,
                                catalog,
                                stage,
                                allowed_services,
                            )
                        except ValueError:
                            stage(
                                ProgressStage.GUARDRAIL,
                                "Follow-up tool returned an unusable response.",
                            )
                            stop_reason = "model_fallback"
    except* InvestigationLimitReached:
        stage(ProgressStage.GUARDRAIL, "Investigation reached its tool or time limit.")
        stop_reason = "call_limit_or_deadline"
    report.update(
        tool_calls=limits.tools, model_calls=limits.models, stop_reason=stop_reason
    )
    traces = report["traces"]
    if traces.get("status") in {"unavailable", "timed_out"}:
        report["source_issues"].append(
            {"source": traces.get("source"), "status": traces["status"]}
        )
    report["source_issues"] = list(
        {
            (item["source"], item.get("service")): item
            for item in report["source_issues"]
        }.values()
    )
    return report


async def collect_async(
    investigation: dict,
    *,
    catalog: ServiceCatalog = CATALOG,
    mcp_url: str | None = None,
    on_stage: Callable[[ProgressStage, str], None] | None = None,
    model: ModelGateway | None = None,
    reserve_investigation_call: Callable[[str], tuple[float, int, int] | None]
    | None = None,
) -> dict:
    return await _collect(
        investigation,
        catalog=catalog,
        mcp_url=mcp_url,
        on_stage=on_stage,
        model=model,
        reserve_investigation_call=reserve_investigation_call,
    )


def collect(
    investigation: dict,
    *,
    catalog: ServiceCatalog = CATALOG,
    mcp_url: str | None = None,
    on_stage: Callable[[ProgressStage, str], None] | None = None,
    model: ModelGateway | None = None,
    reserve_investigation_call: Callable[[str], tuple[float, int, int] | None]
    | None = None,
) -> dict:
    """
    Synchronous worker entry point for one planned telemetry collection.

    asyncio.run(...) runs async code from an ordinary Python function and waits
    for its result. In OpsPilot, it connects collect() to _collect().

    """
    return asyncio.run(
        _collect(
            investigation,
            catalog=catalog,
            mcp_url=mcp_url,
            on_stage=on_stage,  # function for reporting progress
            model=model,  # optional model to use if any
            # Track reserved calls in PostgreSQL when a callback is available.
            reserve_investigation_call=reserve_investigation_call,
        )
    )
