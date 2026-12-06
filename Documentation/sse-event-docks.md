# How SSE events reach the OpsPilot timeline

SSE means **Server-Sent Events**. When you click **Investigate**, the browser first submits your question and gets an investigation ID. It then asks the API to send progress for that ID. The API can keep this second HTTP response open and write another event into it whenever the worker records progress.

```text
Browser ── POST /v1/chat ──────────────────────► API
Browser ◄── investigation ID ─────────────────── API   Response finishes

Browser ── GET /v1/investigations/{id}/events ─► API
Browser ◄── event 41 ─────────────────────────── API   Same response
Browser ◄── event 47 ─────────────────────────── API   Same response
```

## 1. The browser opens the stream

After the submission succeeds, the button handler calls `show(payload)`. For a newly selected investigation, `show` calls `followRun(activeStream, progress)`. Inside that function, this request starts the stream. [Submit handler](../opspilot/apps/api/static/index.html#L802) · [Call from show](../opspilot/apps/api/static/index.html#L644) · [followRun](../opspilot/apps/api/static/index.html#L480)

```javascript
const response = await apiFetch(path, {
  signal: stream.controller.signal,
  headers: { Accept: "text/event-stream", "Last-Event-ID": String(stream.cursor) },
});
```

Think of this as “send me progress for this investigation, starting after the last event I’ve seen.” The path contains the investigation ID. The `Accept` header asks for SSE. The cursor is a bookmark that starts at zero for a fresh timeline. The signal lets the browser stop following the investigation when you click **New investigation**.

## 2. The API sends the headers and keeps the body open

```python
return StreamingResponse(
    stream_events(),
    media_type="text/event-stream",
    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
)
```

Calling `stream_events()` creates a Python generator. FastAPI uses it to supply the body in pieces. As soon as the browser receives the headers, its `await apiFetch(...)` can finish. The investigation can still be running. An **open response** means the browser can read the bytes already available and then wait for more bytes from this same GET. [API response](../opspilot/apps/api/main.py#L218)

## 3. Follow one update from worker to browser

1. **The worker records progress.** Imagine the worker starts checking metrics. It writes a row in PostgreSQL containing the investigation ID, stage, message, and attempt. In the same transaction it issues a notification containing the investigation ID. After commit, the row is saved and PostgreSQL can deliver the notification. [Recording progress](../opspilot/investigations.py#L501) · [Sending the notification](../opspilot/investigations.py#L192)
2. **The API reads the update.** It subscribes with `LISTEN opspilot_run_events` before its first query. The query can therefore pick up events that were already saved when the browser connected. Once the API has caught up, a matching notification wakes it to read again. The API queries rows for this investigation whose sequence number is greater than its cursor. [Listener and read loop](../opspilot/apps/api/main.py#L176) · [Database query](../opspilot/investigations.py#L981)
3. **Python yields an SSE message.** Each `yield` hands one formatted message to the streaming response. Below is an abbreviated example of what travels over the wire. The blank line marks the end of the event. [Python yield](../opspilot/apps/api/main.py#L191)

   ```text
   id: 41
   event: progress
   data: {"stage":"metrics","status":"running","message":"Checking metrics"}

   ```

4. **JavaScript adds the update to the timeline.** The line below waits for the next chunk of text from the response. A chunk can contain half an event or several events. The browser code accumulates text until it finds a blank line, reads the ID, and parses the JSON. For a new ID it advances its cursor and calls `appendProgress(progress, update)`. That call puts “Checking metrics” on screen. The page saves the cursor and recent rows in tab storage, then keeps reading. [Read loop](../opspilot/apps/api/static/index.html#L496) · [Timeline update](../opspilot/apps/api/static/index.html#L512)

   ```javascript
   const { value, done } = await reader.read();
   ```

## 4. What happens after event 41 if something crashes?

| What happens | What you see and why |
|---|---|
| Worker A crashes. After its lease expires, worker B claims the same investigation and records event 47. | Updates may pause. The API can still send keep-alive comments during the pause. When it reads event 47, it sends it through the same open GET. Both workers used the same investigation ID, and the API owned the response the whole time. |
| The API connection breaks. Event 47 is saved while the browser is offline. | The browser retries with a new GET and sends `Last-Event-ID: 41`. The API queries saved rows after 41, so it can deliver 47 even though that event was written while the browser was disconnected. |

While the stream is healthy, each new event arrives in the existing response. When an active stream is interrupted, the browser’s retry loop waits 1.5 seconds before trying again. When the investigation reaches a terminal state such as completed, the API ends the response and the browser can finish following the run. [Keep-alive and end conditions](../opspilot/apps/api/main.py#L197) · [Browser reconnect loop](../opspilot/apps/api/static/index.html#L523)
