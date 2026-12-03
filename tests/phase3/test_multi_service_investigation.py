import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from opspilot.apps.worker import orchestrator
from opspilot.apps.worker.planner import create_plan, select_trace_check
from opspilot.apps.worker.publication import validate_publication
from opspilot.apps.worker.reporting import build_report
from opspilot.catalog import CATALOG, ServiceCatalog
from opspilot.config import MAX_MCP_CALLS_PER_INVESTIGATION
from opspilot.time_window import resolve_window

QUESTION = "Why did payment fail during checkout? Payment was working earlier."
EXPECTED_SERVICES = (
    "payment",
    "checkout",
    "cart",
    "shipping",
    "product-catalog",
    "currency",
)
EXPECTED_ERROR_CHECKS = tuple(
    (service, "request_error_rate") for service in EXPECTED_SERVICES
)
MULTI_METRIC_QUESTION = "Why is payment slow, and did errors and traffic rise?"
EXPECTED_PAYMENT_CHECKS = tuple(
    ("payment", metric_name)
    for metric_name in ("latency_p95", "request_rate", "request_error_rate")
)


def test_catalog_expands_each_mentioned_service_level_by_level():
    matches = CATALOG.resolve_question(QUESTION)
    assert [service.id for service in matches] == ["payment", "checkout"]
    assert tuple(service.id for service in CATALOG.expand_dependencies(matches, 1)) == (
        "payment",
        "checkout",
        "cart",
        "shipping",
    )
    assert tuple(service.id for service in CATALOG.expand_dependencies(matches, 2)) == (
        EXPECTED_SERVICES
    )
    assert CATALOG.resolve_question("What happened to the repayment?") == []


def test_dependency_expansion_de_duplicates_cycles():
    checkout = replace(CATALOG.get("checkout"), dependencies=("payment",))
    payment = replace(CATALOG.get("payment"), dependencies=("checkout",))
    catalog = ServiceCatalog([checkout, payment])
    assert catalog.expand_dependencies([checkout], depth=4) == (checkout, payment)


def test_alias_index_matches_full_aliases_and_keeps_catalog_order_for_ties():
    payment = replace(
        CATALOG.get("payment"), aliases=("pay service", "charge-service", "@billing")
    )
    shipping = replace(CATALOG.get("shipping"), aliases=("pay", "pay service"))
    catalog = ServiceCatalog([payment, shipping])

    assert catalog.resolve_question("PAY SERVICE, charge-service, @billing") == [
        payment,
        shipping,
    ]
    assert catalog.resolve_question("charge service, @billing2, repayment") == []
    assert catalog.resolve_question("pay, @billing") == [shipping, payment]


def test_plan_filters_multiple_requested_metrics_for_each_service():
    payment = replace(CATALOG.get("payment"), metric_names=("request_error_rate",))
    shipping = replace(
        CATALOG.get("shipping"), metric_names=("latency_p95", "request_rate")
    )
    catalog = ServiceCatalog([payment, shipping])
    plan = create_plan(
        "Why are payment and shipping slow? Did errors and traffic rise?", catalog
    )
    assert plan.metric_targets == [
        (payment, "request_error_rate"),
        (shipping, "latency_p95"),
        (shipping, "request_rate"),
    ]


@pytest.mark.parametrize(
    ("question", "expected_checks", "calls_left"),
    [
        (QUESTION, EXPECTED_ERROR_CHECKS, 1),
        (QUESTION, EXPECTED_ERROR_CHECKS, MAX_MCP_CALLS_PER_INVESTIGATION),
        (
            MULTI_METRIC_QUESTION,
            EXPECTED_PAYMENT_CHECKS,
            MAX_MCP_CALLS_PER_INVESTIGATION,
        ),
    ],
)
def test_worker_queries_each_planned_metric_and_cites_its_own_evidence(
    monkeypatch, question, expected_checks, calls_left
):
    calls = []

    @asynccontextmanager
    async def connect(*_args, **_kwargs):
        yield None, None, None

    @asynccontextmanager
    async def session(*_args):
        async def initialize():
            pass

        async def list_tools():
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(name=name)
                    for name in ("query_metrics", "search_traces", "search_logs")
                ]
            )

        async def call_tool(name, *, arguments):
            calls.append((name, arguments))
            result = {"status": "empty"}
            if name == "query_metrics":
                service = arguments["service"]
                metric_name = arguments["metric_name"]
                result = {
                    "status": "ok",
                    "service": service,
                    "metric_name": metric_name,
                    "records": [
                        {
                            "id": f"ev-{service}-{metric_name}-{phase}",
                            "phase": phase,
                            "value": value,
                        }
                        for phase, value in (("baseline", 1), ("incident", 8))
                    ],
                }
            return SimpleNamespace(isError=False, structuredContent=result)

        yield SimpleNamespace(
            initialize=initialize, list_tools=list_tools, call_tool=call_tool
        )

    monkeypatch.setattr(orchestrator, "streamable_http_client", connect)
    monkeypatch.setattr(orchestrator, "ClientSession", session)
    received = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)
    investigation = {
        **asdict(resolve_window(question, received, None)),
        "question": question,
        "tool_calls": MAX_MCP_CALLS_PER_INVESTIGATION - calls_left,
    }
    collection = asyncio.run(orchestrator.collect_async(investigation))
    metric_calls = [args for name, args in calls if name == "query_metrics"]
    expected_measured = expected_checks[:calls_left]
    assert tuple((args["service"], args["metric_name"]) for args in metric_calls) == (
        expected_measured
    )
    assert all(args["baseline"] == metric_calls[0]["baseline"] for args in metric_calls)
    assert all(args["incident"] == metric_calls[0]["incident"] for args in metric_calls)
    assert collection["tool_calls"] <= MAX_MCP_CALLS_PER_INVESTIGATION
    if calls_left == 1:
        assert collection["stop_reason"] == "call_limit_or_deadline"

    report, evidence = build_report(
        investigation, collection, CATALOG, with_runbooks=False
    )
    assert tuple(
        (check["service"], check["metric_name"]) for check in report["metric_checks"]
    ) == (expected_checks)
    assert (
        tuple(
            (check["service"], check["metric_name"])
            for check in report["metric_checks"]
            if check["status"] == "ok"
        )
        == expected_measured
    )
    assert [finding["evidence_ids"] for finding in report["observations"]] == [
        [f"ev-{service}-{metric_name}-baseline", f"ev-{service}-{metric_name}-incident"]
        for service, metric_name in expected_measured
    ]
    validate_publication(report, evidence)


def test_trace_search_prefers_later_increase_over_question_and_missing_data():
    def check(service, status, during):
        return {
            "service": service,
            "metric_name": "request_error_rate",
            "status": status,
            "records": [
                {"phase": "incident", "value": during},
                {"phase": "baseline", "value": 1},
            ],
        }

    healthy = check("checkout", "ok", 1)
    missing = check("cart", "empty", None)
    rising = check("payment", "ok", 8)
    assert (
        select_trace_check("Why did checkout fail?", [healthy, missing, rising])
        is rising
    )
