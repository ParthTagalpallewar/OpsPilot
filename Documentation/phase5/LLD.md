# Phase 5 bounded language planning

The worker tries catalog and intent rules first. If those rules cannot identify a service, the worker can send a redacted, length-limited question, the saved windows, and the catalog to the configured model. A typed response may select a catalog service and supported metric intent, or abstain.

```mermaid
flowchart LR
    Q[Saved question] --> T[Deterministic triage]
    T -->|Ambiguous| G[Structured model adapter]
    T -->|Service and intent| C[Collect via MCP]
    G -->|Validated catalog choice| C
    C -->|Evidence gap or model selected the service| F[Bounded follow-up]
    F -->|Validated unused check| C
    C --> R[Render from evidence]
    F --> R
    R --> P[Save under the active claim]
```

## Contracts and boundaries

- `ModelGateway` is the worker's port. `ChatModelGateway` implements the same HTTP protocol in each environment. Configure the full completion URL with `OPSPILOT_MODEL_ENDPOINT`, its model name with `OPSPILOT_MODEL`, and a bearer token with `OPSPILOT_MODEL_TOKEN` when required. If the endpoint is absent or fails, the worker keeps the deterministic result. A question without a resolvable service receives an explicit unsupported response.
- The model can choose an unused numbered metric check from options constructed from the selected service and observed failed dependencies. The worker supplies the saved windows and the MCP server builds the backend query. Each run allows up to two refinement rounds and stops on a repeated or invalid choice, no new evidence, or budget exhaustion.
- The refinement context includes summarized measurements, service IDs, and log counts. Log messages and arbitrary tool responses stay outside model context. The browser renders found text as text.
- If a complex report already used the model and retains a model slot, optional synthesis selects the display order of existing findings. The model receives numbered descriptors and cannot supply prose or citations. Every returned index must identify a finding whose evidence belongs to the current report. Invalid choices keep the deterministic order.
- PostgreSQL migration `003_phase5_budget.sql` limits the entire run to 12 MCP calls and three model calls. A claimed worker reserves each call in a transaction before network I/O. The first reservation establishes a 180-second deadline using the database clock. Retries retain consumed slots and the deadline. The report records the counts and stop reason. Safe progress events record rejected proposals and budget stops.
- The API runtime requires a bearer credentials file in every environment. Operator and reviewer tokens can read runs only for their own principal. Only operator tokens can submit, revise, or cancel. Chat attaches the bearer token to its requests, including the resumable progress stream and evidence viewer. A user reenters their token on reload.

## Verification

Used the real PostgreSQL job store and MCP-over-HTTP against the local Demo. A checkout question completed with zero model calls. A question about placing orders used the configured HTTP adapter against a deterministic model fixture. A repeated follow-up was rejected after the third model call. A fabricated finding ID was rejected. The model fixture received a redacted question. A second authenticated principal received 404 for the run, event stream, and evidence. A replacement worker inherited 12 consumed tool slots and produced a budget-stop report without another telemetry call.

The model fixture exercises the production adapter and validation protocol. Provider-specific model quality, latency, and cost are Phase 6 evaluation work.
