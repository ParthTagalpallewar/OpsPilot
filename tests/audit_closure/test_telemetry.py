from datetime import UTC, datetime
from io import BytesIO
from urllib.error import HTTPError

import pytest

from opspilot.apps.mcp import backends, onset

START = datetime(2025, 3, 1, 3, tzinfo=UTC)
END = START.replace(minute=30)


def test_onset_returns_first_sample_above_threshold(monkeypatch):
    def response(url, **options):
        assert "/api/v1/query_range?" in url
        assert options["max_bytes"] == 250_000
        before = START.replace(minute=3).timestamp()
        first = START.replace(minute=12).timestamp()
        later = START.replace(minute=15).timestamp()
        return {
            "status": "success",
            "data": {
                "result": [{"values": [(later, "15"), (before, "1"), (first, "8")]}]
            },
        }

    monkeypatch.setenv("OPSPILOT_PROMETHEUS_URL", "https://prometheus.example.invalid")
    monkeypatch.setattr(onset, "_get_json", response)
    result = onset.query_onset(
        "checkout", "request_error_rate", 1.0, START.isoformat(), END.isoformat()
    )
    assert result["observed_at"] == START.replace(minute=12).isoformat()


def test_transport_timeout_has_distinct_classification(monkeypatch):
    class Opener:
        def open(self, *args, **kwargs):
            raise TimeoutError

    monkeypatch.setattr(backends, "build_opener", lambda *_: Opener())
    monkeypatch.delenv("OPSPILOT_TELEMETRY_CREDENTIALS", raising=False)
    with pytest.raises(backends.BackendTimedOut) as error:
        backends._read_response(
            "https://jaeger.example.invalid/api/v3/traces",
            max_bytes=100,
            source="jaeger",
        )
    assert backends.backend_status(error.value) == "timed_out"


def test_prometheus_timeout_http_payload(monkeypatch):
    class Opener:
        def open(self, request, **kwargs):
            raise HTTPError(
                request.full_url,
                503,
                "Service unavailable",
                {},
                BytesIO(b'{"status":"error","errorType":"timeout"}'),
            )

    monkeypatch.setattr(backends, "build_opener", lambda *_: Opener())
    monkeypatch.delenv("OPSPILOT_TELEMETRY_CREDENTIALS", raising=False)
    with pytest.raises(backends.BackendTimedOut):
        backends._instant_query("https://prometheus.example.invalid", "up")
