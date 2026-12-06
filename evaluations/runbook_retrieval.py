"""Check the real local encoder on positive, paraphrased and unrelated logs."""

from opspilot.apps.worker.runbook_embeddings import available_index
from opspilot.apps.worker.runbooks import suggest_checks

CASES = (
    (
        "shipping",
        "The upstream server never replied before the deadline",
        "service-response-timeout",
    ),
    ("payment", "Issuer rejected the transaction", "payment-charge-decline"),
    ("payment", "Card validation failed.", "payment-charge-errors"),
    ("payment", "Unknown failure", "payment-charge-errors"),
    ("shipping", "Cache occupancy at 40 percent", None),
    ("shipping", "ETIMEDOUT", "service-response-timeout"),
)


def main():
    if not available_index():
        raise SystemExit("Build the runbook embedding index before this evaluation.")
    passed = 0
    for service, message, expected in CASES:
        span = dict(
            id="s", type="trace_span", service=service, trace_id="t", status="error"
        )
        log = dict(
            id="l", type="log_cluster", service=service, trace_id="t", message=message
        )
        _, books = suggest_checks(
            {
                "outcome": "completed",
                "question": f"Why did {service} fail?",
                "incident": ["start", "end"],
            },
            [span, log],
        )
        selected = books[0]["runbook_id"] if books else None
        passed += selected == expected
        print(f"{service}: {message} -> {selected} (expected {expected})")
    print(f"{passed}/{len(CASES)} labeled cases passed")
    return int(passed != len(CASES))


if __name__ == "__main__":
    raise SystemExit(main())
