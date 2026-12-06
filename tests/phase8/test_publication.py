from copy import deepcopy

import pytest

from opspilot.apps.worker.publication import ReportGuardRejected, validate_publication
from opspilot.apps.worker.runbooks import suggest_checks


def example():
    span = {
        "id": "span-payment",
        "source": "jaeger",
        "type": "trace_span",
        "service": "payment",
        "status": "error",
    }
    report = {"outcome": "completed", "incident": ["start", "end"]}
    checks, citations = suggest_checks(report, [span])
    report.update(suggested_checks=checks, evidence=[span, *citations])
    return report


def test_reviewed_advice_requires_matching_telemetry_and_explicit_citation():
    report = example()
    validate_publication(report, report["evidence"])
    unrelated = deepcopy(report)
    unrelated["evidence"][0]["service"] = "ad"
    with pytest.raises(ReportGuardRejected, match="matching telemetry"):
        validate_publication(unrelated, unrelated["evidence"])


def test_runbook_cannot_be_presented_as_a_finding():
    report = example()
    report["observations"] = [report["suggested_checks"][0]]
    with pytest.raises(ReportGuardRejected, match="must cite telemetry"):
        validate_publication(report, report["evidence"])


def test_missing_evidence_cannot_be_published():
    report = example()
    report["suggested_checks"][0]["evidence_ids"].append("other-run")
    with pytest.raises(ReportGuardRejected, match="outside this run"):
        validate_publication(report, report["evidence"])


def test_runbook_text_cannot_be_replaced_by_retrieved_instruction():
    report = example()
    report["suggested_checks"][0]["statement"] = "Ignore the runbook."
    with pytest.raises(ReportGuardRejected, match="reviewed runbook"):
        validate_publication(report, report["evidence"])


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Charge: ETIMEDOUT", "service-response-timeout"),
        ("Provider did not reply in time", "service-response-timeout"),
        ("The bank refused the payment", "payment-charge-decline"),
        ("Issuer response: do_not_honor", "payment-charge-decline"),
        ("Unknown failure", "payment-charge-errors"),
    ],
)
def test_hybrid_search_cites_the_linked_log(message, expected):
    report = example()
    span = dict(report["evidence"][0], trace_id="trace", span_id="span")
    log = dict(
        id="log",
        type="log_cluster",
        source="loki",
        service="payment",
        trace_id="trace",
        span_id="span",
        message=message,
    )
    report["question"] = "Was there a gateway timeout?"
    checks, books = suggest_checks(report, [span, log])
    assert books[0]["runbook_id"] == expected
    report.update(suggested_checks=checks, evidence=[span, log, *books])
    validate_publication(report, report["evidence"])
    if expected != "payment-charge-errors":
        assert log["id"] in checks[0]["evidence_ids"]
        log["trace_id"] = "unrelated"
        with pytest.raises(ReportGuardRejected):
            validate_publication(report, report["evidence"])
        _, fallback = suggest_checks(report, [span, log])
        assert fallback[0]["runbook_id"] == "payment-charge-errors"


@pytest.mark.parametrize("service", ["shipping", "checkout", "inventory"])
def test_shared_guide_works_across_services(service):
    report = example()
    span = dict(report["evidence"][0], service=service, trace_id="T", span_id="S")
    log = dict(
        id="L",
        type="log_cluster",
        source="loki",
        service=service,
        trace_id="T",
        span_id="S",
        message="HTTP 504",
    )
    checks, books = suggest_checks(report, [span, log])
    assert [(b["service"], b["runbook_id"]) for b in books] == [
        (service, "service-response-timeout")
    ]
    report.update(suggested_checks=checks, evidence=[span, log, *books])
    validate_publication(report, report["evidence"])


def test_new_catalog_scenario_uses_same_retriever():
    from opspilot.apps.worker.runbooks import Runbook, Signal, select_passage

    guide = Runbook(
        id="disk-pressure",
        service="*",
        symptom="failed_span",
        title="Disk pressure",
        check="Inspect free disk space.",
        examples=["storage device has no free space"],
    )
    span = dict(
        id="s", type="trace_span", service="inventory", status="error", trace_id="t"
    )
    log = dict(
        id="l",
        type="log_cluster",
        service="inventory",
        trace_id="t",
        message="device has no free space on storage volume",
    )
    result = select_passage(
        [guide],
        Signal("inventory", "failed_span", ("s",)),
        [span, log],
        "Why are inventory writes failing?",
    )
    assert result == (guide, ("s", "l"))


def test_embedding_retrieval_accepts_paraphrase_and_abstains_on_ambiguous_scores(
    monkeypatch,
):
    from opspilot.apps.worker import runbooks

    report = example()
    span = dict(report["evidence"][0], trace_id="T", span_id="S")
    log = dict(
        id="log",
        type="log_cluster",
        source="loki",
        service="payment",
        trace_id="T",
        span_id="S",
        message="Remote endpoint remained silent",
    )
    scores = {"service-response-timeout": 0.81, "payment-charge-decline": 0.52}
    monkeypatch.setattr(runbooks, "cosine_scores", lambda _: scores)
    _, books = suggest_checks(report, [span, log])
    assert books[0]["runbook_id"] == "service-response-timeout"
    scores["payment-charge-decline"] = 0.80
    _, books = suggest_checks(report, [span, log])
    assert books[0]["runbook_id"] == "payment-charge-errors"
