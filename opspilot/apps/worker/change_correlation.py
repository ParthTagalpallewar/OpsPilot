"""Classify nearby changes using independently collected service signals."""

from datetime import UTC, datetime, timedelta


def _degraded_comparison(metrics):
    phases = {row["phase"]: row for row in metrics}
    baseline, incident = phases.get("baseline"), phases.get("incident")
    if not baseline or not incident:
        return []
    before, after = baseline["value"], incident["value"]
    intent = incident["intent"]
    if intent == "request_error_rate" and after > before:
        return [baseline["id"], incident["id"]]
    if intent == "latency_p95" and after > before * 1.2:
        return [baseline["id"], incident["id"]]
    return []


def correlate_changes(run, service, changes, metrics, spans, logs):
    """Build change entries with separate event and impact evidence."""
    rows, findings = [], []
    boundary = run["incident_start"]
    metric_ids = _degraded_comparison(metrics)
    scan_start = max(run["baseline_start"], run["incident_end"] - timedelta(hours=1))
    collected_at = datetime.now(UTC).isoformat()
    for event in changes:
        changed_at = datetime.fromisoformat(event["event_time"])
        affected = event["service"]
        if not scan_start <= changed_at < run["incident_end"]:
            continue
        signal = next(
            iter(
                sorted(
                    (
                        (datetime.fromisoformat(row["event_time"]), row["id"])
                        for row in spans
                        if row["service"] == affected
                        and row.get("status") == "error"
                        and row.get("event_time")
                    )
                )
            ),
            None,
        )
        impact = []
        if signal and changed_at < signal[0] and boundary <= signal[0]:
            impact.append(signal[1])
            span = next(row for row in spans if row["id"] == signal[1])
            log = next(
                (
                    row
                    for row in logs
                    if row.get("trace_id") == span["trace_id"]
                    and row.get("span_id") == span["span_id"]
                    and row["service"] == affected
                ),
                None,
            )
            if log:
                impact.append(log["id"])
        if affected == service and changed_at <= boundary and metric_ids:
            impact.extend(metric_ids)
        record = {
            **event,
            "intent": "search_changes",
            "window_start": scan_start.isoformat(),
            "window_end": run["incident_end"].isoformat(),
            "collected_at": collected_at,
        }
        rows.append(record)
        statement = (
            f"Flag {event['flag_key']} was {event['action']} for {affected} "
            f"at {event['event_time']}."
        )
        if impact:
            statement += (
                " The change preceded an observed degradation for this service."
            )
        else:
            statement += (
                " The collected evidence does not link this change to degradation."
            )
        findings.append(
            {
                "statement": statement,
                "evidence_ids": [event["id"], *impact],
                "change_evidence_id": event["id"],
                "impact_evidence_ids": impact,
            }
        )
    return rows, findings
