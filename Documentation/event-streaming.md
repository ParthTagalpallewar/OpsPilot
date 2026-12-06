# How one OpsPilot investigation stays live when its worker crashes

Your browser asks the API server to follow an investigation. The worker doing the investigation writes progress into PostgreSQL, a database shared by the worker and API. If worker A disappears, the API can keep answering the browser's original request while it waits for worker B to write the next update. That works as long as the browser, the API serving that request, and the network path between them keep the response alive.

```text
Worker A ──writes events──┐
                         ├──► PostgreSQL ──saved rows + wake-up signal──► API
Worker B ──writes events──┘                                               │
                                                            one HTTP response
                                                                         ▼
                                                                  Browser timeline
```

## What does “open connection” mean?

Imagine clicking Submit. The browser sends an HTTP request, a message containing a method, a path, headers and sometimes a body. For example, the create request uses POST and sends the question. The API returns a status, headers and a body containing the investigation ID. The browser can finish reading that answer while the investigation is still running. The page then fetches the investigation and starts a separate GET for its events. [Submission and refresh](../opspilot/apps/api/static/index.html#L814) · [Starting the follower](../opspilot/apps/api/static/index.html#L644)

Here is what happens under the HTTP messages, using HTTP/1.1 over TCP as a concrete example.

1. The browser needs a path to the server. For a new connection it resolves the hostname to an address as needed, then asks the operating system to connect to that address and port. TCP's handshake exchanges SYN, SYN-ACK and ACK packets. Both ends now track the connection. HTTPS also negotiates encryption with TLS.
2. Each end accesses its connection through a socket, an operating-system interface for reading and writing bytes. TCP tracks byte order, acknowledges delivery and retransmits lost data. A proxy, if present, can have its own connection onward to the API.
3. In an ordinary request, HTTP tells the browser when the response body is complete, for example through a byte count. The browser can reuse the underlying connection for another request. Finishing a response and closing its socket are separate events.
4. In the streaming GET, the server sends headers once and supplies pieces of the body over time. HTTP/1.1 can frame them using chunked encoding. HTTP/2 can carry them in data frames on one logical stream of a shared connection. In either case, the browser can read bytes before the response ends.
5. During a quiet period, the browser has an unfinished read. JavaScript's `await` suspends that function and lets the page handle other work. Later the server writes bytes, the browser receives them, and the read can complete. No new click or GET is needed for each update.

“Same open connection” here means the same in-progress HTTP response from the browser's perspective. The worker has its own database connections. Changing workers leaves the API's browser-facing response alone.

## The smallest working example

This teaching example sends two messages one second apart. Save it as `demo.py` in a Python environment with FastAPI and Uvicorn and run `uvicorn demo:app`. Open `http://127.0.0.1:8000/docs` and paste the JavaScript below into that page's browser console so the request goes to the same server.

```python
import asyncio
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

app = FastAPI()

@app.get("/demo")
async def demo():
    async def messages():
        yield "id: 1\ndata: Started\n\n"
        await asyncio.sleep(1)
        yield "id: 2\ndata: Finished\n\n"

    return StreamingResponse(messages(), media_type="text/event-stream")
```

```javascript
const demoStream = new EventSource("/demo");
demoStream.onmessage = (event) => {
  console.log(event.lastEventId, event.data);
  if (event.lastEventId === "2") demoStream.close();
};
```

The decorator `@app.get` connects a URL to a Python function. Calling the inner function creates a generator. Each `yield` hands a piece of text to the HTTP framework and preserves the function's place for the next piece. The browser's built-in EventSource parses Server-Sent Events (SSE), a text format where a blank line ends a message. The demo prints “1 Started” and then “2 Finished”. In the Network panel you can watch both arrive under one GET. OpsPilot uses this same wire format with a JavaScript reader of its own.

## Follow one real event

### 1. The browser asks to follow a particular run

The shipped page uses plain JavaScript. Its `followRun` function builds the path using the investigation ID. A header is a named piece of information on a request. Here `Accept` asks for SSE, while `Last-Event-ID` gives the sequence number already handled. This number is the **cursor**, like a bookmark. A fresh timeline starts at zero. The signal lets the page cancel this request. The wrapper adds the authorization header when a token is available.

[opspilot/apps/api/static/index.html, line 480](../opspilot/apps/api/static/index.html#L480)

```javascript
      async function followRun(stream, progress) {
        const path = `/v1/investigations/${encodeURIComponent(stream.id)}/events`;
        while (!stream.controller.signal.aborted) {
          try {
            const response = await apiFetch(path, {
              signal: stream.controller.signal,
              headers: { Accept: "text/event-stream", "Last-Event-ID": String(stream.cursor) },
            });
```

On the server the same endpoint can answer an ordinary GET with one list of available events. A streaming GET takes the other branch and starts a generator. The API checks access first.

[opspilot/apps/api/main.py, line 158](../opspilot/apps/api/main.py#L158)

```python
        investigation = store.get(str(investigation_id))
        if not investigation:
            raise HTTPException(404, "Investigation not found")
        cursor = last_event_id
        if not accept or "text/event-stream" not in accept:
            return store.events_after(str(investigation_id), cursor)

        def stream_events():
```

### 2. A worker records a step

The worker's local `progress` function passes the investigation ID, its claim token, the stage and the human-readable message to the store. A claim token identifies the worker's current permission to work on that job.

[opspilot/apps/worker/main.py, line 184](../opspilot/apps/worker/main.py#L184)

```python
    with maintain_claim(store, claimed_investigation) as lost:
        try:

            def progress(stage: ProgressStage, message: str) -> None:
                _ensure_claim_active(store, claimed_investigation, lost)
                if not store.record_progress(
                    claimed_investigation["id"],
                    claimed_investigation["claim_token"],
                    stage,
                    message,
                ):
```

The store checks the running job, matching token, unexpired lease and absence of cancellation. If the check passes, it appends a stage event with the attempt number. [record_progress](../opspilot/investigations.py#L501)

[opspilot/investigations.py, line 178](../opspilot/investigations.py#L178)

```python
        conn.execute(
            """INSERT INTO run_events
            (investigation_id,status,event_type,stage,message,attempt,metadata)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                run_id,
                status.value,
                event_type,
                str(stage) if stage is not None else None,
                message[:500],
                attempt,
                Jsonb(metadata or {}),
            ),
        )
        conn.execute("SELECT pg_notify('opspilot_run_events', %s)", (str(run_id),))
```

The INSERT saves the event. The notification carries just the run ID. Both use the same transaction, a group of database changes committed together. After commit, the record can be read by another process and PostgreSQL can deliver the notification to listeners. A worker that dies before commit can lose its unfinished update. Each committed record has a database-generated sequence number. Other investigations can use intervening numbers, so the browser can see 41 followed by 47. [Table definition](../opspilot/schema.sql#L68)

### 3. The API wakes up and sends bytes

The API opens a dedicated PostgreSQL listener and subscribes before its first read. If an event was committed before subscription, the first query can find it. If it arrives just after the query, the subscription can wake the API. The API always determines what to send by reading the saved rows.

[opspilot/apps/api/main.py, line 176](../opspilot/apps/api/main.py#L176)

```python
                listener.execute("LISTEN opspilot_run_events")
                current = cursor
                while True:
                    records = store.events_after(str(investigation_id), current)
                    for item in records:
                        current = item["sequence"]
```

[opspilot/investigations.py, line 981](../opspilot/investigations.py#L981)

```python
    def events_after(self, run_id: str, cursor: int, limit: int = 100):
        with self._connect(row_factory=dict_row) as conn:
            return conn.execute(
                """SELECT sequence,status,event_type,stage,message,attempt,
                    metadata,recorded_at
                FROM run_events WHERE investigation_id=%s AND sequence>%s
                ORDER BY sequence LIMIT %s""",
                (run_id, cursor, limit),
            ).fetchall()
```

For each row the API builds a Python dictionary with fields such as stage, message and attempt. It converts the dictionary to JSON text and yields one SSE message.

[opspilot/apps/api/main.py, line 191](../opspilot/apps/api/main.py#L191)

```python
                        yield (
                            f"id: {current}\nevent: progress\ndata: "
                            f"{json.dumps(payload, separators=(',', ':'))}\n\n"
                        )
```

For example, the browser could receive the following text followed by a blank line (payload abbreviated).

```text
id: 47
event: progress
data: {"type":"recovered","attempt":2,"message":"A worker resumed this investigation."}

```

A batch of 100 triggers another immediate query. After a shorter batch, the API checks the investigation status. Completed, failed, cancelled or missing runs end the generator. Otherwise it waits for a matching notification. On a quiet timeout it sends the SSE comment `: keep-alive` and checks the rows again. The comment provides traffic during silence and carries no timeline update. The response also requests no caching and asks compatible proxies to disable buffering so small writes can arrive promptly. The generator closes its database listener during cleanup. [Wait loop and response](../opspilot/apps/api/main.py#L195)

### 4. JavaScript turns received bytes into a timeline entry

`fetch` gives the page a response once headers are available. Its body supplies byte chunks. One chunk might stop halfway through a message, or might contain several messages. The decoder handles characters whose UTF-8 bytes straddle two chunks. The variable `pending` holds text until a whole SSE message is available.

[opspilot/apps/api/static/index.html, line 493](../opspilot/apps/api/static/index.html#L493)

```javascript
            const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
            let pending = "";
            while (true) {
              const { value, done } = await reader.read();
              if (done) break;
              pending += value;
              let boundary;
              while ((boundary = pending.indexOf("\n\n")) !== -1) {
                const lines = pending.slice(0, boundary).split("\n");
                pending = pending.slice(boundary + 2);
                const id = lines.find((line) => line.startsWith("id: "));
                const data = lines.find((line) => line.startsWith("data: "));
                if (!id || !data || activeStream !== stream) continue;
                const cursor = Number(id.slice(4));
                if (!Number.isSafeInteger(cursor) || cursor <= stream.cursor) continue;
                const { stage, status, message: stepMessage, recorded_at } = JSON.parse(data.slice(6));
```

If the first read ends in `"data: Hel"` and the next starts with `"lo\n\n"`, appending the pieces restores the line and its blank-line boundary. OpsPilot's actual data line contains JSON. The parser skips a heartbeat because it lacks an ID and data. It also skips old IDs and updates belonging to an obsolete follower. `JSON.parse` turns the text into a JavaScript object. The page advances its cursor, appends an HTML list item, and saves the cursor and up to 100 recent rows together in tab session storage. React knowledge is optional here. You can trace the visible update to `progress.append(row)`. [Rendering](../opspilot/apps/api/static/index.html#L455) · [Saving progress](../opspilot/apps/api/static/index.html#L509)

## Worker A crashes after the browser sees event 41

1. Worker A had a **lease**, permission that expires unless renewed. With the settings defaults its renewal thread sends a database heartbeat every 30 seconds to extend a 90-second lease. Suppose A dies just after renewal. Its next renewal never arrives. The committed row for event 41 stays in PostgreSQL. [Renewal thread](../opspilot/apps/worker/main.py#L57) · [Configurable defaults](../opspilot/config.py#L18)
2. While the lease is still valid, worker B leaves this running job alone. The browser's GET can remain pending. On a quiet stream the API sends its own keep-alive about every 15 seconds by default. These are two independent heartbeats. One renews job ownership in PostgreSQL. The other travels from the API to the browser.
3. After expiry, an available worker must actually run the claim query. If attempts remain, B can lock the eligible job row. Other workers skip locked candidate rows. Pickup therefore depends on expiry **and** a worker checking the queue. A final expired attempt instead leads to a failed investigation. An expired cancellation request is finalized as cancelled. [Expiry handling](../opspilot/investigations.py#L274)

[opspilot/investigations.py, line 344](../opspilot/investigations.py#L344)

```sql
                """SELECT * FROM investigation_jobs
                WHERE (status IN ('ready','retryable') AND available_at <= now())
                   OR (status='running' AND lease_expires_at <= now()
                       AND attempt < max_attempts)
                ORDER BY available_at, enqueued_at, investigation_id
                LIMIT 1 FOR UPDATE SKIP LOCKED"""
```

[opspilot/investigations.py, line 357](../opspilot/investigations.py#L357)

```python
            token = uuid4()
            attempt = job["attempt"] + 1
            recovered = job["status"] == JobState.RUNNING
```

4. B gets a fresh token and increments the attempt. It keeps the investigation ID and appends a `recovered` event under that ID. A later progress call with A's old token fails the ownership check. B runs the investigation workflow again, so the timeline can show the same stage on different attempts. [Claim update and recovery event](../opspilot/investigations.py#L360)
5. Suppose the new row has sequence 47. The already-running API generator still has the same run ID, its cursor of 41, and its listener. On wake-up it reads rows with sequence greater than 41 and yields event 47 into the response already waiting in the browser. B never needs the browser's address, socket or cursor.

## If the browser's stream itself breaks

If the API process dies or the network drops, that response ends or fails. The page's follower detects an error or reaches the end of the body. It checks the run on ordinary end-of-stream and stops for a terminal run. For an interrupted active run it waits 1.5 seconds before trying another GET with its current cursor. An explicit abort stops the follower. HTTP 401, 403 and 404 also stop this loop. [Reconnect loop](../opspilot/apps/api/static/index.html#L488)

For example, if the page last processed 41 and event 47 was committed while offline, the next GET sends `Last-Event-ID: 41`. The API reads and sends 47 from the database. This time there is a **new HTTP request** and the **same investigation history**. On reload in the same tab, the page can restore the saved cursor and rows for the investigation. [Restoring progress](../opspilot/apps/api/static/index.html#L577)

One timing detail matters when reading the code literally. The API queries events and checks terminal status in separate database reads. If completion commits between those reads, that response can end before yielding the final event. The page refreshes the investigation after the response ends if it still believes the run is active, so it can show the final state even in that case. A status refresh and delivery of every timeline row are different guarantees.

## Check your understanding

- Which process owns the browser-facing response while both workers are silent? **The API process handling the GET.**
- If a notification is missed, where can the API find progress on its next query? **In committed rows of `run_events`, filtered by investigation ID and cursor.**
- When does the browser need a new GET? **When it has to resume an interrupted response. A worker change by itself leaves the current GET usable.**
