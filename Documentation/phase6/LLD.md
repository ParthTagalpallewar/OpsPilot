# Phase 6 evaluation and observability

**Status: the fixed-window suite, instrumentation, and local release evaluation are implemented and verified.**

## Repeatable baseline

Run `uv run --extra postgres python -m evaluations.runner` from the repository root. The evaluator starts a fixture MCP server over loopback HTTP and passes a fixed question and time window to the real worker collection and report code. The fixture server follows the deployed tool signatures. Labels live in `evaluations/labels.json` and are only read by the grader. The deployed application always uses its configured telemetry backends.

The version 1 dataset has 12 cases covering checkout and dependency failures, healthy measurements, latency, sparse telemetry, source failures, unrelated flag changes, questions without a resolved service, and an untrusted log excerpt. The grader checks service selection, evidence coverage, whether attribution is appropriate, citation membership, prohibited statements, and call budgets. It emits structured JSON with case-level failures and timing and exits nonzero on regression. A separate three-case held-out partition can be run with `--partition held-out`. The attribution grader checks that the cited log and failed span share both IDs.

| First baseline | Result |
|---|---:|
| Cases passing | 12 of 12 |
| Total MCP calls | 52 |
| Total model calls | 0 |
| Median collection and report time | 34.5 ms |
| Injected missing citation | Rejected as `invalid_citation` |

Times come from the fixture process on the development machine. They represent collection and report assembly without API admission, queue wait, live backend latency, or a paid model. The CI gate runs the same deterministic cases.

## Operational measurements

With `OPSPILOT_TRACING=otlp`, the API and worker send spans and metrics through the configured Collector. Compose defaults to the Demo's published OTLP HTTP port. The same exporter and instrumentation paths run in development and production. API intake, worker execution and claim, MCP calls, model calls, and report generation have separate spans. Stage histograms record elapsed time in seconds. Exception payloads and request bodies are excluded from these instruments.

A claim records initial queue wait separately from execution. The worker samples the count and oldest age of eligible jobs from PostgreSQL. Multiple workers observe the same queue. Dashboards should use the maximum across worker instances for these gauges. Job result counters distinguish retrying and terminal outcomes. The model adapter records reported input and output token counts when the provider returns them.

## Two-worker workload

Two workers drained a backlog of 24 jobs using disposable PostgreSQL and the fixture MCP server. One metrics response was delayed by 400 ms in each of the two repetitions. Backend-unavailable cases were included in the same batch. Both workers made progress and all runs completed on their first claim.

| Measurement | Result |
|---|---:|
| Claims by worker | 11 and 13 |
| Drain time | 3.44 s |
| Observed throughput | 6.97 jobs/s |
| Request age at claim for the slow traced run | 1.86 s |
| Slowest MCP call in that trace | 416 ms |
| Total worker time for that run | 589 ms |
| Report assembly in that trace | <1 ms |

The trace separates time waiting for a worker from time spent in the tool. These results describe this fixed fixture workload and development machine.

## Comparing candidates

Capture each candidate as JSON using `python -m evaluations.runner --candidate <version>`. Use `--use-model` to exercise the configured HTTP model adapter. Compare the resulting files with `python -m evaluations.compare baseline.json candidate.json`. Compare fixture versions before interpreting differences. When the provider returns usage, the candidate file includes input and output token counts. The deterministic CI gate requires all labeled cases to pass.

On the same 12 cases, the rules-only and HTTP model fixture candidates both passed. Each used 52 MCP calls. The fixture candidate made two model calls, returned 360 input tokens and 16 output tokens, and introduced no graded regressions. At the explicitly supplied example rates the estimator returned `0.000392 USD`. This checks the arithmetic and comparison path and represents no provider spend.

## Pinned release comparison and thresholds

The three local release image IDs were evaluated with the same mounted version 1 fixtures. RC1 passed 12 of 12 with a median collection time of 194 ms. RC2 passed 12 of 12 with a median of 206 ms. RC3 passed 12 of 12 with a median of 187 ms. Each used 52 MCP calls and zero model calls. Comparison found no new graded errors. The image IDs and recovery drills are in the Phase 7 release record.

The deterministic release gate is 12 of 12, zero invalid citations, zero unauthorized reads, and tool/model counts within the persisted limits. A claim-loss drill must complete within the configured lease plus 15 seconds for replacement processing under the local fixture load. A six-job interruption drill must drain within 60 seconds after the MCP service resumes. Those rehearsal thresholds are for this workload and are not a production service-level objective.

A live provider selection can be evaluated through the same runner with `--use-model`, a pinned model identifier, the held-out partition, and explicit input/output prices. No live provider was selected for this rehearsal.
