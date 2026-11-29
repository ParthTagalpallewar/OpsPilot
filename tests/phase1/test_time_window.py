from datetime import UTC, datetime

import pytest

from opspilot.time_window import resolve_window


def test_request_time_is_used_and_clamped_for_ingestion_lag():
    received = datetime(2026, 11, 30, 10, 30, tzinfo=UTC)

    window = resolve_window("Why did checkout fail?", received, None)

    assert window.anchor_source == "request_time"
    assert window.anchor_at == received
    assert window.incident_start == datetime(2026, 11, 30, 10, 15, tzinfo=UTC)
    assert window.incident_end == datetime(2026, 11, 30, 10, 28, tzinfo=UTC)
    assert window.baseline_start == datetime(2026, 11, 30, 10, 2, tzinfo=UTC)
    assert window.baseline_end == window.incident_start


def test_relative_time_in_question_is_interpreted_deterministically():
    received = datetime(2026, 11, 30, 10, 30, tzinfo=UTC)

    window = resolve_window("Why did checkout fail 20 minutes ago?", received, None)

    assert window.anchor_source == "question_time"
    assert window.anchor_at == datetime(2026, 11, 30, 10, 10, tzinfo=UTC)


def test_explicit_aware_timestamp_takes_precedence():
    received = datetime(2026, 11, 30, 10, 30, tzinfo=UTC)
    explicit = datetime.fromisoformat("2026-11-30T05:00:00-05:00")

    window = resolve_window("Why did checkout fail?", received, explicit)

    assert window.anchor_source == "explicit_time"
    assert window.anchor_at == datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


def test_rejects_window_entirely_ahead_of_queryable_time():
    received = datetime(2026, 11, 30, 10, 30, tzinfo=UTC)
    with pytest.raises(ValueError, match="not queryable"):
        resolve_window(
            "Why did checkout fail?",
            received,
            datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
        )
