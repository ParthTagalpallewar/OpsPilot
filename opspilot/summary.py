"""Render a saved, evidence-cited investigation report as Markdown."""

import re

MARKUP = re.compile(r"([\\`*_\[\]<>|#~])")
BULLET = re.compile(r"^([-+])")
NUMBERED = re.compile(r"^(\d+)([.)])")


def text(value) -> str:
    # Statements can quote telemetry or model output, so they stay on one line
    # and cannot open links, HTML, headings, lists, or table cells.
    escaped = MARKUP.sub(r"\\\1", " ".join(str(value).split()))
    return NUMBERED.sub(r"\1\\\2", BULLET.sub(r"\\\1", escaped))


def code(value) -> str:
    return f"`{str(value).replace('`', '')}`"


def citations(evidence_ids: list[str]) -> str:
    return ", ".join(code(evidence_id) for evidence_id in evidence_ids)


def hypothesis_lines(hypothesis: dict) -> list[str]:
    return [
        text(hypothesis["statement"]),
        "",
        f"- Confidence: {text(hypothesis['confidence'])}",
        f"- Recommended check: {text(hypothesis['recommended_check'])}",
        f"- Evidence: {citations(hypothesis['evidence_ids'])}",
    ]


def payment_findings(report: dict) -> tuple[list[str], set[str]]:
    lines = []
    covered = set()
    rates = {}
    for record in report["evidence"]:
        if (
            record.get("type") == "log_cluster"
            and (record.get("message") or "").strip()
        ):
            count = record.get("count", 1)
            label = "log entry" if count == 1 else "log entries"
            lines.append(
                f"- {text(record['message'])} "
                f"({count} {text(record.get('severity', 'payment'))} {label}, "
                f"{code(record['id'])})"
            )
            covered.add(record["id"])
        if record.get("metric") == "payment_failure_percent":
            rates[record.get("phase")] = record

    rate_rows = []
    for phase, label in (("baseline", "Before alert"), ("fault", "Incident window")):
        record = rates.get(phase)
        if record and record.get("mean") is not None:
            rate_rows.append(
                f"| {label} | {record['mean']:.2f}% | {code(record['id'])} |"
            )
            covered.add(record["id"])
    if rate_rows:
        lines += [
            "",
            "### Payment failure rate",
            "",
            "| Window | Mean sampled rate | Evidence |",
            "|---|---:|---|",
            *rate_rows,
        ]
    return lines, covered


def render_markdown(report: dict, *, title: str | None = None) -> str:
    lines = [
        f"# Incident report: {text(report['scenario'])} ({text(report['service'])})"
    ]
    if title:
        lines += ["", f"**Incident:** {text(title)}"]
    if report.get("as_of"):
        lines += ["", f"> Evidence visible as of {text(report['as_of'])}."]
    payment = report["scenario"] == "payment-failure"
    covered = set()
    if payment:
        findings, covered = payment_findings(report)
        if findings:
            lines += ["", "## Findings", "", *findings]

    hypothesis = report["hypothesis"]
    if hypothesis:
        lines += ["", "## Leading hypothesis", "", *hypothesis_lines(hypothesis)]
    others = [item for item in report["hypotheses"] if item != hypothesis]
    if others:
        lines += ["", "## Other hypotheses", ""]
        lines += [
            f"- Rank {item['rank']}: {text(item['statement'])} "
            f"Evidence: {citations(item['evidence_ids'])}"
            for item in others
        ]

    sections = (
        (
            "Observations",
            [
                claim
                for claim in report["observations"]
                if not (
                    len(claim["evidence_ids"]) == 1
                    and claim["evidence_ids"][0] in covered
                    and (
                        claim["statement"].startswith("Captured ")
                        or "mean sampled Payment failure rate was" in claim["statement"]
                    )
                )
            ],
        ),
    )
    for heading, claims in sections:
        claims = [claim for claim in claims if (claim.get("statement") or "").strip()]
        if claims:
            lines += ["", f"## {heading}", ""]
            lines += [
                f"- {text(claim['statement'])} ({citations(claim['evidence_ids'])})"
                for claim in claims
            ]

    explanation = report.get("model_explanation")
    if (
        explanation
        and explanation.get("status") == "generated"
        and explanation.get("statement")
    ):
        lines += ["", "## Model explanation", ""]
        lines.append(
            f"{text(explanation['statement'])} "
            f"({citations(explanation['evidence_ids'])}; "
            f"model {text(explanation['model'])})"
        )

    if (report.get("limitation") or "").strip() and not (
        payment
        and covered
        and report["limitation"] == "The mean of sampled rates is a window summary."
    ):
        lines += ["", "## Limitation", "", text(report["limitation"])]
    evidence = [record for record in report["evidence"] if record["id"] not in covered]
    if not evidence:
        return "\n".join(lines) + "\n"
    lines += ["", "## Evidence", "", "| ID | Kind | Source |", "|---|---|---|"]
    lines += [
        f"| {code(record['id'])} | {code(record.get('type') or record.get('metric'))} "
        f"| {code(record.get('source', '-'))} |"
        for record in evidence
    ]
    return "\n".join(lines) + "\n"
