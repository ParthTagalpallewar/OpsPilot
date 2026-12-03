# Understand OpsPilot, one question at a time

> **“Why did checkout fail 20 minutes ago?”**

Keep this question in mind as you read. You will follow it from the chat box to a saved report. Then you will work backwards from one sentence in the report to the numbers behind it.

You can read this guide in three sittings.

| Sitting | Steps | What you will do |
|---|---|---|
| First | 1–3 | Meet the parts and read a small example with a known answer. |
| Second | 4–7 | Follow the question through the code and back to the browser. |
| Third | 8–10 | Explore failures, try a live investigation, and learn the later features. |

Use the [folder map](#folder-map) to find a file as you read.

---

## Step 1 · Meet the shop and the investigator

Imagine a customer presses **Place order** and sees an error. You are the engineer looking after the shop. Was this one unlucky customer? Did many orders fail? Where did the trouble start?

Two projects in your workspace help you answer those questions.

| Project | Its job |
|---|---|
| **OpenTelemetry Demo** | Runs the example shop. As people use the shop, its services produce numbers and messages about what happened. This data is called **telemetry**. |
| **OpsPilot** | Takes your question, reads telemetry for the right service and time, and saves a report with links to the evidence. |

A **service** is a program that handles part of the shop’s work. Checkout and payment are two examples. One customer order can pass through several services.

**Open the project.** Start in the folder that contains the OpsPilot README. Inside it, there is another folder named `opspilot`. That inner folder contains the Python application. Read the introduction and **Ask through the chat UI** in the [project README](../README.md).

> **Pause here.** Which project would you look at to learn how the shop works? Which would you open to learn how a question becomes a report?

---

## Step 2 · Meet the four parts of OpsPilot

| Part | Its job in one sentence |
|---|---|
| **API** | Receives the question from the browser and gives the browser an investigation ID, like a ticket number. |
| **PostgreSQL** | Stores the question, waiting work, progress, evidence, and finished report. |
| **Worker** | Picks up waiting work in the background and carries out the investigation. |
| **MCP server** | Gives the worker a set of tools for reading telemetry from the shop’s data sources. MCP stands for Model Context Protocol. |

Read the picture from the top. Each arrow shows one action.

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as API
    participant D as PostgreSQL
    participant W as Worker
    participant T as MCP tools
    B->>A: Ask about checkout
    A->>D: Save question and waiting job
    A-->>B: Return investigation ID
    W->>D: Claim a waiting job
    W->>T: Ask for checkout data
    T-->>W: Return evidence or explain what is missing
    W->>D: Save evidence and report
    B->>A: Request the result by ID
    A->>D: Read the saved result
    A-->>B: Show the report
```

**Why have both a worker and a database?** The worker does the work. The database remembers it. When you refresh the chat page, the investigation ID stays in the URL. The API uses it to find the saved investigation.

> **Pause here.** Point to the moment when the browser gets a ticket number. What work is still left at that moment?

---

## Step 3 · Read a tiny investigation with a known answer

Open the [worker report test](../tests/phase1/test_worker_report.py). Find `test_report_compares_rates_and_cites_both_windows`. A **test** gives the program an example and checks the answer. You can read this one without running anything.

1. Find `run`. It says what the engineer asked and which times to examine.
2. Find `collection`. This is the prepared evidence used in the test.
3. Find `build_report`. This function takes the question and the evidence and makes a report.
4. Find the lines that begin with `assert`. Each says something that must be true for the test to pass.

| Period in this test | Share of checkout requests that failed | Saved evidence ID |
|---|---|---|
| 10:00–10:10, the earlier period | 1% | `ev-base` |
| 10:10–10:20, the period under investigation | 8% | `ev-incident` |

Read those rows as a sentence. **“The checkout error rate increased from 1% to 8%.”** Both rows matter. An 8% reading alone tells you the later rate. The earlier reading lets you say it *increased*.

These are example numbers. They tell us failures became more common in the test. To explain what caused those failures, we would need more evidence.

> **Good place to stop for today.** Close the test and explain the sentence in your own words. If someone asks “Where did those numbers come from?”, which two IDs would you show them?

---

## Step 4 · Follow the question into the database

Go through these files in order. Use your editor’s Find command for the word or address shown.

1. **Start at the chat box.** Find `/v1/chat` in the chat page. This is the address the browser sends your question to. [Chat page](../opspilot/apps/api/static/index.html)
2. **Find the receiving end.** Search for the same address in the API code. The reply is `202 Accepted`. That means the system accepted the work. The worker can finish it later. [API code](../opspilot/apps/api/main.py)
3. **Turn words into times.** Find `resolve_window`. It reads “20 minutes ago” and works out which records to ask for. Without a time in the question or a separate time supplied by the user, it uses the time the request arrived as its starting point. [Time calculation](../opspilot/time_window.py) · [Time examples](../tests/phase1/test_time_window.py)
4. **Find what gets saved.** Follow the API’s call into the database code. An **investigation** describes what the user wants to know. A **job** is the work a worker can pick up. [Database code](../opspilot/investigations.py)

**Picture the time calculation.** Suppose the question arrives at **10:40**. “20 minutes ago” points to **10:20**. The default calculation asks for 15 minutes before that point and 5 minutes after it. It compares this period with the same amount of time immediately before it.

```text
09:45                 10:05            10:20     10:25          10:40
  |------ baseline ------|------ incident ---------|              |
  earlier comparison     start        time named   end       question arrives
```

For a question about *right now*, the code also leaves time for fresh data to arrive. The short example in Step 3 supplies its own windows directly to the report builder.

> **Pause here.** A teammate asks what “baseline” means. Can you show them the earlier period on the picture and explain why it is there?

---

## Step 5 · Watch the worker decide what to check

Open the [worker code](../opspilot/apps/worker/main.py). Find `process_one`. Follow one job, starting at `claim_next`. To **claim** a job means that a worker takes responsibility for doing it.

### How OpsPilot reads a question

Read the question once as an engineer, then follow the clues the code uses.

```text
“Why did checkout fail 20 minutes ago?”
  “checkout”       → Which service? Checkout.
  “20 minutes ago” → When? Count back from the time the API received it.
  “fail”           → After comparing error rates, look inside individual requests.
```

**When did it happen?** The API works this out before the worker starts. In the Step 4 example, the question arrives at 10:40, so “20 minutes ago” points to 10:20. The worker receives the two saved windows, 09:45–10:05 and 10:05–10:25. The API recognizes phrases like “2 hours ago” and dates written like `2026-11-30T10:20:00Z`. A time supplied separately takes priority. If the question only says “a little while ago” and no separate time was supplied, the API uses the arrival time. [Time rules](../opspilot/time_window.py)

**Which service?** The worker looks up names in the service catalog. An *alias* is another name for the same service. For example, “check-out” and “check out service” both match checkout. “Charge service” matches payment. Capital letters do not change the match. [Service names](../opspilot/service_catalog.json) · [Name matching](../opspilot/catalog.py)

**What should we measure?** The planner collects the metric names that match the question in the order below. For example, “Is payment slow and are errors rising?” selects both latency and error rate. If the question matches no metric words, the planner starts with error rate. If a service supports none of the selected metrics, the worker uses the first metric listed for that service. [Planner rules](../opspilot/apps/worker/planner.py)

| Order | Words the worker looks for | What the worker measures |
|---|---|---|
| 1 | slow, latency, response time, taking too long, sluggish | `latency_p95`. Imagine lining up 100 request times from fastest to slowest. This is roughly the time at position 95. |
| 2 | traffic, request volume, request rate, throughput | `request_rate`. How many requests arrive per unit of time? |
| 3 | fail, error, down, outage, broken, unavailable, not working | `request_error_rate`. What share of requests failed? |

Try comparing **“How is checkout?”** with **“Why did checkout fail?”** Both start with the error rate. In the first question it is the default, and in the second, “fail” selects it. That word also tells the worker to search for traces after reading the metrics. A trace shows the path of one request. For the first question, the worker uses the metric results to decide whether to look deeper. [Worker tests](../tests/phase1/test_worker_report.py)

**When does a language model help?** If the rules cannot build a plan and a model is configured, the worker asks it to choose a service and a measurement from the catalog. Python checks the answer against the catalog. If there is still no valid choice, OpsPilot records that it could not match the question and skips the telemetry queries. For our checkout example, the rules already supply the plan. [Worker decision](../opspilot/apps/worker/orchestrator.py) · [Model answer checks](../opspilot/apps/worker/language.py)

> **Pause here.** For the checkout question, finish this sentence aloud. “Look at ___, measure ___, and compare ___ with ___.”

---

## Step 6 · Learn to read three kinds of evidence

| Kind | Picture it this way | What it can tell you |
|---|---|---|
| **Metric** | A number for a group of requests | “How common were checkout failures?” Prometheus holds these measurements. |
| **Trace** | The path of one request through the shop | “Which services handled this request, and where did an error appear?” The project reads traces from Jaeger. |
| **Log** | A message written by a service | “What did the service record while handling this request?” The project can read logs from OpenSearch or Loki. |

```text
Many checkout requests      One failed request       Messages for that request
       METRIC          →           TRACE         →             LOGS
   How widespread?           Where did it go?          What did it record?
```

The worker starts with metrics. When the question or the findings call for a closer look, it can search for traces. A **trace ID** is a label for one request’s journey. The worker can use that label to look for messages from the same journey.

**Follow one tool call.** Open the worker’s collection code and the MCP server code side by side. Find `query_metrics` in both. On the worker side, look for what it asks. On the server side, look for how the data is retrieved. Repeat with `search_traces` and `search_logs`. [Worker collection code](../opspilot/apps/worker/orchestrator.py) · [MCP tools](../opspilot/apps/mcp/main.py)

**Try the small demo.** From the OpsPilot repository folder containing `pyproject.toml`, run the command below with `uv` installed. It uses prepared data, so you can try it before setting up PostgreSQL or the shop.

```bash
uv run python -m examples.phase3_mcp_demo.client "Why did checkout fail?"
```

> **Pause here.** Find one detail in the output about many requests. Then look for a detail about just one request. Which kind of evidence gave you each detail?

---

## Step 7 · Follow one sentence back to its evidence

Start with the sentence from Step 3. Imagine a teammate reads it and asks, “How can I check that?”

```text
“The checkout error rate increased from 1% to 8%.”
             │                         │
             ├── ev-base     → earlier checkout error rate of 1%
             └── ev-incident → later checkout error rate of 8%
```

1. **Build the sentence.** The report builder uses the measurements and attaches the evidence IDs to the finding. [Report builder](../opspilot/apps/worker/reporting.py)
2. **Check and save it.** Near the end of `process_one`, find `validate_publication`, then `store.complete`. The worker checks the report’s evidence references and saves the report and evidence. [Worker](../opspilot/apps/worker/main.py)
3. **Read it in the browser.** The API can return the investigation by ID. It can also return a single evidence record belonging to that investigation. The README shows both requests under **Submit through the API**. [API examples](../README.md)

> **Pause here.** For each number, check four things: the service, the time period, the value, and the unit. Could you explain the report sentence using only those records?

---

## Step 8 · See what happens when a run goes wrong

Pick one row at a time. Imagine you are the engineer using the chat page.

| What happens? | What does OpsPilot do? |
|---|---|
| You send the same request twice. | If both submissions use the same **idempotency key** and input, the API returns the original run. The key is a label for that submission. Reusing it with different input produces a conflict. |
| A worker stops halfway through. | The job stays in PostgreSQL. A worker holds it for a limited time called a **lease**. Once that lease expires, another worker can take over. The old worker cannot save a late result over the new one. |
| Your connection drops. | Progress events are saved. When the connection returns, the browser can catch up using the last event ID. |
| You want to stop the investigation. | You can ask to cancel it. The worker checks whether it should continue. |
| You picked the wrong time. | You can create a **revision**. It gets a new investigation ID and new windows. The earlier investigation keeps its own evidence and report, and active earlier work receives a cancellation request. |

**One more case deserves a closer look.** A tool returned no error-rate number. What can the report safely say?

| What the tool found | What you know |
|---|---|
| A measured error rate of **0%** | The measurement shows zero errors for those requests. |
| **No measurements** in the period | You have no reading from which to calculate the rate. |
| The data source was **unavailable** | The tool could not check the source. The rate is unknown. |

Read the job recovery design for the first table and the metric tests for the second. [Job recovery guide](phase2/LLD.md) · [Metric tests](../tests/phase1/test_mcp_metrics.py)

> **Pause here.** If the metrics service was offline, what would you tell a teammate who asks whether checkout had zero failures?

---

## Step 9 · Try one investigation with live data

Use this step when you want to see the whole path work on your machine. You will need the shop running, traffic passing through it, and OpsPilot connected to its data sources.

1. **Start the shop.** In the companion OpenTelemetry Demo repository, follow its README to start the demo and its telemetry services. Let it generate traffic during the period you want to investigate.
2. **Prepare OpsPilot.** In the OpsPilot README, follow **Run with Docker Compose** to set up the database password file. The shared API password lets you use the chat. Check the data source addresses against your demo setup. [OpsPilot setup](../README.md)
3. **Start OpsPilot.** From the folder containing the OpsPilot README, run the commands below after completing the setup.

   ```bash
   docker compose -f infra/docker/docker-compose.yml build api
   docker compose -f infra/docker/docker-compose.yml up --no-build
   ```

4. **Ask the question.** Open [the local chat page](http://127.0.0.1:8000/chat) and enter the shared API password. Ask **“Why did checkout fail 20 minutes ago?”** If the shop has just started, choose a time for which it has collected traffic.
5. **Follow the ticket.** Find the investigation ID, the two windows, and a progress message. Refresh the page and find the same investigation again.
6. **Verify one finding.** Read the report, open a cited evidence record, and explain what it shows. A live run may show normal traffic or too little data. Use the actual reading to explain your conclusion.

> **Pause here.** Write down the investigation ID, one report sentence, and the evidence behind it. These three items give you a small end-to-end example from your own machine.

---

### Debug the chat in VS Code

Open the repository folder that contains `pyproject.toml`. To use **OpsPilot: live chat API**, create a local `.vscode/.env` with the database connection URL and the database password file path.

```dotenv
OPSPILOT_DATABASE_DSN=postgresql://opspilot@127.0.0.1:5432/opspilot
OPSPILOT_DB_PASSWORD_FILE=/path/to/postgres-password.txt
```

Use the port your PostgreSQL container publishes. The debugger reads the database password from the file and serves the chat on [port 8010](http://127.0.0.1:8010/chat). Leave the worker and MCP running so they can process the investigation.

---

## Step 10 · Explore the features around the main workflow

You have now seen the path from question to report. The project’s design notes are easier to read when you have a question to bring to each one.

| Phase | Read it to answer this question |
|---|---|
| [1 · First investigation](phase-1/LLD.md) | How does the first version compare checkout metrics and build a report? |
| [2 · Reliable jobs](phase2/LLD.md) | How can work survive a crash, a retry, or a lost connection? |
| [3 · More evidence](phase3/LLD.md) | How does the worker choose a service and follow metrics into traces and logs? |
| [4 · Recent changes](phase4/LLD.md) | If someone changed a shop setting near the time of the failures, what evidence shows whether the service was affected? |
| [5 · Language models and limits](phase5/LLD.md) | Where can a model help the worker plan? How does a limit limit the calls made for one investigation? |
| [6 · Checking quality](phase6/LLD.md) | How do developers test the quality of the answers and see what OpsPilot itself is doing? |
| [7 · Release and recovery](phase7/LLD.md) | How do you run the system, back up its data, and restore it after a problem? |
| [8 · Suggested checks](phase8/LLD.md) | How does the worker find a relevant **runbook**, a written guide with checks an engineer can try next? |

For a map of the whole system, read the [high-level design](HLD.md). For the goals of each phase and how to tell whether they were met, read the [implementation phases](implementation-phases.md).

### A final check

On a blank page, draw the journey of **“Why did checkout fail 20 minutes ago?”** Add the browser, API, database, worker, and MCP tools. Put a star where the question is saved. Put a second star where the report is saved. Then draw a line from one sentence in the report back to its evidence.

If a part is hard to draw, return to that step. For your first sitting, being able to explain the two numbers in Step 3 is a good stopping point.

---

## Folder map

This tree starts inside the inner `opspilot/` folder, where the Python application lives. Each indent means “inside the folder above.” For example, follow `apps/` → `api/` → `main.py` to find the code that receives your question.

| When you want to see… | Start here |
|---|---|
| Where the question arrives | `apps/api/main.py` |
| How OpsPilot chooses the time to check | `time_window.py` |
| How a worker picks up the question | `apps/worker/main.py`, then find `process_one` |
| Which tools can read data from the shop | `apps/mcp/main.py` |
| How measurements become a report | `apps/worker/reporting.py` |
| How the investigation is saved | `investigations.py` |

Python creates the `__pycache__/` folders and the `.pyc` files when it runs. You can skip those while learning. The `.py` files contain the code you can read and edit.

<details>
<summary>Show the full folder tree</summary>

```text
opspilot/
├── __init__.py
├── apps/
│   ├── __init__.py
│   ├── api/
│   │   ├── __init__.py
│   │   ├── auth.py
│   │   ├── main.py
│   │   ├── static/
│   │   │   ├── README.md
│   │   │   └── index.html
│   │   └── __pycache__/
│   │       ├── __init__.cpython-312.pyc
│   │       ├── auth.cpython-312.pyc
│   │       ├── events.cpython-312.pyc
│   │       └── main.cpython-312.pyc
│   ├── mcp/
│   │   ├── __init__.py
│   │   ├── backends.py
│   │   ├── flag_changes.py
│   │   ├── main.py
│   │   ├── onset.py
│   │   └── __pycache__/
│   │       ├── __init__.cpython-312.pyc
│   │       ├── backends.cpython-312.pyc
│   │       ├── flag_changes.cpython-312.pyc
│   │       ├── main.cpython-312.pyc
│   │       └── onset.cpython-312.pyc
│   ├── worker/
│   │   ├── __init__.py
│   │   ├── change_correlation.py
│   │   ├── language.py
│   │   ├── main.py
│   │   ├── orchestrator.py
│   │   ├── planner.py
│   │   ├── publication.py
│   │   ├── ranking.py
│   │   ├── reporting.py
│   │   ├── runbooks.py
│   │   └── __pycache__/
│   │       ├── __init__.cpython-312.pyc
│   │       ├── change_correlation.cpython-312.pyc
│   │       ├── language.cpython-312.pyc
│   │       ├── main.cpython-312.pyc
│   │       ├── orchestrator.cpython-312.pyc
│   │       ├── planner.cpython-312.pyc
│   │       ├── publication.cpython-312.pyc
│   │       ├── ranking.cpython-312.pyc
│   │       ├── reporting.cpython-312.pyc
│   │       └── runbooks.cpython-312.pyc
│   └── __pycache__/
│       └── __init__.cpython-312.pyc
├── catalog.py
├── config.py
├── evidence/
│   ├── __init__.py
│   ├── changes.py
│   ├── error_analysis.py
│   ├── logs.py
│   ├── metrics.py
│   ├── otlp_logs.py
│   ├── prometheus.py
│   ├── redaction.py
│   ├── request_counts.py
│   ├── rollouts.py
│   ├── snapshots.py
│   ├── traces.py
│   └── __pycache__/
│       ├── __init__.cpython-312.pyc
│       ├── changes.cpython-312.pyc
│       ├── error_analysis.cpython-312.pyc
│       ├── logs.cpython-312.pyc
│       ├── metrics.cpython-312.pyc
│       ├── otlp_logs.cpython-312.pyc
│       ├── prometheus.cpython-312.pyc
│       ├── redaction.cpython-312.pyc
│       ├── request_counts.cpython-312.pyc
│       ├── rollouts.cpython-312.pyc
│       ├── snapshots.cpython-312.pyc
│       └── traces.cpython-312.pyc
├── investigations.py
├── live_metrics.py
├── runbooks.json
├── service_catalog.json
├── storage/
│   └── __pycache__/
│       └── __init__.cpython-312.pyc
├── summary.py
├── telemetry.py
├── time_window.py
└── __pycache__/
    ├── __init__.cpython-312.pyc
    ├── catalog.cpython-312.pyc
    ├── config.cpython-312.pyc
    ├── investigations.cpython-312.pyc
    ├── live_metrics.cpython-312.pyc
    ├── summary.cpython-312.pyc
    ├── telemetry.cpython-312.pyc
    └── time_window.cpython-312.pyc
```

</details>
