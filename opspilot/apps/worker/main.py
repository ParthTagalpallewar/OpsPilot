"""Phase 1 worker and bounded telemetry investigation workflow."""

import asyncio
import json
import logging
import os

import httpx
import psycopg
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from opspilot.investigations import InvestigationStore

logger = logging.getLogger(__name__)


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


def process_one(store: InvestigationStore) -> bool:
    run = store.claim_next()
    if not run:
        return False
    try:
        selection = select_tool(run["question"])
        result = mcp_call(run, selection) if selection else None
        report = build_report(run, selection, result)
        store.complete(run["id"], report, report["evidence"])
    except Exception as exc:
        logger.error(
            "Investigation processing failed",
            extra={
                "investigation_id": run["id"],
                "error_type": type(exc).__name__,
            },
        )
        store.fail(
            run["id"],
            "Telemetry collection failed. Check MCP and Prometheus availability.",
        )
    return True


def serve() -> None:
    dsn = os.environ["OPSPILOT_DATABASE_DSN"]
    store = InvestigationStore(dsn)
    store.migrate()
    listener = psycopg.connect(dsn, autocommit=True)
    listener.execute("LISTEN opspilot_jobs")
    while True:
        if process_one(store):
            continue
        # The job row is durable; notifications only reduce wake-up latency.
        next(listener.notifies(timeout=60, stop_after=1), None)


if __name__ == "__main__":
    serve()
