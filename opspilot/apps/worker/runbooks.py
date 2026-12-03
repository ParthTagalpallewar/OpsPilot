"""Retrieve reviewed diagnostic checks using structured evidence signals."""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Symptom = Literal["failed_span", "error_increase", "latency_increase"]


class Runbook(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,79}$")
    service: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    symptom: Symptom
    title: str = Field(min_length=1, max_length=100)
    check: str = Field(min_length=1, max_length=500)


class RunbookCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: int = Field(ge=1)
    runbooks: list[Runbook] = Field(min_length=1, max_length=100)


@dataclass(frozen=True)
class Signal:
    service: str
    symptom: Symptom
    citations: tuple[str, ...]


def _catalog() -> RunbookCatalog:
    document = Path(__file__).parents[2] / "runbooks.json"
    catalog = RunbookCatalog.model_validate_json(document.read_bytes())
    if len({entry.id for entry in catalog.runbooks}) != len(catalog.runbooks):
        raise ValueError("Runbook IDs must be unique")
    return catalog


CATALOG = _catalog()


def evidence_signals(records: list[dict]) -> list[Signal]:
    signals = {}
    measurements = {}
    for record in records:
        service = record.get("service")
        if record.get("type") == "trace_span" and record.get("status") == "error":
            signals.setdefault(
                (service, "failed_span"),
                Signal(service, "failed_span", (record["id"],)),
            )
        elif record.get("type") == "metric_observation":
            metric_name = record.get("metric_name")
            if metric_name in {"request_error_rate", "latency_p95"}:
                measurements.setdefault((service, metric_name), {})[record["phase"]] = (
                    record
                )
    for (service, metric_name), windows in measurements.items():
        baseline, incident = windows.get("baseline"), windows.get("incident")
        if baseline is None or incident is None:
            continue
        before, after = baseline["value"], incident["value"]
        symptom = (
            "latency_increase" if metric_name == "latency_p95" else "error_increase"
        )
        if after > before * (1.2 if symptom == "latency_increase" else 1):
            signals[service, symptom] = Signal(
                service, symptom, (baseline["id"], incident["id"])
            )
    return list(signals.values())


def suggest_checks(report: dict, evidence: list[dict]) -> tuple[list[dict], list[dict]]:
    if report.get("outcome") != "completed":
        return [], []
    signals = {
        (signal.service, signal.symptom): signal
        for signal in evidence_signals(evidence)
    }
    checks, records = [], []
    collected_at = datetime.now(UTC).isoformat()
    for entry in CATALOG.runbooks:
        signal = signals.get((entry.service, entry.symptom))
        if signal is None:
            continue
        citation = f"ev_runbook_{entry.id}_v{CATALOG.version}"
        records.append(
            {
                "id": citation,
                "type": "runbook_excerpt",
                "source": "runbook",
                "operation_name": "suggest_check",
                "title": entry.title,
                "excerpt": entry.check,
                "runbook_id": entry.id,
                "runbook_version": CATALOG.version,
                "service": entry.service,
                "symptom": entry.symptom,
                "window_start": report["incident"][0],
                "window_end": report["incident"][1],
                "collected_at": collected_at,
            }
        )
        checks.append(
            {
                "statement": entry.check,
                "runbook_evidence_id": citation,
                "evidence_ids": [citation, *signal.citations],
            }
        )
        if len(checks) == 2:
            break
    return checks, records
