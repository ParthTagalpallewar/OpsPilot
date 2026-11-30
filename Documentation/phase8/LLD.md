# Phase 8 cited runbooks and shadow evaluation

OpsPilot attaches up to two relevant runbook excerpts when the current investigation shows a matching symptom. Each recommendation cites a versioned runbook and the telemetry that triggered it. The browser shows recommendations under **Suggested checks**, separately from findings and possible explanations.

## Deployment and ownership

The OpsPilot worker reads a reviewed catalog bundled in the same application image in every environment. The catalog and scoring code require no additional service or credentials. The existing PostgreSQL evidence table stores the cited excerpt with the run. Increment the catalog version when editing a runbook, its eligibility, or its priority. Catalog order is the priority order. Existing reports retain their saved excerpts. The OpenTelemetry Demo repository supplies telemetry through the existing MCP tools.

## Retrieval and publication

A runbook matches a catalog service and a typed symptom. The selector uses measured error or latency increases and failed spans in the current report. Healthy and unsupported runs have no suggested checks. The selector never reads question or log text to decide which playbook to attach. A runbook applies to future investigation steps and does not establish an incident cause or authorize an operation.

At publication, the worker validates citation membership and separates runbook citations from observational and causal citations. It verifies that each suggested check cites its runbook and at least one telemetry record for the same service. Bound advice and excerpts before writing. The chat renders both as plain text.

## Shadow evaluation

Run the candidate in a separate evaluation process against the same fixed MCP fixtures as the released baseline. Use opt-in model configuration only with the synthetic dataset. The evaluator holds both outputs apart, compares per-case grades, model/tool calls, and timing, and fails on newly introduced failures. Evaluation creates no jobs or production reports. CI runs the paired mode over the whole suite. Use `--partition held-out` to review the held-out cases separately.

## Acceptance

Evaluate a checkout trace with an errored Payment span, an Ad latency increase, healthy traffic, an unrelated flag, a missing source, and a log that attempts to direct the model. Verify the exact expected runbook IDs and their supporting citations. Inject an invalid citation and a crossing between advice and a finding and check rejection. Compare deterministic output with and without runbooks on the same held-out fixtures and retain the original telemetry and conclusions.


## Verification results

- Five reviewed runbooks shipped in the local `opspilot:phase8-local` image.
- Both arms passed all 12 cases and made 52 MCP calls each, with zero model calls. The runbook arm produced 11 expected suggestions. There were no labeled regressions.
- The actual worker saved two suggestions for a failed checkout in disposable PostgreSQL. The authenticated API opened their saved evidence. Healthy checkout saved no suggestions. A second principal received 404 for the cited runbook.
- Four publication regression tests exercise missing evidence, advice used as a finding, unrelated telemetry, and replaced runbook text. The full test suite passed 24 tests.
- Shadow evaluation used identical synthetic telemetry fixtures. A deployment can opt into an HTTP model for the candidate with `--use-model` and the usual model configuration. This phase did not sample live investigation traffic or call a paid provider.
