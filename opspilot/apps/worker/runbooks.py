"""Retrieve reviewed diagnostic checks using structured evidence signals."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from math import sqrt
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from opspilot.apps.worker.runbook_embeddings import cosine_scores

MIN_COSINE = 0.70
MIN_SCORE_MARGIN = 0.04

Symptom = Literal["failed_span", "error_increase", "latency_increase"]


class Runbook(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,79}$")
    service: str = Field(pattern=r"^(?:[a-z][a-z0-9-]{0,62}|\*)$")
    symptom: Symptom
    title: str = Field(min_length=1, max_length=100)
    check: str = Field(min_length=1, max_length=500)
    keywords: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)

    @property
    def needs_log(self) -> bool:
        return bool(self.examples or self.keywords)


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


def retrieval_scores(entry: Runbook, text: str) -> tuple[int, float]:
    """Rank exact phrases and normalized word-vector overlap with catalog examples."""
    words = re.findall(r"[^\W_]+", text.casefold())
    tokens = set(words)
    phrase = " " + " ".join(words) + " "
    lexical = sum(
        " " + " ".join(re.findall(r"[^\W_]+", term.casefold())) + " " in phrase
        for term in entry.keywords
    )
    similarity = 0.0
    for example in [entry.title, *entry.examples]:
        vocabulary = set(re.findall(r"[^\W_]+", example.casefold()))
        overlap = len(tokens & vocabulary)
        if overlap >= 2:
            similarity = max(similarity, overlap / sqrt(len(tokens) * len(vocabulary)))
    return lexical, similarity


def supports_passage(entry: Runbook, message: str) -> bool:
    exact, similarity = retrieval_scores(entry, message)
    dense = cosine_scores(message).get(entry.id)
    if dense is not None:
        return exact > 0 or dense >= MIN_COSINE
    return exact > 0 or similarity >= 0.65


def matching_log(entry: Runbook, span: dict, log: dict) -> bool:
    return (
        log.get("type") == "log_cluster"
        and log.get("service") == span.get("service")
        and entry.service in ("*", span.get("service"))
        and bool(span.get("trace_id"))
        and log.get("trace_id") == span["trace_id"]
        and (not log.get("span_id") or log["span_id"] == span.get("span_id"))
        and supports_passage(entry, log.get("message", ""))
    )


def select_passage(entries, signal, evidence, question):
    """Choose the next check to suggest for one symptom.

    A failed payment tells us where to look. A log from that failed request
    can tell us which guide to suggest. Keep the evidence IDs with the guide
    so the reader can see why it was suggested.
    """
    # We may see a failure without finding a useful log. Keep a general check for that case.
    fallback = next((entry for entry in entries if not entry.needs_log), None)
    # A span describes one operation in a trace. Keep only failed operations for this service.
    spans = [
        row
        for row in evidence
        if row.get("type") == "trace_span"
        and row.get("status") == "error"
        and row.get("service") == signal.service
    ]
    # Remember which ranking method to use once all the guides have been checked.
    uses_embeddings = False
    # For each guide ID, keep the guide and the evidence IDs we can cite.
    matches = {}
    # For each guide ID, keep the strongest score seen across its matching logs.
    scores = {}
    for entry in entries:
        # Skip general guides here. We already picked one as the fallback.
        if not entry.needs_log:
            continue
        # Try each failed operation because different requests can fail for different reasons.
        for span in spans:
            # Evidence mixes logs, spans and metrics. matching_log filters these rows below.
            for log in evidence:
                # Two payments can fail for different reasons at the same time.
                # A timeout on one request should never explain the other request.
                if not matching_log(entry, span, log):
                    continue
                # A short log may omit what the user was investigating. Add the question and
                # operation here, after the log itself has supported the guide.
                text = " ".join((question, span.get("operation", ""), log["message"]))
                # Look up this guide’s meaning-based score for the log alone. A missing score gives None.
                dense = cosine_scores(log["message"]).get(entry.id)
                # Count matching keyword phrases and measure shared words with the guide’s examples or title.
                exact, similarity = retrieval_scores(entry, text)
                if dense is None:
                    # Without an embedding score, keep both text scores for the two rankings below.
                    score = exact, similarity
                else:
                    # At least one guide has a usable embedding score.
                    uses_embeddings = True
                    # Exact error codes outweigh a semantic-only match. Keep the
                    # evidence dominant even if the question suggests another cause.
                    # Score the combined question, operation and log against the same guide.
                    context = cosine_scores(text)[entry.id]
                    score = (
                        # First value: count guide keywords found in the log itself.
                        retrieval_scores(entry, log["message"])[0],
                        # The user may suspect a different cause. Give the observed log
                        # more weight so that guess has only a small influence.
                        0.9 * dense + 0.1 * context,
                    )
                # Several logs may support this guide. Keep its strongest example so a weaker
                # log seen later cannot replace the evidence we show the reader.
                if entry.id not in scores or score > scores[entry.id]:
                    scores[entry.id] = score
                    # Save the exact span and log behind this score so the report can cite them.
                    matches[entry.id] = (entry, (span["id"], log["id"]))

    if uses_embeddings:
        # Sort guide IDs by their score pairs, highest first.
        ranked = sorted(scores, key=scores.get, reverse=True)
        # The first ID belongs to the highest-scoring guide.
        best = ranked[0]
        # Check for a close result only when there is a runner-up.
        if len(ranked) > 1:
            # Read the score pairs for the top two guides.
            first, second = scores[best], scores[ranked[1]]
            # A tiny lead between guides with equal keyword counts gives us little
            # reason to recommend one specific check. Use the general check instead.
            if first[0] == second[0] and first[1] - second[1] < MIN_SCORE_MARGIN:
                return fallback, signal.citations
        # Return the chosen guide together with its supporting span and log IDs.
        return matches[best]
    # Text-only ranking starts here. Each guide’s combined points start at zero.
    fused = defaultdict(float)
    # Rank the guides twice: first by keyword count (0), then by shared words (1).
    for channel in (0, 1):
        for key, score in scores.items():
            # A guide earns points only if it matched something in this ranking.
            if score[channel]:
                # Count guides with a higher score. Zero ahead means first place; ties share a rank.
                rank = 1 + sum(
                    other[channel] > score[channel] for other in scores.values()
                )
                # Keyword counts and word similarity use different scales. Combining places
                # lets both contribute without adding those raw values together.
                fused[key] += 1 / (60 + rank)
    if fused:
        # Collect every guide tied for the highest combined points.
        winners = [key for key, value in fused.items() if value == max(fused.values())]
        # Choose a specific guide only when exactly one guide wins.
        if len(winners) == 1:
            return matches[winners[0]]
    # No clear text match: return the general guide and the evidence for the original symptom.
    return fallback, signal.citations


def suggest_checks(report: dict, evidence: list[dict]) -> tuple[list[dict], list[dict]]:
    if report.get("outcome") != "completed":
        return [], []
    signals = {
        (signal.service, signal.symptom): signal
        for signal in evidence_signals(evidence)
    }
    checks, records = [], []
    collected_at = datetime.now(UTC).isoformat()
    # Keep catalog priority across services while trying service-specific and
    # shared passages together for each observed symptom.
    groups = defaultdict(list)
    for entry in CATALOG.runbooks:
        for key, signal in signals.items():
            if signal.symptom == entry.symptom and entry.service in (
                signal.service,
                "*",
            ):
                groups[key].append(entry)
    for key, passages in groups.items():
        signal = signals[key]
        entry, evidence_ids = select_passage(
            passages, signal, evidence, report.get("question", "")
        )
        if entry is None:
            continue
        citation = f"ev_runbook_{entry.id}_v{CATALOG.version}"
        if entry.service == "*":
            citation += f"_{signal.service}"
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
                "service": signal.service,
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
                "evidence_ids": [citation, *evidence_ids],
            }
        )
        if len(checks) == 2:
            break
    return checks, records
