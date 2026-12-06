"""Enforce evidence boundaries before an investigation report is published."""

from opspilot.apps.worker.ranking import rank_affected_services
from opspilot.apps.worker.runbooks import CATALOG, evidence_signals, matching_log

TELEMETRY = {
    "metric_observation": {"prometheus"},
    "trace_span": {"jaeger"},
    "log_cluster": {"opensearch", "loki"},
    "flag_change": {"opensearch"},
}
RUNBOOKS = {entry.id: entry for entry in CATALOG.runbooks}


class ReportGuardRejected(ValueError):
    """The report cites evidence that does not support its published section."""


def validate_publication(report: dict, evidence: list[dict]) -> None:
    if report.get("evidence") != evidence:
        raise ReportGuardRejected("Evidence differs from the report snapshot")
    by_id = {record["id"]: record for record in evidence}
    if len(by_id) != len(evidence):
        raise ReportGuardRejected("Duplicate evidence ID")
    if "affected_services" in report and report[
        "affected_services"
    ] != rank_affected_services(report["service"], evidence):
        raise ReportGuardRejected("Affected services differ from ranked telemetry")
    for section in ("observations", "hypotheses", "changes", "suggested_checks"):
        for claim in report.get(section, []):
            ids = claim["evidence_ids"]
            if (
                not ids
                or len(set(ids)) != len(ids)
                or any(key not in by_id for key in ids)
            ):
                raise ReportGuardRejected(
                    "Citation is missing, repeated, or outside this run"
                )
            rows = [by_id[key] for key in ids]
            if section == "suggested_checks":
                _validate_advice(claim, rows)
            elif any(
                row.get("source") not in TELEMETRY.get(row.get("type"), ())
                for row in rows
            ):
                raise ReportGuardRejected("A finding must cite telemetry from this run")

            elif section == "hypotheses":
                _validate_hypothesis(report["service"], rows)


def _validate_hypothesis(service: str, rows: list[dict]) -> None:
    failed = [
        row for row in rows if row["type"] == "trace_span" and row["status"] == "error"
    ]
    requested_traces = {row["trace_id"] for row in failed if row["service"] == service}
    dependencies = {
        (row["trace_id"], row["span_id"], row["service"])
        for row in failed
        if row["service"] != service and row["trace_id"] in requested_traces
    }
    if not any(
        row["type"] == "log_cluster"
        and (row.get("trace_id"), row.get("span_id"), row["service"]) in dependencies
        for row in rows
    ):
        raise ReportGuardRejected(
            "A dependency explanation requires corroborating telemetry"
        )


def _validate_advice(claim: dict, rows: list[dict]) -> None:
    books = [row for row in rows if row.get("type") == "runbook_excerpt"]
    if len(books) != 1 or books[0]["id"] != claim.get("runbook_evidence_id"):
        raise ReportGuardRejected("Advice requires one explicit runbook citation")
    book = books[0]
    entry = RUNBOOKS.get(book.get("runbook_id"))
    expected_id = f"ev_runbook_{book.get('runbook_id')}_v{CATALOG.version}"
    if entry and entry.service == "*":
        expected_id += f"_{book.get('service')}"
    if (
        entry is None
        or book["id"] != expected_id
        or book.get("source") != "runbook"
        or book.get("runbook_version") != CATALOG.version
        or entry.service not in (book.get("service"), "*")
        or book.get("symptom") != entry.symptom
        or book.get("excerpt") != entry.check
        or claim.get("statement") != entry.check
    ):
        raise ReportGuardRejected("Advice differs from a reviewed runbook")
    telemetry = [row for row in rows if row is not book]
    if any(
        row.get("source") not in TELEMETRY.get(row.get("type"), ()) for row in telemetry
    ):
        raise ReportGuardRejected("Advice has an invalid telemetry citation")
    if entry.needs_log:
        spans = [row for row in telemetry if row.get("type") == "trace_span"]
        logs = [row for row in telemetry if row.get("type") == "log_cluster"]
        if len(telemetry) != 2 or len(spans) != 1 or len(logs) != 1:
            raise ReportGuardRejected(
                "Specific advice requires a span and matching log"
            )
        if not matching_log(entry, spans[0], logs[0]):
            raise ReportGuardRejected("Advice has no matching log context")
        telemetry = spans
    ids = {row["id"] for row in telemetry}
    if not any(
        signal.service == book.get("service")
        and signal.symptom == entry.symptom
        and set(signal.citations) == ids
        for signal in evidence_signals(telemetry)
    ):
        raise ReportGuardRejected("Advice has no matching telemetry signal")
