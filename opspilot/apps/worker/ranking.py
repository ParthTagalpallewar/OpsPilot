"""Rank observed services by evidence tied to the investigated failure."""

from collections import defaultdict

from opspilot.apps.worker.runbooks import evidence_signals


def rank_affected_services(service: str, evidence: list[dict]) -> list[dict]:
    failures = [
        row
        for row in evidence
        if row.get("type") == "trace_span" and row.get("status") == "error"
    ]
    root_traces = {row["trace_id"] for row in failures if row["service"] == service}
    linked_logs = {
        (row.get("trace_id"), row.get("span_id"), row["service"]): row["id"]
        for row in evidence
        if row.get("type") == "log_cluster"
    }
    support = defaultdict(list)
    corroborated = defaultdict(set)
    for row in failures:
        name = row["service"]
        if row["trace_id"] not in root_traces:
            continue
        support[name].append(row["id"])
        log_id = linked_logs.get((row["trace_id"], row["span_id"], name))
        if log_id:
            support[name].append(log_id)
            corroborated[name].add(row["trace_id"])
    for signal in evidence_signals(evidence):
        if signal.symptom != "failed_span" and (
            signal.service == service or signal.service in support
        ):
            support[signal.service].extend(signal.citations)
    priority = sorted(
        support,
        key=lambda name: (
            not (name != service and corroborated[name]),
            name != service,
            -len(corroborated[name]),
            name,
        ),
    )
    return [
        {
            "rank": index,
            "service": name,
            "evidence_ids": list(dict.fromkeys(support[name])),
        }
        for index, name in enumerate(priority[:5], 1)
    ]
