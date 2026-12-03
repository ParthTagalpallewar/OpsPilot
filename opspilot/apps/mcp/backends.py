"""Bounded read-only adapters for Prometheus, Jaeger, and Loki HTTP APIs."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from opspilot.catalog import ServiceDefinition
from opspilot.evidence.redaction import redact_excerpt
from opspilot.evidence.traces import TraceExport

MAX_PROMETHEUS_BYTES = 1_000_000
MAX_JAEGER_BYTES = 5_000_000
MAX_LOKI_BYTES = 5_000_000
MAX_WINDOW = timedelta(hours=1)
MAX_TRACE_RESULTS = 50
MAX_SPAN_RESULTS = 500
MAX_LOG_RESULTS = 100
ERROR_SEVERITIES = {"warn", "warning", "error", "fatal"}


class BackendUnavailable(RuntimeError):
    """A configured telemetry source did not return a usable response."""


class BackendTimedOut(BackendUnavailable):
    """The telemetry source did not answer before its timeout."""


def backend_status(error: BackendUnavailable) -> str:
    return "timed_out" if isinstance(error, BackendTimedOut) else "unavailable"


def _base_url(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise BackendUnavailable("source_not_configured")
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise BackendUnavailable("source_configuration_invalid")
    return value.rstrip("/")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _authorized_request(url: str | Request, source: str) -> Request:
    request = Request(url) if isinstance(url, str) else url
    path = os.getenv("OPSPILOT_TELEMETRY_CREDENTIALS")
    if not path:
        return request
    try:
        credentials = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(credentials, dict):
            raise ValueError
        token = credentials.get(source)
        if token is not None:
            if (
                not isinstance(token, str)
                or not 1 <= len(token) <= 4096
                or any(not 33 <= ord(character) <= 126 for character in token)
                or urlsplit(request.full_url).scheme != "https"
            ):
                raise ValueError
            request.add_unredirected_header("Authorization", f"Bearer {token}")
    except (OSError, ValueError) as exc:
        raise BackendUnavailable("source_credentials_invalid") from exc
    return request


def _read_response(
    url: str | Request,
    *,
    max_bytes: int,
    source: str,
    timeout: float = 12.0,
    empty_on_not_found: bool = False,
) -> bytes:
    request = _authorized_request(url, source)
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
    except HTTPError as exc:
        if exc.code in {408, 504}:
            raise BackendTimedOut("backend_timeout") from exc
        if source == "prometheus" and exc.code == 503:
            with exc:
                try:
                    details = json.loads(exc.read(4096))
                except (OSError, ValueError):
                    details = {}
            if isinstance(details, dict) and details.get("errorType") == "timeout":
                raise BackendTimedOut("backend_timeout") from exc
        if empty_on_not_found and exc.code == 404:
            with exc:
                try:
                    details = json.loads(exc.read(4096))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    details = {}
            if details == {"error": {"httpCode": 404, "message": "No traces found"}}:
                return b'{"result": {"resourceSpans": []}}'
        raise BackendUnavailable("backend_request_failed") from exc
    except (URLError, OSError) as exc:
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise BackendTimedOut("backend_timeout") from exc
        raise BackendUnavailable("backend_request_failed") from exc
    if len(raw) > max_bytes:
        raise BackendUnavailable("backend_response_too_large")
    return raw


def _get_json(url: str | Request, *, max_bytes: int, source: str) -> dict[str, Any]:
    raw = _read_response(url, max_bytes=max_bytes, source=source)
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackendUnavailable("backend_response_invalid") from exc
    if not isinstance(payload, dict):
        raise BackendUnavailable("backend_response_invalid")
    return payload


def _parse_bounds(start: str, end: str) -> tuple[datetime, datetime]:
    try:
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("Time bounds must be RFC3339 timestamps") from exc
    if first.utcoffset() is None or last.utcoffset() is None:
        raise ValueError("Time bounds must include a timezone")
    first, last = first.astimezone(UTC), last.astimezone(UTC)
    duration = last - first
    if duration < timedelta(seconds=1) or duration > MAX_WINDOW:
        raise ValueError("Time range must be 1 second to one hour")
    return first, last


def validate_windows(
    baseline: list[str], incident: list[str]
) -> dict[str, tuple[datetime, datetime]]:
    if any(
        not isinstance(bounds, list)
        or len(bounds) != 2
        or any(not isinstance(value, str) for value in bounds)
        for bounds in (baseline, incident)
    ):
        raise ValueError("Each metrics window requires two timestamp strings")
    parsed = {
        name: _parse_bounds(*bounds)
        for name, bounds in (("baseline", baseline), ("incident", incident))
    }
    if parsed["baseline"][1] > parsed["incident"][0]:
        raise ValueError("Baseline and incident windows must not overlap")
    return parsed


def _instant_query(url: str, promql: str) -> float | None:
    params = urlencode({"query": promql, "timeout": "10s"})
    payload = _get_json(
        f"{url}/api/v1/query?{params}",
        max_bytes=MAX_PROMETHEUS_BYTES,
        source="prometheus",
    )
    if payload.get("status") != "success":
        if payload.get("errorType") == "timeout":
            raise BackendTimedOut("backend_timeout")
        raise BackendUnavailable("prometheus_query_failed")
    data = payload.get("data")
    rows = data.get("result") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise BackendUnavailable("prometheus_response_invalid")
    if not rows:
        return None
    try:
        values = [float(row["value"][1]) for row in rows]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise BackendUnavailable("prometheus_response_invalid") from exc
    if any(not math.isfinite(value) for value in values):
        raise BackendUnavailable("prometheus_non_finite_value")
    return sum(values)


def _duration(value: timedelta) -> str:
    return f"{round(value.total_seconds() * 1000)}ms"


def query_metrics(
    service: ServiceDefinition,
    metric_name: str,
    baseline: list[str],
    incident: list[str],
) -> dict[str, Any]:
    """Execute an allow-listed metrics template for two comparison windows."""
    if metric_name not in service.metric_names:
        raise ValueError("Metric is not enabled for this catalog service")
    windows = validate_windows(baseline, incident)
    try:
        prometheus_url = _base_url("OPSPILOT_PROMETHEUS_URL")
        output = []
        for phase in ("baseline", "incident"):
            start, end = windows[phase]
            duration = end - start
            selector = (
                f'{{service_name="{service.prometheus_service_name}",'
                'span_kind="SPAN_KIND_SERVER"}'
            )
            at = f"{end.timestamp():.3f}"
            window = _duration(duration)
            records: dict[str, Any] = {
                "id": f"ev_{service.id}_{metric_name}_{phase}",
                "service": service.id,
                "metric_name": metric_name,
                "phase": phase,
                "source": "prometheus",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
                "collected_at": datetime.now(UTC).isoformat(),
                "template_version": "generic-span-metrics-v1",
                "status": "ok",
            }
            if metric_name == "latency_p95":
                query = (
                    "histogram_quantile(0.95, sum by (le) (rate("
                    f"traces_span_metrics_duration_milliseconds_bucket{selector}"
                    f"[{window}] @ {at})))"
                )
                value = _instant_query(prometheus_url, query)
                records.update(
                    metric="latency_p95",
                    unit="milliseconds",
                    value=round(value, 3) if value is not None else None,
                    query_template="span-duration-p95-v1",
                )
                if value is None:
                    records["status"] = "empty"
            else:
                request_query = (
                    "sum(increase(traces_span_metrics_calls_total"
                    f"{selector}[{window}] @ {at}))"
                )
                requests = _instant_query(prometheus_url, request_query)
                records["metric"] = metric_name
                if metric_name == "request_error_rate":
                    records["rate_percent"] = None
                records["unit"] = (
                    "requests per second"
                    if metric_name == "request_rate"
                    else "percent"
                )
                records["requests"] = (
                    round(requests, 3) if requests is not None else None
                )
                if requests is None:
                    records.update(value=None, errors=None, status="empty")
                elif metric_name == "request_rate":
                    records.update(
                        value=round(requests / duration.total_seconds(), 6),
                        errors=None,
                    )
                elif requests <= 0:
                    records.update(value=None, errors=None, status="empty")
                    records["reason"] = "zero_requests"
                else:
                    error_selector = selector[:-1] + ',status_code="STATUS_CODE_ERROR"}'
                    error_query = (
                        "sum(increase(traces_span_metrics_calls_total"
                        f"{error_selector}[{window}] @ {at}))"
                    )
                    observed_errors = _instant_query(prometheus_url, error_query)
                    absent_error_series = observed_errors is None
                    errors = 0.0 if absent_error_series else observed_errors
                    if errors < 0 or errors > requests:
                        raise BackendUnavailable("prometheus_counts_inconsistent")
                    records.update(
                        errors=round(errors, 3),
                        value=round(100 * errors / requests, 4),
                        error_series_absent=absent_error_series,
                    )
                    records["rate_percent"] = records["value"]
            output.append(records)
        return {
            "status": "ok" if any(row["status"] == "ok" for row in output) else "empty",
            "service": service.id,
            "metric_name": metric_name,
            "records": output,
        }
    except BackendUnavailable as exc:
        return {
            "status": backend_status(exc),
            "service": service.id,
            "metric_name": metric_name,
            "source": "prometheus",
            "reason": str(exc),
            "records": [],
        }


def _trace_payloads(raw: bytes) -> list[TraceExport]:
    payloads = []
    try:
        try:
            payloads.append(TraceExport.model_validate_json(raw))
        except ValueError:
            for line in raw.splitlines():
                if line.strip():
                    payloads.append(TraceExport.model_validate_json(line))
    except ValueError as exc:
        raise BackendUnavailable("jaeger_response_invalid") from exc
    return payloads


def search_traces(
    service: ServiceDefinition,
    start: str,
    end: str,
    limit: int = 20,
    errors_only: bool = False,
) -> dict[str, Any]:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_TRACE_RESULTS
    ):
        raise ValueError(f"limit must be between 1 and {MAX_TRACE_RESULTS}")
    first, last = _parse_bounds(start, end)
    try:
        jaeger_url = _base_url("OPSPILOT_JAEGER_URL")
        parameters = {
            "query.serviceName": service.jaeger_service_name,
            "query.startTimeMin": first.isoformat(),
            "query.startTimeMax": last.isoformat(),
            "query.searchDepth": limit,
        }
        if errors_only:
            parameters["query.attributes"] = json.dumps({"error": "true"})
        query = urlencode(parameters)
        raw = _read_response(
            f"{jaeger_url}/api/v3/traces?{query}",
            max_bytes=MAX_JAEGER_BYTES,
            source="jaeger",
            empty_on_not_found=True,
        )
        exports = _trace_payloads(raw)
        spans_by_trace: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for export in exports:
            for resource_spans in export.resources:
                resource_service = next(
                    (
                        attribute.get("value", {}).get("stringValue")
                        for attribute in resource_spans.resource.attributes
                        if attribute.get("key") == "service.name"
                        and isinstance(attribute.get("value"), dict)
                    ),
                    None,
                )
                for scope in resource_spans.scopes:
                    for span in scope.spans:
                        trace_id = span.trace_id.lower()
                        span_id = span.span_id.lower()
                        span_start = datetime.fromtimestamp(
                            span.start / 1_000_000_000, UTC
                        )
                        span_end = datetime.fromtimestamp(span.end / 1_000_000_000, UTC)
                        if span_end < first or span_start > last:
                            continue
                        if not resource_service:
                            continue
                        spans_by_trace[trace_id][span_id] = {
                            "trace_id": trace_id,
                            "span_id": span_id,
                            "parent_span_id": span.parent_id.lower() or None,
                            "service": resource_service,
                            "operation": span.name,
                            "status": "error"
                            if span.status.code in (2, "STATUS_CODE_ERROR")
                            else "ok",
                            "start_time": span_start.isoformat(),
                            "end_time": span_end.isoformat(),
                            "duration_ms": round(
                                (span.end - span.start) / 1_000_000, 3
                            ),
                        }
        traces = []
        returned_spans = 0
        truncated = False
        for trace_id, span_map in spans_by_trace.items():
            spans = list(span_map.values())
            if not any(
                span["service"] == service.jaeger_service_name for span in spans
            ):
                continue
            for span in spans:
                parent = span_map.get(span.get("parent_span_id"))
                if parent:
                    span["parent_service"] = parent["service"]
                    span["parent_operation"] = parent["operation"]
            remaining = MAX_SPAN_RESULTS - returned_spans
            if remaining <= 0:
                truncated = True
                break
            if len(spans) > remaining:
                spans = spans[:remaining]
                truncated = True
            returned_spans += len(spans)
            traces.append(
                {
                    "id": f"ev_trace_{trace_id}",
                    "trace_id": trace_id,
                    "start_time": min(span["start_time"] for span in spans),
                    "status": "error"
                    if any(span["status"] == "error" for span in spans)
                    else "ok",
                    "spans": sorted(
                        spans, key=lambda span: (span["start_time"], span["span_id"])
                    ),
                }
            )
        traces.sort(key=lambda trace: (trace["status"] != "error", trace["start_time"]))
        return {
            "status": "ok" if traces else "empty",
            "service": service.id,
            "source": "jaeger",
            "traces": traces[:limit],
            "truncated": truncated,
            "collected_at": datetime.now(UTC).isoformat(),
        }
    except BackendUnavailable as exc:
        return {
            "status": backend_status(exc),
            "service": service.id,
            "source": "jaeger",
            "reason": str(exc),
            "traces": [],
        }


def _log_record(
    timestamp_ns: str,
    line: str,
    labels: dict[str, str],
    service: ServiceDefinition,
) -> dict[str, Any] | None:
    try:
        timestamp = datetime.fromtimestamp(int(timestamp_ns) / 1_000_000_000, UTC)
    except (ValueError, TypeError, OSError, OverflowError):
        return None
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        payload = {"message": line}
    if not isinstance(payload, dict):
        payload = {"message": str(payload)}
    attributes = payload.get("attributes")
    if not isinstance(attributes, dict):
        attributes = {}
    trace_id = (
        payload.get("trace_id")
        or payload.get("traceId")
        or attributes.get("trace_id")
        or attributes.get("traceId")
    )
    span_id = (
        payload.get("span_id")
        or payload.get("spanId")
        or attributes.get("span_id")
        or attributes.get("spanId")
    )
    if trace_id is not None:
        trace_id = str(trace_id).lower()
        if not re.fullmatch(r"[0-9a-f]{32}", trace_id) or int(trace_id, 16) == 0:
            trace_id = None
    if span_id is not None:
        span_id = str(span_id).lower()
        if not re.fullmatch(r"[0-9a-f]{16}", span_id) or int(span_id, 16) == 0:
            span_id = None
    severity_value = (
        payload.get("severity_text")
        or payload.get("severityText")
        or payload.get("severityNumber")
        or payload.get("severity_number")
        or payload.get("severity")
        or labels.get("severity_text")
        or labels.get("severity")
        or ""
    )
    if isinstance(severity_value, dict):
        severity_value = severity_value.get("number") or severity_value.get("text", "")
    if isinstance(severity_value, (int, float)):
        severity = (
            "fatal"
            if severity_value >= 21
            else "error"
            if severity_value >= 17
            else "warn"
            if severity_value >= 13
            else ""
        )
    else:
        severity = str(severity_value).strip().lower()
    severity = "warn" if severity == "warning" else severity
    body = payload.get("body", payload.get("message", payload.get("msg", line)))
    if isinstance(body, dict):
        body = body.get("stringValue") or body.get("message") or json.dumps(body)
    message = redact_excerpt(str(body))
    if not message or severity not in ERROR_SEVERITIES:
        return None
    return {
        "service": service.id,
        "timestamp": timestamp.isoformat(),
        "severity": severity,
        "message": message,
        "trace_id": trace_id,
        "span_id": span_id,
    }


def search_logs(
    service: ServiceDefinition,
    start: str,
    end: str,
    severity: str = "all",
    trace_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    if severity not in {"all", "warn", "error", "fatal"}:
        raise ValueError("severity must be all, warn, error, or fatal")
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_LOG_RESULTS
    ):
        raise ValueError(f"limit must be between 1 and {MAX_LOG_RESULTS}")
    first, last = _parse_bounds(start, end)
    if trace_id is not None and (
        not isinstance(trace_id, str)
        or not re.fullmatch(r"(?i)[0-9a-f]{32}", trace_id)
        or int(trace_id, 16) == 0
    ):
        raise ValueError("trace_id must be a nonzero 32-character hex value")
    trace_id = trace_id.lower() if trace_id else None
    source = (
        "opensearch" if os.getenv("OPSPILOT_OPENSEARCH_URL", "").strip() else "loki"
    )
    try:
        reader = _opensearch_logs if source == "opensearch" else _loki_logs
        groups = defaultdict(list)
        for record in reader(service, first, last, severity, trace_id, limit):
            if not record or (severity != "all" and record["severity"] != severity):
                continue
            if trace_id and record["trace_id"] != trace_id:
                continue
            if not first <= datetime.fromisoformat(record["timestamp"]) < last:
                continue
            key = tuple(
                record[field]
                for field in ("service", "severity", "message", "trace_id", "span_id")
            )
            groups[key].append(record)
        records = []
        for key, occurrences in sorted(
            groups.items(), key=lambda pair: pair[1][0]["timestamp"]
        ):
            identity = json.dumps(key, separators=(",", ":")).encode()
            first_record = occurrences[0]
            records.append(
                {
                    "id": f"ev_log_{hashlib.sha256(identity).hexdigest()[:24]}",
                    "type": "log_cluster",
                    **first_record,
                    "count": len(occurrences),
                    "source": source,
                    "collected_at": datetime.now(UTC).isoformat(),
                }
            )
        records = records[:limit]
        return {
            "status": "ok" if records else "empty",
            "service": service.id,
            "source": source,
            "logs": records,
        }
    except BackendUnavailable as exc:
        return {
            "status": backend_status(exc),
            "service": service.id,
            "source": source,
            "reason": str(exc),
            "logs": [],
        }


def _loki_logs(service, first, last, severity, trace_id, limit):
    loki_url = _base_url("OPSPILOT_LOKI_URL")
    logql = f'{{{service.loki_service_label}="{service.loki_service_value}"}}'
    logql += ' |~ "(?i)(warn|error|fatal|severity[_-]?number[^0-9]*(1[3-9]|2[0-4]))"'
    if trace_id:
        logql += f' |= "{trace_id}"'
    query = urlencode(
        {
            "query": logql,
            "start": str(int(first.timestamp() * 1_000_000_000)),
            "end": str(int(last.timestamp() * 1_000_000_000)),
            "limit": str(min(limit * 10, 500)),
            "direction": "backward",
        }
    )
    payload = _get_json(
        f"{loki_url}/loki/api/v1/query_range?{query}",
        max_bytes=MAX_LOKI_BYTES,
        source="loki",
    )
    if payload.get("status") != "success":
        raise BackendUnavailable("loki_query_failed")
    data = payload.get("data")
    streams = data.get("result") if isinstance(data, dict) else None
    if not isinstance(streams, list):
        raise BackendUnavailable("loki_response_invalid")
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        labels = stream.get("stream")
        values = stream.get("values")
        if not isinstance(labels, dict) or not isinstance(values, list):
            continue
        for row in values:
            if isinstance(row, list) and len(row) == 2 and isinstance(row[1], str):
                yield _log_record(row[0], row[1], labels, service)


def _opensearch_logs(service, first, last, severity, trace_id, limit):
    url = _base_url("OPSPILOT_OPENSEARCH_URL")
    severity_range = {
        "all": (13, 24),
        "warn": (13, 16),
        "error": (17, 20),
        "fatal": (21, 24),
    }
    low, high = severity_range[severity]
    filters = [
        {"term": {"resource.service.name.keyword": service.jaeger_service_name}},
        {"range": {"@timestamp": {"gte": first.isoformat(), "lt": last.isoformat()}}},
        {"range": {"severity.number": {"gte": low, "lte": high}}},
    ]
    if trace_id:
        filters.append({"term": {"traceId.keyword": trace_id}})
    body = {
        "size": min(limit * 10, 500),
        "timeout": "8s",
        "track_total_hits": False,
        "sort": [{"@timestamp": "desc"}],
        "_source": ["@timestamp", "body", "severity", "traceId", "spanId"],
        "query": {"bool": {"filter": filters}},
    }
    request = Request(
        f"{url}/otel-logs*/_search",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    result = _get_json(request, max_bytes=MAX_LOKI_BYTES, source="opensearch")
    if result.get("timed_out"):
        raise BackendTimedOut("backend_timeout")
    hits = result.get("hits", {}).get("hits")
    if (
        not isinstance(hits, list)
        or result.get("timed_out")
        or result.get("_shards", {}).get("failed")
    ):
        raise BackendUnavailable("opensearch_response_incomplete")
    for hit in hits:
        payload = hit.get("_source", {})
        try:
            timestamp = datetime.fromisoformat(payload["@timestamp"])
            timestamp_ns = str(int(timestamp.timestamp() * 1_000_000_000))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        yield _log_record(timestamp_ns, json.dumps(payload), {}, service)
