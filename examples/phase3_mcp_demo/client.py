"""Run a deterministic multi-tool incident investigation over MCP fixtures."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def _call(session: ClientSession, name: str, arguments: dict) -> dict:
    result = await session.call_tool(name, arguments=arguments)
    if result.isError:
        message = next(
            (item.text for item in result.content if hasattr(item, "text")),
            f"MCP tool {name} failed",
        )
        raise RuntimeError(message)
    if isinstance(result.structuredContent, dict):
        return result.structuredContent
    text = next((item.text for item in result.content if hasattr(item, "text")), None)
    if text is None:
        raise RuntimeError(f"MCP tool {name} returned no content")
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise RuntimeError(f"MCP tool {name} returned a non-object")
    return payload


async def investigate(question: str) -> dict:
    """Plan tools deterministically and reduce their outputs into a report."""
    lowered = question.casefold()
    if "checkout" not in lowered or not any(
        term in lowered for term in ("fail", "error", "down")
    ):
        raise ValueError("Demo planner supports checkout failure questions only")

    now = datetime.now(UTC)
    baseline = [now - timedelta(minutes=20), now - timedelta(minutes=10)]
    incident = [now - timedelta(minutes=5), now - timedelta(minutes=1)]

    def fmt(value):
        return value.isoformat()

    incident_start, incident_end = map(fmt, incident)
    windows = {
        "baseline": list(map(fmt, baseline)),
        "incident": list(map(fmt, incident)),
    }

    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "examples.phase3_mcp_demo.server"],
        cwd=Path(__file__).resolve().parents[2],
    )
    async with stdio_client(parameters) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            available = {tool.name for tool in (await session.list_tools()).tools}
            required = {"query_error_rate", "search_traces", "search_logs"}
            if not required <= available:
                raise RuntimeError(
                    f"MCP server is missing tools: {required - available}"
                )

            metrics = await _call(
                session,
                "query_error_rate",
                {"service": "checkout", "windows": windows},
            )
            measurements = {row["window"]: row for row in metrics["measurements"]}
            baseline_rate = measurements["baseline"]["error_rate_percent"]
            incident_rate = measurements["incident"]["error_rate_percent"]
            if incident_rate <= baseline_rate:
                return {
                    "summary": (
                        "The fixture metrics do not show an increased checkout "
                        "error rate."
                    ),
                    "evidence": [metrics],
                }

            traces = await _call(
                session,
                "search_traces",
                {
                    "service": "checkout",
                    "start": incident_start,
                    "end": incident_end,
                    "limit": 20,
                },
            )
            trace = next(iter(traces.get("traces", [])), None)
            logs = {"logs": []}
            if trace:
                logs = await _call(
                    session,
                    "search_logs",
                    {
                        "service": "payment",
                        "start": incident_start,
                        "end": incident_end,
                        "trace_id": trace["trace_id"],
                        "limit": 20,
                    },
                )

    payment_error = next(iter(logs.get("logs", [])), None)
    if payment_error:
        summary = (
            f"Checkout errors rose from {baseline_rate}% to {incident_rate}%. "
            f"A failed payment span in the same trace has a matching log: "
            f"{payment_error['message']}"
        )
    elif trace:
        summary = (
            f"Checkout errors rose from {baseline_rate}% to {incident_rate}%, "
            "and a failed trace was found, but no matching payment log was available."
        )
    else:
        summary = (
            f"Checkout errors rose from {baseline_rate}% to {incident_rate}%, "
            "but no failed trace was found for the incident window."
        )
    return {
        "question": question,
        "window": {"baseline": windows["baseline"], "incident": windows["incident"]},
        "summary": summary,
        "evidence": {
            "metrics": metrics,
            "traces": traces,
            "logs": logs,
        },
        "tool_calls": 3 if trace else 2,
        "planner_calls": 0,
    }


def main() -> None:
    question = " ".join(sys.argv[1:]) or "Why did checkout fail?"
    print(json.dumps(asyncio.run(investigate(question)), indent=2))


if __name__ == "__main__":
    main()
