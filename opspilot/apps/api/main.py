"""Phase 1 chat API and UI, served from one application."""

import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from opspilot.apps.api.auth import ApiAccess
from opspilot.config import database_dsn
from opspilot.investigations import (
    IdempotencyConflict,
    InvestigationStore,
    RunNotFound,
)
from opspilot.telemetry import configure_tracing, instrument
from opspilot.time_window import ResolvedWindow, resolve_window


class ChatPayload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    question: str = Field(min_length=1, max_length=10_000)
    occurred_at: AwareDatetime | None = None


class RevisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    window_start: AwareDatetime
    window_end: AwareDatetime


def create_app(
    dsn: str,
    *,
    access: ApiAccess | None = None,
    store: InvestigationStore | None = None,
) -> FastAPI:
    store = store or InvestigationStore(dsn)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        store.migrate()
        yield

    app = FastAPI(title="OpsPilot", lifespan=lifespan)
    access = access or ApiAccess()
    submit_access = access.require("operator")
    read = access.require("operator", "reviewer")

    def authorize_read(run_id: UUID, principal: str) -> None:
        if access.enabled and not store.owns_run(str(run_id), principal):
            raise HTTPException(404, "Investigation not found")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        try:
            with psycopg.connect(
                dsn, connect_timeout=store.settings.database_connect_timeout_seconds
            ) as conn:
                conn.execute("SELECT 1 FROM schema_migrations LIMIT 1")
        except psycopg.Error:
            raise HTTPException(503, "Investigation store unavailable") from None
        return {"status": "ready"}

    @app.get("/chat", include_in_schema=False)
    def chat():
        return FileResponse(Path(__file__).with_name("static") / "index.html")

    @app.get("/v1/access", status_code=204)
    def check_access(_principal: Annotated[str, Depends(read)]):
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.post("/v1/chat", status_code=202)
    @instrument("api.intake")
    def ask(
        payload: ChatPayload,
        http_response: Response,
        principal: Annotated[str, Depends(submit_access)],
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key", min_length=8, max_length=128)
        ],
    ):
        question = payload.question.strip()
        if not question or len(question) > 10_000:
            raise HTTPException(422, "Question must contain 1 to 10000 characters")
        received = datetime.now(UTC)
        try:
            window = resolve_window(
                question,
                received,
                payload.occurred_at,
                ingestion_lag_seconds=int(
                    os.environ.get("OPSPILOT_INGESTION_LAG_SECONDS", "120")
                ),
            )
            # Keep the optional time selected in the UI as a UTC string.
            explicit_time = (
                payload.occurred_at.astimezone(UTC).isoformat()
                if payload.occurred_at
                else None
            )
            # Link the run to the authenticated requester and submission key.
            document, created = store.accept(
                principal, idempotency_key, question, received, window, explicit_time
            )
        except IdempotencyConflict:
            raise HTTPException(
                409, "Idempotency key was already used with different input"
            ) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        http_response.headers["Location"] = (
            f"/v1/investigations/{document['investigation_id']}"
        )
        response = document | {"created": created}
        response["baseline"] = [document["baseline_start"], document["baseline_end"]]
        response["incident"] = [document["incident_start"], document["incident_end"]]
        response["window_notice"] = (
            "Using request time because no time was supplied."
            if document["anchor_source"] == "request_time"
            else None
        )
        return response

    @app.get("/v1/investigations/{investigation_id}")
    def get_run(investigation_id: UUID, principal: Annotated[str, Depends(read)]):
        authorize_read(investigation_id, principal)
        run = store.get(str(investigation_id))
        if not run:
            raise HTTPException(404, "Investigation not found")
        return run

    @app.get(
        "/v1/investigations/{investigation_id}/evidence/{evidence_id}",
    )
    def get_evidence(
        investigation_id: UUID,
        evidence_id: str,
        principal: Annotated[str, Depends(read)],
    ):
        authorize_read(investigation_id, principal)
        evidence = store.get_evidence(str(investigation_id), evidence_id)
        if not evidence:
            raise HTTPException(404, "Evidence not found")
        return evidence

    @app.get("/v1/investigations/{investigation_id}/events")
    def events(
        investigation_id: UUID,
        principal: Annotated[str, Depends(read)],
        accept: Annotated[str | None, Header()] = None,
        last_event_id: Annotated[int, Header(ge=0)] = 0,
    ):
        authorize_read(investigation_id, principal)
        run = store.get(str(investigation_id))
        if not run:
            raise HTTPException(404, "Investigation not found")
        cursor = last_event_id
        if not accept or "text/event-stream" not in accept:
            return store.events_after(str(investigation_id), cursor)

        def stream_events():
            listener = None
            heartbeat_seconds = store.settings.event_stream_heartbeat_seconds
            try:
                # Subscribe first, then query the durable log. Notifications only
                # wake this generator; the sequence cursor is the source of truth.
                listener = psycopg.connect(
                    dsn,
                    autocommit=True,
                    connect_timeout=store.settings.database_connect_timeout_seconds,
                )
                listener.execute("LISTEN opspilot_run_events")
                current = cursor
                while True:
                    records = store.events_after(str(investigation_id), current)
                    for item in records:
                        current = item["sequence"]
                        payload = {
                            "status": item["status"],
                            "type": item["event_type"],
                            "stage": item["stage"],
                            "message": item["message"],
                            "attempt": item["attempt"],
                            "metadata": item["metadata"],
                            "recorded_at": item["recorded_at"].isoformat(),
                        }
                        yield (
                            f"id: {current}\nevent: progress\ndata: "
                            f"{json.dumps(payload, separators=(',', ':'))}\n\n"
                        )
                    if len(records) == 100:
                        continue
                    status = store.get_status(str(investigation_id))
                    if status is None or status in {
                        "completed",
                        "failed",
                        "cancelled",
                    }:
                        break
                    while True:
                        notice = next(
                            listener.notifies(timeout=heartbeat_seconds, stop_after=1),
                            None,
                        )
                        if notice is None:
                            yield ": keep-alive\n\n"
                            break
                        if notice.payload == str(investigation_id):
                            break
            finally:
                if listener is not None:
                    listener.close()

        return StreamingResponse(
            stream_events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/v1/investigations/{investigation_id}/cancel")
    def cancel_run(
        investigation_id: UUID,
        principal: Annotated[str, Depends(submit_access)],
    ):
        document = store.request_cancel(str(investigation_id), principal)
        if not document:
            raise HTTPException(404, "Investigation not found")
        return document

    @app.post("/v1/investigations/{investigation_id}/revisions", status_code=202)
    def revise_window(
        investigation_id: UUID,
        payload: RevisionPayload,
        principal: Annotated[str, Depends(submit_access)],
        http_response: Response,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key", min_length=8, max_length=128)
        ],
    ):
        received = datetime.now(UTC)
        start = payload.window_start.astimezone(UTC)
        end = payload.window_end.astimezone(UTC)
        lag = int(os.environ.get("OPSPILOT_INGESTION_LAG_SECONDS", "120"))
        if start >= end:
            raise HTTPException(422, "Window start must be before window end")
        duration = end - start
        if duration < timedelta(seconds=1) or duration > timedelta(hours=1):
            raise HTTPException(422, "Window duration must be 1 second to 1 hour")
        if end > received - timedelta(seconds=lag):
            raise HTTPException(422, "The requested window is not queryable yet")
        window = ResolvedWindow(
            anchor_at=end,
            anchor_source="explicit_time",
            requested_start=start,
            requested_end=end,
            incident_start=start,
            incident_end=end,
            baseline_start=start - duration,
            baseline_end=start,
            ingestion_lag_seconds=lag,
        )
        try:
            document, created = store.create_revision(
                str(investigation_id), principal, idempotency_key, window
            )
        except RunNotFound:
            raise HTTPException(404, "Investigation not found") from None
        except IdempotencyConflict:
            raise HTTPException(
                409, "Idempotency key was already used with different input"
            ) from None
        http_response.headers["Location"] = (
            f"/v1/investigations/{document['investigation_id']}"
        )
        return document | {"created": created}

    return app


def local_app():
    configure_tracing()
    dsn = database_dsn()
    credentials = os.environ.get("OPSPILOT_API_CREDENTIALS")
    if not credentials:
        raise RuntimeError("Set OPSPILOT_API_CREDENTIALS to a bearer credentials file")
    return create_app(dsn, access=ApiAccess.from_file(Path(credentials)))
