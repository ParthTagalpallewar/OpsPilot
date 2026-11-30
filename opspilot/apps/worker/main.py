"""Recoverable worker and bounded telemetry investigation workflow."""

import asyncio
import logging
import os
import signal
import socket
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from time import monotonic
from urllib.error import HTTPError, URLError

import httpx
import psycopg

from opspilot.apps.worker.language import (
    ChatModelGateway,
    PlanningUnavailable,
    model_prices,
    select_findings,
)
from opspilot.apps.worker.orchestrator import collect
from opspilot.apps.worker.planner import create_plan
from opspilot.apps.worker.publication import ReportGuardRejected, validate_publication
from opspilot.apps.worker.reporting import build_report
from opspilot.catalog import CATALOG
from opspilot.config import JobSettings, database_dsn
from opspilot.investigations import InvestigationStore, LostClaim
from opspilot.telemetry import (
    configure_tracing,
    instrument,
    job_transitions,
    queue_depth,
    queue_oldest,
    queue_wait,
    start_span,
)

logger = logging.getLogger(__name__)

SETTINGS = JobSettings.from_env()


class JobCancelled(Exception):
    """Raised at a safe processing point after a persisted cancellation request."""


@contextmanager
def maintain_claim(store: InvestigationStore, run: dict):
    """Renew claim ownership independently of a potentially slow MCP call."""
    lost = threading.Event()
    stopped = threading.Event()
    run_id, token = run["id"], run["claim_token"]

    def renew():
        while not stopped.wait(SETTINGS.heartbeat_seconds):
            try:
                if not store.heartbeat(run_id, token, SETTINGS.lease_seconds):
                    lost.set()
                    return
                logger.debug(
                    "Investigation lease renewed",
                    extra={
                        "investigation_id": str(run_id),
                        "attempt": run["attempt"],
                        "worker_id": run["worker_id"],
                    },
                )
                if store.is_cancel_requested(run_id, token):
                    lost.set()
                    return
            except Exception:
                logger.exception(
                    "Worker lease heartbeat failed",
                    extra={"investigation_id": str(run_id), "attempt": run["attempt"]},
                )
                lost.set()
                return

    thread = threading.Thread(target=renew, name=f"lease-{run_id}", daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        stopped.set()
        thread.join(timeout=SETTINGS.heartbeat_seconds + 1)


def _ensure_claim_active(store: InvestigationStore, run: dict, lost: threading.Event):
    if lost.is_set() or store.is_cancel_requested(run["id"], run["claim_token"]):
        raise JobCancelled


def _is_transient_failure(error: Exception) -> bool:
    """Retry transport faults and server throttling, but not bad client requests."""
    if isinstance(error, ExceptionGroup):
        return all(_is_transient_failure(item) for item in error.exceptions)
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 429 or error.response.status_code >= 500
    if isinstance(error, HTTPError):
        return error.code == 429 or error.code >= 500
    return isinstance(
        error,
        (
            httpx.TransportError,
            psycopg.OperationalError,
            ConnectionError,
            TimeoutError,
            URLError,
            OSError,
        ),
    )


def select_tool(question: str) -> dict[str, str] | None:
    """Compatibility helper exposing the current catalog planner choice."""
    plan = create_plan(question, CATALOG)
    if plan is None:
        return None
    return {"service": plan.service_id, "intent": plan.metric_intent}


@instrument("worker.run")
def process_one(store: InvestigationStore, worker_id: str | None = None) -> bool:
    with start_span("opspilot.worker.claim") as span:
        run = store.claim_next(
            worker_id or f"{socket.gethostname()}-{os.getpid()}",
            SETTINGS.lease_seconds,
        )
        if run:
            waited = max(0, (datetime.now(UTC) - run["received_at"]).total_seconds())
            if run["attempt"] == 1:
                queue_wait.record(waited)
            span.set_attribute("opspilot.run_id", str(run["id"]))
            span.set_attribute("opspilot.request_age_seconds", waited)
            span.set_attribute("opspilot.attempt", run["attempt"])
    if not run:
        return False
    logger.info(
        "Investigation claimed",
        extra={
            "investigation_id": str(run["id"]),
            "attempt": run["attempt"],
            "worker_id": run["worker_id"],
        },
    )
    with maintain_claim(store, run) as lost:
        try:

            def progress(stage: str, message: str) -> None:
                _ensure_claim_active(store, run, lost)
                if not store.record_progress(
                    run["id"], run["claim_token"], stage, message
                ):
                    raise JobCancelled

            def reserve(kind: str):
                return store.reserve_call(run["id"], run["claim_token"], kind)

            progress("plan", "Resolving the service and metric intent.")
            model = ChatModelGateway.from_env()
            if model is not None:
                prices = model_prices()

                def record_usage(inputs: int, outputs: int) -> None:
                    cost = (
                        (inputs * prices[0] + outputs * prices[1]) / 1_000_000
                        if prices
                        else None
                    )
                    store.record_model_usage(
                        run["id"], run["claim_token"], inputs, outputs, cost
                    )

                model.on_usage = record_usage
            collection = collect(run, on_stage=progress, model=model, reserve=reserve)
            _ensure_claim_active(store, run, lost)
            progress("correlate", "Connecting metrics, spans, and matching logs.")
            report, evidence = build_report(run, collection, CATALOG)
            findings = report["observations"]
            if (
                model is not None
                and 0 < report["model_calls"] < 3
                and len(findings) >= 5
            ):
                progress(
                    "synthesis", "Choosing which verified findings to present first."
                )
                slot = reserve("model")
                if slot is not None:
                    remaining, _, report["model_calls"] = slot
                    try:
                        selected = asyncio.run(
                            select_findings(
                                model, findings, evidence, min(12, remaining)
                            )
                        )
                        order = [number - 1 for number in selected]
                        order.extend(i for i in range(len(findings)) if i not in order)
                        report["observations"] = [findings[i] for i in order]
                    except PlanningUnavailable:
                        progress(
                            "guardrail", "Keeping the deterministic order of findings."
                        )
            report["model_usage"] = store.model_usage(run["id"])
            progress("report", "Preparing the evidence-backed report.")
            try:
                validate_publication(report, evidence)
            except ReportGuardRejected:
                progress(
                    "guardrail", "Report publication blocked by citation validation."
                )
                raise
            completed = store.complete(run["id"], run["claim_token"], report, evidence)
            job_transitions.add(
                1, {"status": "completed" if completed else "cancelled"}
            )
            logger.info(
                "Investigation processing stopped",
                extra={
                    "investigation_id": str(run["id"]),
                    "attempt": run["attempt"],
                    "outcome": "completed" if completed else "cancelled",
                },
            )
        except* JobCancelled:
            store.cancel_claim(run["id"], run["claim_token"])
            logger.info(
                "Investigation stopped after claim loss or cancellation",
                extra={"investigation_id": str(run["id"]), "attempt": run["attempt"]},
            )
        except* LostClaim:
            logger.info(
                "Worker discarded result after losing its claim",
                extra={"investigation_id": str(run["id"]), "attempt": run["attempt"]},
            )
        except* Exception as exc:
            if len(exc.exceptions) == 1:
                exc = exc.exceptions[0]
            transient = _is_transient_failure(exc)
            logger.error(
                "Investigation processing failed",
                extra={
                    "investigation_id": str(run["id"]),
                    "attempt": run["attempt"],
                    "error_type": type(exc).__name__,
                },
            )
            try:
                state = store.fail(
                    run["id"],
                    run["claim_token"],
                    "Telemetry collection failed. Check the MCP service "
                    "and telemetry backends.",
                    error_code=type(exc).__name__,
                    retryable=transient,
                )
                job_transitions.add(1, {"status": state})
                logger.info(
                    "Investigation failure recorded",
                    extra={
                        "investigation_id": str(run["id"]),
                        "attempt": run["attempt"],
                        "error_type": type(exc).__name__,
                        "retryable": state == "retrying",
                    },
                )
            except Exception:
                logger.exception(
                    "Could not record investigation failure",
                    extra={
                        "investigation_id": str(run["id"]),
                        "attempt": run["attempt"],
                    },
                )
    return True


def _wait_for_work(listener, stopping: threading.Event, wait_seconds: float) -> None:
    deadline = monotonic() + wait_seconds
    while not stopping.is_set():
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        notice = next(
            listener.notifies(timeout=min(remaining, 1.0), stop_after=1), None
        )
        if notice is not None:
            return


def serve() -> None:
    configure_tracing("worker")
    dsn = database_dsn()
    logging.basicConfig(
        level=os.environ.get("OPSPILOT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    store = InvestigationStore(dsn)
    store.migrate()
    stopping = threading.Event()

    def request_stop(_signum, _frame):
        stopping.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    worker_id = os.environ.get("WORKER_ID", f"{socket.gethostname()}-{os.getpid()}")
    reconnect_delay = 1.0
    next_sample = 0.0
    while not stopping.is_set():
        listener = None
        try:
            # LISTEN before scanning closes the notification/scan race.
            listener = psycopg.connect(
                dsn,
                autocommit=True,
                connect_timeout=SETTINGS.database_connect_timeout_seconds,
            )
            listener.execute("LISTEN opspilot_jobs")
            logger.info(
                "Worker is listening for PostgreSQL job notifications",
                extra={"worker_id": worker_id},
            )
            reconnect_delay = 1.0
            while not stopping.is_set():
                if monotonic() >= next_sample:
                    depth, oldest = store.ready_queue_snapshot()
                    queue_depth.set(depth)
                    queue_oldest.set(oldest)
                    next_sample = monotonic() + 15
                if process_one(store, worker_id):
                    continue  # drain available jobs before waiting
                wait_seconds = store.seconds_until_work(SETTINGS.idle_scan_seconds)
                _wait_for_work(listener, stopping, wait_seconds)
        except (psycopg.Error, OSError):
            logger.exception("Worker queue listener disconnected; reconnecting")
            stopping.wait(reconnect_delay)
            reconnect_delay = min(30.0, reconnect_delay * 2)
        finally:
            if listener is not None:
                listener.close()


if __name__ == "__main__":
    serve()
