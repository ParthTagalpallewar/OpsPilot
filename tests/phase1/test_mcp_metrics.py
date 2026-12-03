import pytest

from opspilot.apps.mcp import backends
from opspilot.apps.mcp import main as mcp

BASELINE = ["2026-11-30T10:00:00Z", "2026-11-30T10:10:00Z"]
INCIDENT = ["2026-11-30T10:10:00Z", "2026-11-30T10:20:00Z"]


def test_metrics_tool_calculates_rates_and_preserves_provenance(monkeypatch):
    monkeypatch.setenv("OPSPILOT_PROMETHEUS_URL", "http://prometheus:9090")
    values = iter([200.0, None, 100.0, 8.0])
    queries = []

    def fake_query(_url, promql):
        queries.append(promql)
        return next(values)

    monkeypatch.setattr(backends, "_instant_query", fake_query)
    result = mcp.query_metrics("checkout", "request_error_rate", BASELINE, INCIDENT)

    before, during = result["records"]
    assert before["rate_percent"] == 0.0
    assert before["error_series_absent"] is True
    assert during["requests"] == 100.0
    assert during["errors"] == 8.0
    assert during["rate_percent"] == 8.0
    assert before["source"] == during["source"] == "prometheus"
    assert before["template_version"] == "generic-span-metrics-v1"
    assert all('service_name="checkout"' in query for query in queries)
    assert all("span_name=" not in query for query in queries)
    assert "[600000ms]" in queries[0]


def test_no_series_is_not_claimed_as_a_measured_zero(monkeypatch):
    monkeypatch.setenv("OPSPILOT_PROMETHEUS_URL", "http://prometheus:9090")
    monkeypatch.setattr(backends, "_instant_query", lambda *_: None)

    result = mcp.query_metrics("checkout", "request_error_rate", BASELINE, INCIDENT)

    assert [record["status"] for record in result["records"]] == [
        "empty",
        "empty",
    ]
    assert [record["rate_percent"] for record in result["records"]] == [None, None]


@pytest.mark.parametrize(
    "service,metric_name,baseline,incident",
    [
        ("unknown-service", "request_error_rate", BASELINE, INCIDENT),
        ("checkout", "raw_promql", BASELINE, INCIDENT),
        ("checkout", "request_error_rate", INCIDENT, BASELINE),
        ("checkout", "request_error_rate", BASELINE, [INCIDENT[0], BASELINE[1]]),
    ],
)
def test_rejects_unapproved_or_invalid_query_inputs(
    monkeypatch, service, metric_name, baseline, incident
):
    monkeypatch.setenv("OPSPILOT_PROMETHEUS_URL", "http://prometheus:9090")
    with pytest.raises(ValueError):
        mcp.query_metrics(service, metric_name, baseline, incident)


def test_mcp_handshake_discovery_and_call(monkeypatch):
    import asyncio
    import json

    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    monkeypatch.setenv("OPSPILOT_PROMETHEUS_URL", "http://prometheus:9090")
    values = iter([200.0, None, 100.0, 8.0])
    monkeypatch.setattr(backends, "_instant_query", lambda *_: next(values))

    def client_factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp.app),
            base_url="http://127.0.0.1:8001",
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    async def exercise_mcp_client():
        async with mcp.app.router.lifespan_context(mcp.app):
            async with client_factory() as http_client:
                async with streamable_http_client(
                    "http://127.0.0.1:8001/mcp", http_client=http_client
                ) as (read_stream, write_stream, _get_session_id):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        assert any(tool.name == "query_metrics" for tool in tools.tools)
                        result = await session.call_tool(
                            "query_metrics",
                            {
                                "service": "checkout",
                                "metric_name": "request_error_rate",
                                "baseline": BASELINE,
                                "incident": INCIDENT,
                            },
                        )
                        assert not result.isError
                        if result.structuredContent is not None:
                            return result.structuredContent
                        return json.loads(result.content[0].text)

    result = asyncio.run(exercise_mcp_client())
    assert result["records"][1]["rate_percent"] == 8.0
