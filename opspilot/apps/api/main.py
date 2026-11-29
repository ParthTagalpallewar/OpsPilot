"""Phase 1 chat API and UI, served from one application."""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from opspilot.apps.api.auth import ApiAccess
from opspilot.investigations import IdempotencyConflict, InvestigationStore
from opspilot.telemetry import configure_tracing
from opspilot.time_window import resolve_window


class ChatPayload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    question: str = Field(min_length=1, max_length=10_000)
    occurred_at: AwareDatetime | None = None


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
    read = [Depends(access.require("operator", "reviewer"))]

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/chat", include_in_schema=False)
    def chat():
        return FileResponse(Path(__file__).with_name("static") / "index.html")

    @app.post("/v1/chat", status_code=202)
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
            explicit_time = (
                payload.occurred_at.astimezone(UTC).isoformat()
                if payload.occurred_at
                else None
            )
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

    @app.get("/v1/investigations/{investigation_id}", dependencies=read)
    def get_run(investigation_id: UUID):
        run = store.get(str(investigation_id))
        if not run:
            raise HTTPException(404, "Investigation not found")
        return run

    @app.get(
        "/v1/investigations/{investigation_id}/evidence/{evidence_id}",
        dependencies=read,
    )
    def get_evidence(investigation_id: UUID, evidence_id: str):
        evidence = store.get_evidence(str(investigation_id), evidence_id)
        if not evidence:
            raise HTTPException(404, "Evidence not found")
        return evidence

    @app.get("/v1/investigations/{investigation_id}/events", dependencies=read)
    def events(investigation_id: UUID, last_event_id: Annotated[int, Header(ge=0)] = 0):
        run = store.get(str(investigation_id))
        if not run:
            raise HTTPException(404, "Investigation not found")
        return store.events_after(str(investigation_id), last_event_id)

    return app


def local_app():
    configure_tracing()
    dsn = os.environ.get("OPSPILOT_DATABASE_DSN")
    if not dsn:
        raise RuntimeError("Set OPSPILOT_DATABASE_DSN to PostgreSQL")
    credentials = os.environ.get("OPSPILOT_API_CREDENTIALS")
    return create_app(
        dsn, access=ApiAccess.from_file(Path(credentials) if credentials else None)
    )
