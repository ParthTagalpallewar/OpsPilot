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
from opspilot.config import MAX_MODEL_CALLS_PER_INVESTIGATION, JobSettings, database_dsn
from opspilot.investigation_states import InvestigationStatus, ProgressStage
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


"""
In OpsPilot, that block starts the heartbeat thread before the worker processes a job
and tells the thread to stop when processing ends.
"""


@contextmanager
def maintain_claim(store: InvestigationStore, claimed_investigation: dict):
    """Renew claim ownership independently of a potentially slow MCP call."""
    lost = threading.Event()
    stopped = threading.Event()
    run_id, token = claimed_investigation["id"], claimed_investigation["claim_token"]

    def renew():
        """
        Read it as “Wait up to 30 seconds by default. If stopped is set during that
        wait, wake up and exit. If the time runs out,
        send a heartbeat.” If the heartbeat fails or the worker sees a cancellation
        request, renew() calls lost.set() and exits.
        """
        while not stopped.wait(SETTINGS.heartbeat_seconds):
            try:
                if not store.heartbeat(run_id, token, SETTINGS.lease_seconds):
                    lost.set()
                    return
                logger.debug(
                    "Investigation lease renewed",
                    extra={
                        "investigation_id": str(run_id),
                        "attempt": claimed_investigation["attempt"],
                        "worker_id": claimed_investigation["worker_id"],
                    },
                )
                if store.is_cancel_requested(run_id, token):
                    lost.set()
                    return
            except Exception:
                logger.exception(
                    "Worker lease heartbeat failed",
                    extra={
                        "investigation_id": str(run_id),
                        "attempt": claimed_investigation["attempt"],
                    },
                )
                lost.set()
                return

    thread = threading.Thread(target=renew, name=f"lease-{run_id}", daemon=True)
    # startes the heartbeat renewal job...
    thread.start()
    try:
        yield lost  # start executing with block
    finally:
        stopped.set()
        thread.join(timeout=SETTINGS.heartbeat_seconds + 1)


def _ensure_claim_active(
    store: InvestigationStore, claimed_investigation: dict, lost: threading.Event
):
    if lost.is_set() or store.is_cancel_requested(
        claimed_investigation["id"], claimed_investigation["claim_token"]
    ):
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
    service, metric_name = plan.metric_targets[0]
    return {"service": service.id, "metric_name": metric_name}


"""
@instrument("worker.run") is a Python decorator.
It wraps process_one() so OpsPilot can measure how long each call takes and show it in
an OpenTelemetry trace. "worker.run" is the label for that measurement.
"""


@instrument("worker.run")
def process_one(store: InvestigationStore, worker_id: str | None = None) -> bool:
    with start_span("opspilot.worker.claim") as span:
        claimed_investigation = store.claim_next(
            worker_id or f"{socket.gethostname()}-{os.getpid()}",
            SETTINGS.lease_seconds,
        )
        if claimed_investigation:
            waited = max(
                0,
                (
                    datetime.now(UTC) - claimed_investigation["received_at"]
                ).total_seconds(),
            )
            if claimed_investigation["attempt"] == 1:
                queue_wait.record(waited)
            span.set_attribute("opspilot.run_id", str(claimed_investigation["id"]))
            span.set_attribute("opspilot.request_age_seconds", waited)
            span.set_attribute("opspilot.attempt", claimed_investigation["attempt"])
    if not claimed_investigation:
        return False
    logger.info(
        "Investigation claimed",
        extra={
            "investigation_id": str(claimed_investigation["id"]),
            "attempt": claimed_investigation["attempt"],
            "worker_id": claimed_investigation["worker_id"],
        },
    )

    # doing this now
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
                    raise JobCancelled

            def reserve_investigation_call(call_type: str):
                return store.reserve_call(
                    claimed_investigation["id"],
                    claimed_investigation["claim_token"],
                    call_type,
                )

            progress(ProgressStage.PLAN, "Resolving services and metric names.")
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
                        claimed_investigation["id"],
                        claimed_investigation["claim_token"],
                        inputs,
                        outputs,
                        cost,
                    )

                model.on_usage = record_usage
            collection = collect(
                claimed_investigation,
                on_stage=progress,
                model=model,
                reserve_investigation_call=reserve_investigation_call,
            )
            _ensure_claim_active(store, claimed_investigation, lost)
            progress(
                ProgressStage.CORRELATE, "Connecting metrics, spans, and matching logs."
            )
            report, evidence = build_report(claimed_investigation, collection, CATALOG)
            findings = report["observations"]
            if (
                model is not None
                and 0 < report["model_calls"] < MAX_MODEL_CALLS_PER_INVESTIGATION
                and len(findings) >= 5
            ):
                progress(
                    ProgressStage.SYNTHESIS,
                    "Choosing which verified findings to present first.",
                )
                slot = reserve_investigation_call("model")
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
                            ProgressStage.GUARDRAIL,
                            "Keeping the deterministic order of findings.",
                        )
            report["model_usage"] = store.model_usage(claimed_investigation["id"])
            progress(ProgressStage.REPORT, "Preparing the evidence-backed report.")
            try:
                validate_publication(report, evidence)
            except ReportGuardRejected:
                progress(
                    ProgressStage.GUARDRAIL,
                    "Report publication blocked by citation validation.",
                )
                raise
            completed = store.complete(
                claimed_investigation["id"],
                claimed_investigation["claim_token"],
                report,
                evidence,
            )
            status = (
                InvestigationStatus.COMPLETED
                if completed
                else InvestigationStatus.CANCELLED
            )
            job_transitions.add(1, {"status": status.value})
            logger.info(
                "Investigation processing stopped",
                extra={
                    "investigation_id": str(claimed_investigation["id"]),
                    "attempt": claimed_investigation["attempt"],
                    "outcome": status.value,
                },
            )
        except* JobCancelled:
            store.cancel_claim(
                claimed_investigation["id"], claimed_investigation["claim_token"]
            )
            logger.info(
                "Investigation stopped after claim loss or cancellation",
                extra={
                    "investigation_id": str(claimed_investigation["id"]),
                    "attempt": claimed_investigation["attempt"],
                },
            )
        except* LostClaim:
            logger.info(
                "Worker discarded result after losing its claim",
                extra={
                    "investigation_id": str(claimed_investigation["id"]),
                    "attempt": claimed_investigation["attempt"],
                },
            )
        except* Exception as exc:
            if len(exc.exceptions) == 1:
                exc = exc.exceptions[0]
            transient = _is_transient_failure(exc)
            logger.error(
                "Investigation processing failed",
                extra={
                    "investigation_id": str(claimed_investigation["id"]),
                    "attempt": claimed_investigation["attempt"],
                    "error_type": type(exc).__name__,
                },
            )
            try:
                state = store.fail(
                    claimed_investigation["id"],
                    claimed_investigation["claim_token"],
                    "Telemetry collection failed. Check the MCP service "
                    "and telemetry backends.",
                    error_code=type(exc).__name__,
                    retryable=transient,
                )
                job_transitions.add(1, {"status": state})
                logger.info(
                    "Investigation failure recorded",
                    extra={
                        "investigation_id": str(claimed_investigation["id"]),
                        "attempt": claimed_investigation["attempt"],
                        "error_type": type(exc).__name__,
                        "retryable": state == InvestigationStatus.RETRYING,
                    },
                )
            except Exception:
                logger.exception(
                    "Could not record investigation failure",
                    extra={
                        "investigation_id": str(claimed_investigation["id"]),
                        "attempt": claimed_investigation["attempt"],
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
    store.initialize_schema()
    stopping = threading.Event()

    def request_stop(_signum, _frame):
        stopping.set()

    """
    A signal is a message sent to a running process.
      Pressing Ctrl+C in the worker’s terminal usually sends SIGINT.
      Docker normally sends SIGTERM when it asks a container to sto
    """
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
                """
                For every 15 sec it updates metrices like depth and oldest job
                """
                if monotonic() >= next_sample:
                    """
                        depth: get number of job that are waiting for worker,
                        oldest: oldest job waiting time from now in seconds
                    """
                    depth, oldest = store.ready_queue_snapshot()
                    queue_depth.set(depth)
                    queue_oldest.set(oldest)
                    next_sample = monotonic() + 15
                if process_one(store, worker_id):
                    continue  # drain available jobs before waiting

                # todo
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
