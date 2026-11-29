from datetime import UTC, datetime
from uuid import uuid4

from fastapi.testclient import TestClient

from opspilot.apps.api.main import create_app


class MemoryStore:
    def __init__(self):
        self.run = None
        self.migrations = 0

    def migrate(self):
        self.migrations += 1

    def accept(self, requester, key, question, received, window, explicit_time):
        run_id = str(uuid4())
        self.run = {
            "investigation_id": run_id,
            "question": question,
            "status": "queued",
            "report": None,
            "anchor_source": window.anchor_source,
            "anchor_at": window.anchor_at.isoformat(),
            "baseline_start": window.baseline_start.isoformat(),
            "baseline_end": window.baseline_end.isoformat(),
            "incident_start": window.incident_start.isoformat(),
            "incident_end": window.incident_end.isoformat(),
            "received_at": received.isoformat(),
        }
        return self.run, True

    def get(self, _run_id):
        return self.run

    def get_evidence(self, _run_id, _evidence_id):
        return None

    def events_after(self, _run_id, _cursor):
        return []


def test_chat_api_accepts_question_and_returns_refresh_url():
    store = MemoryStore()
    app = create_app("postgresql://unused", store=store)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat",
            headers={"Idempotency-Key": "phase1-checkout-001"},
            json={"question": "Why did checkout fail?"},
        )

    assert store.migrations == 1
    assert response.status_code == 202
    document = response.json()
    run_id = document["investigation_id"]
    assert document["anchor_source"] == "request_time"
    assert document["window_notice"]
    assert response.headers["location"] == f"/v1/investigations/{run_id}"
    assert document["baseline"][1] == document["incident"][0]


def test_api_rejects_key_reuse_with_different_input():
    from fastapi.testclient import TestClient

    from opspilot.apps.api.auth import ApiAccess
    from opspilot.investigations import IdempotencyConflict

    class ConflictStore(MemoryStore):
        def accept(self, *_args):
            raise IdempotencyConflict

    app = create_app("postgresql://unused", access=ApiAccess(), store=ConflictStore())
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat",
            headers={"Idempotency-Key": "phase1-checkout-002"},
            json={"question": "Why did checkout fail?"},
        )
    assert response.status_code == 409


def test_api_accepts_only_question_and_optional_time():
    app = create_app("postgresql://unused", store=MemoryStore())
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat",
            headers={"Idempotency-Key": "phase1-checkout-004"},
            json={"question": "Why did checkout fail?", "trace_id": "not-accepted"},
        )
    assert response.status_code == 422


def test_explicit_time_is_persisted_as_utc_input():
    store = MemoryStore()
    app = create_app("postgresql://unused", store=store)
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat",
            headers={"Idempotency-Key": "phase1-checkout-003"},
            json={
                "question": "Why did checkout fail?",
                "occurred_at": "2025-11-30T05:00:00-05:00",
            },
        )
    assert response.status_code == 202
    assert datetime.fromisoformat(response.json()["anchor_at"]).astimezone(
        UTC
    ) == datetime(2025, 11, 30, 10, 0, tzinfo=UTC)
