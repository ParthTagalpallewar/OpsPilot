from datetime import UTC, datetime

from opspilot.apps.worker.main import select_tool
from opspilot.apps.worker.reporting import build_report
from opspilot.catalog import CATALOG


def test_deterministic_planner_routes_supported_question_only():
    assert select_tool("Why did checkout fail?") == {
        "service": "checkout",
        "metric_name": "request_error_rate",
    }
    assert select_tool("Why is payment slow?") == {
        "service": "payment",
        "metric_name": "latency_p95",
    }


def test_spaced_checkout_service_routes_to_checkout():
    assert select_tool("why check out service i not working") == {
        "service": "checkout",
        "metric_name": "request_error_rate",
    }
    assert select_tool("Can you check out why payment is slow?") == {
        "service": "payment",
        "metric_name": "latency_p95",
    }


def test_report_compares_rates_and_cites_both_windows():
    anchor = datetime(2026, 11, 30, 10, 20, tzinfo=UTC)
    investigation = {
        "question": "Why did checkout fail?",
        "anchor_at": anchor,
        "baseline_start": datetime(2026, 11, 30, 10, 0, tzinfo=UTC),
        "baseline_end": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_start": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_end": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
    }
    collection = {
        "service": "checkout",
        "metric_name": "request_error_rate",
        "metrics": {
            "status": "ok",
            "service": "checkout",
            "metric_name": "request_error_rate",
            "records": [
                {
                    "id": "ev-base",
                    "phase": "baseline",
                    "value": 1.0,
                    "rate_percent": 1.0,
                    "unit": "percent",
                },
                {
                    "id": "ev-incident",
                    "phase": "incident",
                    "value": 8.0,
                    "rate_percent": 8.0,
                    "unit": "percent",
                },
            ],
        },
        "traces": {"status": "empty", "traces": []},
        "logs": [],
        "source_issues": [],
    }

    report, _evidence = build_report(investigation, collection, CATALOG)

    assert report["outcome"] == "completed"
    assert "increased from 1% to 8%" in report["summary"]
    assert report["observations"][0]["evidence_ids"] == ["ev-base", "ev-incident"]


def test_report_says_rate_remained_when_measurements_match():
    investigation = {
        "question": "Why did checkout fail?",
        "anchor_at": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
        "baseline_start": datetime(2026, 11, 30, 10, 0, tzinfo=UTC),
        "baseline_end": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_start": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_end": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
    }
    collection = {
        "service": "checkout",
        "metric_name": "request_error_rate",
        "metrics": {
            "status": "ok",
            "records": [
                {
                    "id": "ev-base",
                    "phase": "baseline",
                    "value": 0.0,
                    "rate_percent": 0.0,
                    "unit": "percent",
                },
                {
                    "id": "ev-incident",
                    "phase": "incident",
                    "value": 0.0,
                    "rate_percent": 0.0,
                    "unit": "percent",
                },
            ],
        },
        "traces": {"status": "empty", "traces": []},
        "logs": [],
        "source_issues": [],
    }

    report, _evidence = build_report(investigation, collection, CATALOG)

    assert report["outcome"] == "completed"
    assert "remained at 0%" in report["summary"]


def test_unsupported_question_does_not_create_findings():
    report, _evidence = build_report(
        {"question": "Why is the unknown system slow?"},
        {
            "status": "unsupported",
            "summary": "No matching catalog service.",
        },
        CATALOG,
    )
    assert report["outcome"] == "unsupported"
    assert report["evidence"] == []


def test_empty_window_is_not_shown_as_evidence():
    investigation = {
        "question": "Why did checkout fail?",
        "anchor_at": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
        "baseline_start": datetime(2026, 11, 30, 10, 0, tzinfo=UTC),
        "baseline_end": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_start": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_end": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
    }
    report, evidence = build_report(
        investigation,
        {
            "service": "checkout",
            "metric_name": "request_error_rate",
            "metrics": {
                "status": "empty",
                "records": [
                    {"id": "ev-base", "phase": "baseline", "status": "empty"},
                    {"id": "ev-incident", "phase": "incident", "status": "empty"},
                ],
            },
            "traces": {"status": "empty", "traces": []},
            "logs": [],
            "source_issues": [],
        },
        CATALOG,
    )
    assert report["outcome"] == "completed"
    assert report["evidence"] == []
    assert evidence == []
