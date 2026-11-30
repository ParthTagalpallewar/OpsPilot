"""Locate the first sampled regression using a bounded Prometheus range query."""

import math
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from opspilot.apps.mcp.backends import (
    BackendTimedOut,
    BackendUnavailable,
    _base_url,
    _get_json,
    _parse_bounds,
    backend_status,
)
from opspilot.catalog import CATALOG


def query_onset(
    service: str, intent: str, baseline_value: float, start: str, end: str
) -> dict:
    definition = CATALOG.get(service)
    if (
        definition is None
        or "metrics" not in definition.signals
        or intent not in definition.metric_intents
        or intent not in {"request_error_rate", "latency_p95"}
        or not math.isfinite(baseline_value)
        or baseline_value < 0
    ):
        raise ValueError("Invalid service, intent, or baseline for onset search")

    first, last = _parse_bounds(start, end)
    labels = (
        f'service_name="{definition.prometheus_service_name}",'
        'span_kind="SPAN_KIND_SERVER"'
    )
    if service == "checkout" and intent == "request_error_rate":
        labels += ',span_name="oteldemo.CheckoutService/PlaceOrder"'
    if intent == "request_error_rate":
        count = "traces_span_metrics_calls_total"
        errors = labels + ',status_code="STATUS_CODE_ERROR"'
        query = (
            f"100 * sum(increase({count}{{{errors}}}[60s])) "
            f"/ sum(increase({count}{{{labels}}}[60s]))"
        )
        threshold = baseline_value
    else:
        query = (
            "histogram_quantile(0.95, sum by (le) "
            f"(rate(traces_span_metrics_duration_milliseconds_bucket{{{labels}}}[60s])))"
        )
        threshold = baseline_value * 1.2
    # First bucket starts inside the incident, excluding the baseline.
    first_sample = first + timedelta(seconds=60)
    if first_sample > last:
        return {"status": "empty"}
    parameters = urlencode(
        {
            "query": query,
            "start": first_sample.isoformat(),
            "end": last.isoformat(),
            "step": "15s",
            "timeout": "8s",
        }
    )
    try:
        url = _base_url("OPSPILOT_PROMETHEUS_URL")
        response = _get_json(
            f"{url}/api/v1/query_range?{parameters}",
            max_bytes=250_000,
            source="prometheus",
        )
        if response.get("status") != "success":
            if response.get("errorType") == "timeout":
                raise BackendTimedOut("backend_timeout")
            raise BackendUnavailable("onset_search_failed")
        qualifying = []
        for row in response["data"]["result"]:
            for timestamp, value in row["values"]:
                observed = datetime.fromtimestamp(float(timestamp), UTC)
                number = float(value)
                if (
                    first_sample <= observed <= last
                    and math.isfinite(number)
                    and number > threshold
                ):
                    qualifying.append(observed)
        if qualifying:
            return {
                "status": "ok",
                "observed_at": min(qualifying).isoformat(),
                "lookback_seconds": 60,
            }
        return {"status": "empty"}
    except BackendUnavailable as exc:
        return {"status": backend_status(exc)}
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return {"status": "unavailable"}
