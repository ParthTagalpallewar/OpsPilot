from datetime import UTC, datetime

from opspilot.apps.worker.main import build_report, select_tool


def test_deterministic_planner_routes_supported_question_only():
    assert select_tool("Why did checkout fail?") == {
        "service": "checkout",
        "intent": "request_error_rate",
    }
    assert select_tool("Why is payment slow?") is None


def test_report_compares_rates_and_cites_both_windows():
    anchor = datetime(2026, 11, 30, 10, 20, tzinfo=UTC)
    run = {
        "question": "Why did checkout fail?",
        "anchor_at": anchor,
        "baseline_start": datetime(2026, 11, 30, 10, 0, tzinfo=UTC),
        "baseline_end": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_start": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_end": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
    }
    evidence = [
        {"id": "ev-base", "phase": "baseline", "rate_percent": 1.0},
        {"id": "ev-incident", "phase": "incident", "rate_percent": 8.0},
    ]

    report = build_report(run, select_tool(run["question"]), {"records": evidence})

    assert report["outcome"] == "completed"
    assert "rose from 1.0% to 8.0%" in report["summary"]
    assert report["observations"][0]["evidence_ids"] == ["ev-base", "ev-incident"]


def test_report_says_rate_remained_when_measurements_match():
    run = {
        "question": "Why did checkout fail?",
        "anchor_at": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
        "baseline_start": datetime(2026, 11, 30, 10, 0, tzinfo=UTC),
        "baseline_end": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_start": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_end": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
    }
    records = [
        {"id": "ev-base", "phase": "baseline", "rate_percent": 0.0},
        {"id": "ev-incident", "phase": "incident", "rate_percent": 0.0},
    ]

    report = build_report(run, select_tool(run["question"]), {"records": records})

    assert report["outcome"] == "completed"
    assert "remained at 0.0%" in report["summary"]


def test_unsupported_question_does_not_create_findings():
    report = build_report({"question": "Why is payment slow?"}, None, None)
    assert report["outcome"] == "unsupported"
    assert report["evidence"] == []


def test_empty_window_is_not_shown_as_evidence():
    run = {
        "question": "Why did checkout fail?",
        "anchor_at": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
        "baseline_start": datetime(2026, 11, 30, 10, 0, tzinfo=UTC),
        "baseline_end": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_start": datetime(2026, 11, 30, 10, 10, tzinfo=UTC),
        "incident_end": datetime(2026, 11, 30, 10, 20, tzinfo=UTC),
    }
    report = build_report(
        run,
        select_tool(run["question"]),
        {
            "records": [
                {"id": "ev-base", "phase": "baseline", "rate_percent": None},
                {"id": "ev-incident", "phase": "incident", "rate_percent": None},
            ]
        },
    )
    assert report["outcome"] == "insufficient_evidence"
    assert report["evidence"] == []
