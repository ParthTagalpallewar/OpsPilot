"""Recoverable worker and bounded telemetry investigation workflow."""

import asyncio
import json
import logging
import os
import signal
import socket
import threading
from contextlib import contextmanager
from urllib.error import HTTPError, URLError

import httpx
import psycopg
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from opspilot.config import JobSettings
from opspilot.investigations import InvestigationStore, LostClaim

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
    """Map the one supported Phase 1 question family to an MCP intent."""
    words = question.casefold()
    if "checkout" in words and any(word in words for word in ("fail", "error")):
        return {"service": "checkout", "intent": "request_error_rate"}
    return None


async def _mcp_tool_call(url: str, arguments: dict) -> dict:
    """Use the official MCP client to discover and invoke the metrics tool."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(45.0)) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (
            read_stream,
            write_stream,
            _get_session_id,
        ):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = await session.list_tools()
                if not any(tool.name == "query_metrics" for tool in tools.tools):
                    raise ValueError("MCP server does not expose query_metrics")
                result = await session.call_tool("query_metrics", arguments=arguments)
                if result.isError:
                    message = next(
                        (item.text for item in result.content if hasattr(item, "text")),
                        "MCP tool failed",
                    )
                    raise ValueError(message)
                structured = result.structuredContent
                if isinstance(structured, dict):
                    return structured
                text_content = next(
                    (item.text for item in result.content if hasattr(item, "text")),
                    None,
                )
                if text_content is None:
                    raise ValueError("MCP tool returned no JSON result")
                content = json.loads(text_content)
                if not isinstance(content, dict):
                    raise ValueError("MCP tool returned a non-object result")
                return content


def mcp_call(run: dict, selection: dict[str, str]) -> dict:
    """Call the standalone MCP server for this run's immutable windows."""
    url = os.environ.get("OPSPILOT_MCP_URL", "http://mcp:8001/mcp")
    arguments = {
        "service": selection["service"],
        "intent": selection["intent"],
        "baseline": [
            run["baseline_start"].isoformat(),
            run["baseline_end"].isoformat(),
        ],
        "incident": [
            run["incident_start"].isoformat(),
            run["incident_end"].isoformat(),
        ],
    }
    return asyncio.run(_mcp_tool_call(url, arguments))


def build_report(
    run: dict, selection: dict[str, str] | None, tool_result: dict | None
) -> dict:
    if selection is None:
        return {
            "outcome": "unsupported",
            "summary": "Phase 1 supports questions about checkout failures or errors.",
            "observations": [],
            "evidence": [],
        }

    records = tool_result["records"]
    before, during = records
    if before["rate_percent"] is None or during["rate_percent"] is None:
        usable_records = [
            record for record in records if record["rate_percent"] is not None
        ]
        missing_phases = [
            record["phase"] for record in records if record["rate_percent"] is None
        ]
        return {
            "outcome": "insufficient_evidence",
            "summary": (
                "Not enough sampled checkout requests to compare the baseline "
                "and incident windows; no usable samples in "
                f"{', '.join(missing_phases)}."
            ),
            "observations": [],
            "evidence": usable_records,
        }

    delta = round(during["rate_percent"] - before["rate_percent"], 3)
    if delta > 0:
        comparison = (
            f"rose from {before['rate_percent']}% to {during['rate_percent']}% "
            f"({delta} percentage points)"
        )
    elif delta < 0:
        comparison = (
            f"fell from {before['rate_percent']}% to {during['rate_percent']}% "
            f"({abs(delta)} percentage points)"
        )
    else:
        comparison = f"remained at {during['rate_percent']}%"
    statement = (
        f"Checkout's error rate {comparison}. Metrics show frequency, not the "
        "cause of each failure."
    )
    return {
        "outcome": "completed",
        "question": run["question"],
        "service": "checkout",
        "anchor_at": run["anchor_at"].isoformat(),
        "baseline": [
            run["baseline_start"].isoformat(),
            run["baseline_end"].isoformat(),
        ],
        "incident": [
            run["incident_start"].isoformat(),
            run["incident_end"].isoformat(),
        ],
        "summary": statement,
        "observations": [
            {"statement": statement, "evidence_ids": [before["id"], during["id"]]}
        ],
        "evidence": records,
    }


def process_one(store: InvestigationStore, worker_id: str | None = None) -> bool:
    run = store.claim_next(
        worker_id or f"{socket.gethostname()}-{os.getpid()}",
        SETTINGS.lease_seconds,
    )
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
            if not store.record_progress(
                run["id"], run["claim_token"], "plan", "Selecting the telemetry check."
            ):
                raise JobCancelled
            _ensure_claim_active(store, run, lost)
            selection = select_tool(run["question"])
            if selection:
                if not store.record_progress(
                    run["id"], run["claim_token"], "collect", "Collecting telemetry."
                ):
                    raise JobCancelled
                result = mcp_call(run, selection)
            else:
                result = None
            _ensure_claim_active(store, run, lost)
            report = build_report(run, selection, result)
            if not store.record_progress(
                run["id"], run["claim_token"], "report", "Preparing the report."
            ):
                raise JobCancelled
            completed = store.complete(
                run["id"], run["claim_token"], report, report["evidence"]
            )
            logger.info(
                "Investigation processing stopped",
                extra={
                    "investigation_id": str(run["id"]),
                    "attempt": run["attempt"],
                    "outcome": "completed" if completed else "cancelled",
                },
            )
        except JobCancelled:
            store.cancel_claim(run["id"], run["claim_token"])
            logger.info(
                "Investigation stopped after claim loss or cancellation",
                extra={"investigation_id": str(run["id"]), "attempt": run["attempt"]},
            )
        except LostClaim:
            logger.info(
                "Worker discarded result after losing its claim",
                extra={"investigation_id": str(run["id"]), "attempt": run["attempt"]},
            )
        except Exception as exc:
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
                    "Telemetry collection failed. Check MCP and "
                    "Prometheus availability.",
                    error_code=type(exc).__name__,
                    retryable=transient,
                )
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


def serve() -> None:
    dsn = os.environ["OPSPILOT_DATABASE_DSN"]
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
                if process_one(store, worker_id):
                    continue  # drain available jobs before waiting
                wait_seconds = store.seconds_until_work(SETTINGS.idle_scan_seconds)
                next(listener.notifies(timeout=wait_seconds, stop_after=1), None)
        except (psycopg.Error, OSError):
            logger.exception("Worker queue listener disconnected; reconnecting")
            stopping.wait(reconnect_delay)
            reconnect_delay = min(30.0, reconnect_delay * 2)
        finally:
            if listener is not None:
                listener.close()


if __name__ == "__main__":
    serve()
