"""Normalize telemetry evidence and render factual investigation summaries."""

from __future__ import annotations

from datetime import UTC, datetime

from opspilot.apps.worker.change_correlation import correlate_changes
from opspilot.apps.worker.ranking import rank_affected_services
from opspilot.apps.worker.runbooks import suggest_checks
from opspilot.catalog import ServiceCatalog
from opspilot.evidence.redaction import redact_excerpt
from opspilot.telemetry import instrument


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Investigation windows must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def _window(investigation: dict, prefix: str) -> tuple[str, str]:
    return (
        _utc_iso(investigation[f"{prefix}_start"]),
        _utc_iso(investigation[f"{prefix}_end"]),
    )


def _metric_value(record: dict) -> float | None:
    value = record.get("value")
    if value is None:
        value = record.get("rate_percent")
    return float(value) if value is not None else None


def _metric_evidence(
    investigation: dict, result: dict, catalog: ServiceCatalog
) -> list[dict]:
    service = catalog.get(result.get("service", ""))
    service_id = service.id if service else result.get("service", "unknown")
    metric_name = result.get("metric_name", "unknown")
    records = []
    for raw in result.get("records", []):
        value = _metric_value(raw)
        if raw.get("status") == "empty" or value is None:
            continue
        if raw.get("status") == "unavailable":
            continue
        phase = raw.get("phase", "incident")
        fallback_start, fallback_end = _window(investigation, phase)
        records.append(
            {
                **raw,
                "id": raw.get("id") or f"ev_{service_id}_{metric_name}_{phase}",
                "type": "metric_observation",
                "metric": metric_name,
                "value": value,
                "source": raw.get("source", "prometheus"),
                "service": service_id,
                "metric_name": metric_name,
                "window_start": raw.get("window_start", fallback_start),
                "window_end": raw.get("window_end", fallback_end),
                "collected_at": raw.get("collected_at", datetime.now(UTC).isoformat()),
            }
        )
    return records


def _trace_evidence(
    investigation: dict,
    result: dict,
    catalog: ServiceCatalog,
    service_id: str,
    metric_name: str,
) -> list[dict]:
    start, end = _window(investigation, "incident")
    collected = result.get("collected_at", datetime.now(UTC).isoformat())
    rows = []
    traces = result.get("traces", [])
    service = catalog.get(service_id)
    backend_name = service.jaeger_service_name if service else service_id
    timed_spans = (
        (span, trace)
        for trace in traces
        for span in trace.get("spans", [])
        if span.get("service") == backend_name and span.get("duration_ms") is not None
    )
    longest = max(timed_spans, key=lambda pair: pair[0]["duration_ms"], default=None)
    sample = (
        {longest[0]["span_id"]} if metric_name == "latency_p95" and longest else set()
    )
    for trace in traces:
        trace_id = trace.get("trace_id")
        if not trace_id:
            continue
        for span in trace.get("spans", []):
            if span.get("status") != "error" and span["span_id"] not in sample:
                continue
            backend_service = str(span.get("service", "unknown"))
            definition = catalog.resolve_backend_name(backend_service)
            service = definition.id if definition else backend_service
            rows.append(
                {
                    "id": f"ev_trace_{trace_id}_{span['span_id']}",
                    "type": "trace_span",
                    "source": "jaeger",
                    "service": service,
                    "operation_name": "search_traces",
                    "window_start": start,
                    "window_end": end,
                    "collected_at": collected,
                    "event_time": span.get("start_time", trace.get("start_time")),
                    "trace_id": trace_id,
                    "span_id": span["span_id"],
                    "parent_span_id": span.get("parent_span_id"),
                    "parent_service": span.get("parent_service"),
                    "parent_operation": span.get("parent_operation"),
                    "operation": span.get("operation", "unknown"),
                    "status": span["status"],
                    "latency_sample": span["span_id"] in sample,
                    "duration_ms": span.get("duration_ms"),
                }
            )
    return rows


def _log_evidence(investigation: dict, results: list[dict]) -> list[dict]:
    start, end = _window(investigation, "incident")
    evidence = {}
    for raw in results:
        message = redact_excerpt(str(raw.get("message") or ""))
        if not message:
            continue
        record = {
            **raw,
            "id": raw.get("id"),
            "type": "log_cluster",
            "source": raw.get("source", "loki"),
            "service": raw.get("service", "unknown"),
            "operation_name": "search_logs",
            "window_start": start,
            "window_end": end,
            "collected_at": raw.get("collected_at", datetime.now(UTC).isoformat()),
            "message": message,
        }
        if not record["id"]:
            continue
        evidence[record["id"]] = record
    return list(evidence.values())


def _comparison_observation(
    metric_records: list[dict], service: str, metric_name: str
) -> dict | None:
    by_phase = {record.get("phase"): record for record in metric_records}
    baseline, incident = by_phase.get("baseline"), by_phase.get("incident")
    if not baseline or not incident:
        return None
    before, during = baseline["value"], incident["value"]
    delta = during - before
    noun = {
        "request_error_rate": "request error rate",
        "request_rate": "request rate",
        "latency_p95": "p95 latency",
    }.get(metric_name, metric_name.replace("_", " "))
    unit = incident.get("unit", "value")
    if metric_name == "request_error_rate":
        before_text, during_text = f"{before:g}%", f"{during:g}%"
        delta_text = f"{abs(delta):g} percentage points"
    else:
        before_text, during_text = f"{before:g} {unit}", f"{during:g} {unit}"
        delta_text = f"{abs(delta):g} {unit}"
    if delta > 0:
        phrase = f"increased from {before_text} to {during_text} ({delta_text})"
    elif delta < 0:
        phrase = f"decreased from {before_text} to {during_text} ({delta_text})"
    else:
        phrase = f"remained at {during_text}"
    return {
        "statement": f"{service} {noun} {phrase}.",
        "evidence_ids": [baseline["id"], incident["id"]],
    }


def _observations(
    service: str,
    metric_name: str,
    metric_rows: list[dict],
    trace_rows: list[dict],
    log_rows: list[dict],
) -> list[dict]:
    observations = []
    metric = _comparison_observation(metric_rows, service, metric_name)
    if metric:
        observations.append(metric)
    for row in trace_rows:
        if row.get("latency_sample"):
            observations.append(
                {
                    "statement": (
                        f"The longest sampled {service} span was {row['operation']} "
                        f"at {row['duration_ms']:g} ms."
                    ),
                    "evidence_ids": [row["id"]],
                }
            )
    trace_rows = [row for row in trace_rows if row["status"] == "error"]
    if trace_rows:
        span_ids = [row["id"] for row in trace_rows]
        services = sorted({row["service"] for row in trace_rows})
        operations = set()
        for row in trace_rows:
            operation = f"{row['service']} {row['operation']}"
            if row.get("parent_service"):
                operation += (
                    f" (parent: {row['parent_service']} "
                    f"{row.get('parent_operation', '')})"
                )
            operations.add(operation)
        observations.append(
            {
                "statement": (
                    "Failed spans were recorded for "
                    f"{', '.join(sorted(operations))}; they occur in "
                    f"{', '.join(services)}."
                ),
                "evidence_ids": span_ids,
            }
        )
    traces_by_id = {}
    for row in trace_rows:
        traces_by_id.setdefault(row["trace_id"], []).append(row)
    for log in log_rows:
        related = [
            span
            for span in traces_by_id.get(log.get("trace_id"), [])
            if span["service"] == log["service"]
            and (not log.get("span_id") or span["span_id"] == log["span_id"])
        ]
        if related:
            evidence_ids = [log["id"], *[span["id"] for span in related]]
            correlation = (
                "matches a failed span by trace and span IDs"
                if log.get("span_id")
                else "shares a trace ID with a failed span"
            )
            relation = (
                f"{log['service']} log message: {log['message']} ({correlation})."
            )
        else:
            evidence_ids = [log["id"]]
            relation = f"{log['service']} recorded: {log['message']}"
        observations.append(
            {"statement": relation, "evidence_ids": list(dict.fromkeys(evidence_ids))}
        )
    return observations


def _hypotheses(service: str, spans: list[dict], logs: list[dict]) -> list[dict]:
    """Rank dependency explanations by the number of corroborating traces."""
    failed_requests = {
        span["trace_id"]: span
        for span in spans
        if span["service"] == service and span["status"] == "error"
    }
    by_span = {
        (span["trace_id"], span["span_id"]): span
        for span in spans
        if span["service"] != service and span["status"] == "error"
    }
    candidates: dict[tuple[str, str], dict[str, list[str]]] = {}
    for log in logs:
        trace_id = log.get("trace_id")
        root = failed_requests.get(trace_id)
        dependency = by_span.get((trace_id, log.get("span_id")))
        if not root or not dependency or dependency["service"] != log["service"]:
            continue
        if (
            not dependency.get("event_time")
            or dependency["event_time"] < root["window_start"]
        ):
            continue
        candidate = (log["service"], log["message"])
        evidence = candidates.setdefault(candidate, {})
        evidence.setdefault(trace_id, [root["id"], dependency["id"], log["id"]])
    ranked = sorted(candidates.items(), key=lambda item: (-len(item[1]), item[0]))
    return [
        {
            "rank": rank,
            "statement": (
                f"A {dependency} failure may explain the sampled {service} failures. "
                f"The matching warning or error was: {message}"
            ),
            "matching_traces": len(traces),
            "evidence_ids": [citation for ids in traces.values() for citation in ids],
        }
        for rank, ((dependency, message), traces) in enumerate(ranked[:3], start=1)
    ]


def _summary(observations: list[dict], limitations: list[str]) -> str:
    statements = [row["statement"] for row in observations]
    if not statements:
        statements.append(
            "The available telemetry does not establish a finding for this window."
        )
    if limitations:
        limitation = "Limitation: " + "; ".join(limitations) + "."
        return " ".join([*statements[:4], limitation])
    return " ".join(statements[:5])


@instrument("report.build")
def build_report(
    investigation: dict,
    collection: dict,
    catalog: ServiceCatalog,
    *,
    with_runbooks: bool = True,
) -> tuple[dict, list[dict]]:
    """Create a report and the normalized evidence records it cites."""
    if collection.get("status") == "unsupported":
        return (
            {
                "outcome": "unsupported",
                "question": redact_excerpt(investigation["question"]),
                "summary": collection["summary"],
                "observations": [],
                "limitations": [],
                "evidence": [],
                "tool_calls": collection.get("tool_calls", 0),
                "model_calls": collection.get("model_calls", 0),
                "stop_reason": collection.get("stop_reason", "ambiguous_question"),
            },
            [],
        )

    checks = collection.get("metric_checks")
    if checks is None:
        # Older callers supplied a single metric result separately.
        checks = [
            {
                "service": collection["service"],
                "metric_name": collection.get("metric_name", "request_error_rate"),
                **collection["metrics"],
            },
            *collection.get("extra_metrics", []),
        ]
    primary = checks[0]
    root_service = collection.get("root_service") or primary["service"]
    service = catalog.get(primary["service"])
    display_name = service.display_name if service else primary["service"]
    metric_rows = _metric_evidence(investigation, primary, catalog)
    metric_name = primary["metric_name"]
    target = collection.get("trace_target", primary)
    trace_rows = _trace_evidence(
        investigation,
        collection["traces"],
        catalog,
        target["service"],
        target["metric_name"],
    )
    log_rows = _log_evidence(investigation, collection["logs"])
    change_search = collection.get(
        "change_search", {"status": "skipped", "changes": []}
    )
    additional_metric_rows = []
    observations = _observations(
        display_name,
        metric_name,
        metric_rows,
        trace_rows,
        log_rows,
    )
    for result in checks[1:]:
        rows = _metric_evidence(investigation, result, catalog)
        additional_metric_rows.extend(rows)
        definition = catalog.get(result["service"])
        finding = _comparison_observation(
            rows,
            definition.display_name if definition else result["service"],
            result["metric_name"],
        )
        if finding:
            observations.append(finding)
    change_rows, changes = correlate_changes(
        investigation,
        change_search["changes"],
        metric_rows + additional_metric_rows,
        trace_rows,
        log_rows,
    )
    all_evidence = (
        metric_rows + trace_rows + log_rows + change_rows + additional_metric_rows
    )
    hypotheses = _hypotheses(root_service, trace_rows, log_rows)
    limitations = []
    issues = {item.get("source") for item in collection.get("source_issues", [])}
    timed_out = {
        item.get("source")
        for item in collection.get("source_issues", [])
        if item.get("status") == "timed_out"
    }
    if "prometheus" in issues and not metric_rows:
        limitations.append(
            "Prometheus metrics timed out"
            if "prometheus" in timed_out
            else "Prometheus metrics were unavailable"
        )
    if "jaeger" in issues and not trace_rows:
        limitations.append(
            "trace search timed out"
            if "jaeger" in timed_out
            else "trace data was unavailable"
        )
    unavailable_log_services = sorted(
        {
            str(item["service"])
            for item in collection.get("source_issues", [])
            if item.get("source") in {"loki", "opensearch", "logs"}
            and item.get("service")
        }
    )
    services_with_logs = {row["service"] for row in log_rows}
    missing_log_services = [
        service_id
        for service_id in unavailable_log_services
        if service_id not in services_with_logs
    ]
    if missing_log_services:
        limitations.append(
            (
                "application log search timed out for "
                if timed_out & {"loki", "opensearch", "logs"}
                else "application logs were unavailable for "
            )
            + ", ".join(missing_log_services)
        )
    elif issues & {"loki", "opensearch", "logs"} and not log_rows:
        limitations.append("application logs were unavailable")
    if (
        primary.get("status") == "ok"
        and len({row.get("phase") for row in metric_rows}) == 1
    ):
        limitations.append(
            "The metric could not be compared because one window had no samples"
        )

    values = {row["phase"]: row["value"] for row in metric_rows}
    if (
        metric_name == "request_error_rate"
        and set(values) == {"baseline", "incident"}
        and values["incident"] > values["baseline"]
        and not trace_rows
        and "jaeger" not in issues
    ):
        limitations.append(
            "The increase could not be attributed to a service or operation"
        )

    report = {
        "outcome": "completed",
        "question": redact_excerpt(investigation["question"]),
        "service": root_service,
        "metric_checks": checks,
        "trace_target": collection.get("trace_target"),
        "anchor_at": _utc_iso(investigation["anchor_at"]),
        "baseline": list(_window(investigation, "baseline")),
        "incident": list(_window(investigation, "incident")),
        "summary": _summary(observations, limitations)
        if observations or not changes
        else changes[0]["statement"],
        "changes": changes,
        "change_search_status": change_search["status"],
        "trace_search": collection.get("trace_search"),
        "affected_services": rank_affected_services(root_service, all_evidence),
        "observations": observations,
        "hypotheses": hypotheses,
        "limitations": limitations,
        "tool_calls": collection.get("tool_calls", 0),
        "model_calls": collection.get("model_calls", 0),
        "stop_reason": collection.get("stop_reason", "evidence_collected"),
        "evidence": all_evidence,
    }
    if with_runbooks:
        checks, references = suggest_checks(report, all_evidence)
        report["suggested_checks"] = checks
        all_evidence.extend(references)
    return report, all_evidence
