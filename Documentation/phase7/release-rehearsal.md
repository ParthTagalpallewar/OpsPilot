# OpsPilot 0.1.0 local release rehearsal

The rehearsal used the shared four-service Compose manifest and two worker replicas. The databases, example credentials, and flag Configurator copy were isolated from the existing Demo. The running Demo supplied Prometheus, Jaeger, OpenSearch, and the OTLP Collector.

| Component | Rehearsed version |
|---|---|
| RC1 local image ID | `sha256:e9e434b902bd336bc876198f74bca9cf5979a259bf65f1ba2476f1652b49d526` |
| RC2 local image ID | `sha256:ddbda4e6ac091f13a2543b06bad6310cb32e4df1630544fd5fec5c764beb009b` |
| RC3 local image ID | `sha256:312242952519450219312f80bfdea7fc51daccc42dbe8026a056691f4aef6806` |
| Database | PostgreSQL 17, digest pinned in Compose |
| Telemetry producer | OpenTelemetry Demo base `155d637d` with the Phase 4 audit hook |
| Evaluator | Fixture version 1 and planning contract version 1 |
| Model | Deterministic candidate checks, HTTP model fixture, and unreachable endpoint drill |

## Results

- All three release images passed 12 of 12 fixed-window cases. The grader found no new errors or invalid citations. The suite used 52 MCP calls per image. The median times were 194 ms for RC1, 206 ms for RC2, and 187 ms for RC3 inside Docker, excluding queue wait.
- Authenticated intake used request time when the question omitted a timestamp. A different principal received 404 for the report, event stream, and evidence. Unauthenticated report reads received 401.
- A restored database retained a completed report and citation. A pending job resumed and completed in the restore project.
- An interrupted claim completed on a second attempt 10.21 seconds after the worker was killed, using a 10-second lease for that drill. The original job retained one terminal report. Terminating the worker listener database session was followed by successful processing of a new job.
- Six jobs were accepted during a 12-second MCP interruption. All completed within 4.91 seconds after MCP resumed. Two jobs retried and four completed on the first attempt.
- When Jaeger was unreachable, the report retained Prometheus evidence and identified the trace gap. An unreachable model endpoint gave a bounded fallback.
- Jaeger showed claim, worker, MCP call, and report assembly spans from the running OpsPilot worker. Prometheus exposed nine OpsPilot operational metric series.

- A fresh browser submitted “Why did checkout fail?” without a timestamp on RC2. It displayed the saved time window and streamed progress. The fault was generated with three synthetic invalid-card checkouts. A temporary Configurator recorded a nearby payment flag edit independently. The browser opened the audit event and failed Payment span as separate evidence. OpenSearch and Jaeger independently confirmed the event ID and matching warning. The report scoped its explanation to the sampled failures. The broad metrics comparison remained at 0% in both windows. Revising to a healthy interval produced 0% with no possible explanation section.

- RC3 passed a live metrics smoke run. Its PostgreSQL notification wait checks for shutdown between notification waits without querying the database more frequently. Both idle worker containers stopped in 0.64 seconds.

These are local measurements for the stated workload. A production rollout can use the same manifest with the registry digest, site-specific credentials and URLs, and the chosen replica count. The rehearsed images are local and have not been pushed to a registry. A deployment using a live model should verify the chosen provider and current prices with the held-out evaluator before enabling that integration.

## Follow-up audit rehearsal

The shared Compose manifest ran `opspilot:audit-closure-rc2` with PostgreSQL, API and chat, MCP, and two workers. The local image ID was `sha256:251f4bbad941ac9292019da90da15403804780693c9ff105c6410ab41f04c14f`.

- Fixture version 2 passed all 14 cases in both the baseline without runbooks and the candidate with runbooks. The suite includes overlapping failures, a focused trace search, and a Jaeger timeout.
- An authenticated Ad investigation used live Demo Prometheus, completed with five evidence records, and used zero model calls. The saved report and API response redacted a synthetic credential in the question.
- Ruff and all 27 repository tests passed.
