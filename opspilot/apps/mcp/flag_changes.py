"""Read the Demo's versioned flag audit records from OpenSearch."""

import json
import re
from datetime import datetime
from urllib.request import Request

from opspilot.apps.mcp.backends import (
    BackendTimedOut,
    BackendUnavailable,
    _base_url,
    _get_json,
    _parse_bounds,
    backend_status,
)

EVENT = "feature_flag.configuration_changed"
AFFECTED_SERVICE = {
    "adFailure": "ad",
    "adHighCpu": "ad",
    "adManualGc": "ad",
    "cartFailure": "cart",
    "cartMetricCardinalityOverflow": "cart",
    "emailMemoryLeak": "email",
    "failedReadinessProbe": "cart",
    "intlShippingSlowdown": "shipping",
    "paymentFailure": "payment",
    "paymentUnreachable": "payment",
    "productCatalogFailure": "product-catalog",
    "productCatalogLockContention": "product-catalog",
    "recommendationCacheFailure": "recommendation",
    "aiRunawayAgent": "agent",
    "aiSlowResponse": "agent",
    "kafkaConsumerDead": "fraud-detection",
    "kafkaQueueProblems": "fraud-detection",
    "imageSlowLoad": "frontend",
    "loadGeneratorFloodHomepage": "frontend",
}
SAFE_VARIANT = re.compile(r"(?:on|off|[0-9]{1,5}(?:%|sec|x))\Z")
ENVIRONMENT = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
EVENT_ID = re.compile(r"[0-9a-f]{32}\Z")


def _normalize(hit, first, last, environment, allowed):
    raw = hit.get("_source", {}).get("body")
    if not isinstance(raw, str) or len(raw) > 4096:
        return None
    try:
        event = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    if (
        event.get("event") != EVENT
        or event.get("version") != 1
        or event.get("environment") != environment
    ):
        return None
    key, event_id, action = (event.get(k) for k in ("flag_key", "event_id", "action"))
    if (
        not isinstance(key, str)
        or key not in allowed
        or not isinstance(event_id, str)
        or not EVENT_ID.fullmatch(event_id)
        or action not in ("added", "updated", "removed")
    ):
        return None
    try:
        observed = datetime.fromisoformat(event["timestamp"])
        if not first <= observed < last:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    variants = {}
    for name in ("previous_variant", "new_variant"):
        value = event.get(name)
        variants[name] = (
            value if isinstance(value, str) and SAFE_VARIANT.fullmatch(value) else None
        )
    return {
        "id": f"ev_flag_{event_id}",
        "type": "flag_change",
        "source": "opensearch",
        "producer": "flagd-ui",
        "service": AFFECTED_SERVICE[key],
        "event_time": observed.isoformat(),
        "environment": environment,
        "flag_key": key,
        "action": action,
        **variants,
    }


def find_changes(
    services: list[str], environment: str, start: str, end: str, limit: int
) -> dict:
    first, last = _parse_bounds(start, end)
    if not isinstance(environment, str) or not ENVIRONMENT.fullmatch(environment):
        raise ValueError("Invalid deployment environment")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("Change search limit must be between 1 and 50")
    allowed = sorted(
        key for key, service in AFFECTED_SERVICE.items() if service in services
    )
    if not allowed:
        return {"status": "empty", "changes": []}
    query = {
        "size": min(limit * 4, 200),
        "timeout": "8s",
        "track_total_hits": False,
        "sort": [{"@timestamp": "desc"}],
        "_source": ["body"],
        "query": {
            "bool": {
                "filter": [
                    {"term": {"resource.service.name.keyword": "flagd-ui"}},
                    {
                        "range": {
                            "@timestamp": {
                                "gte": first.isoformat(),
                                "lt": last.isoformat(),
                            }
                        }
                    },
                    {"match_phrase": {"body": EVENT}},
                    {"match_phrase": {"body": environment}},
                    {
                        "bool": {
                            "should": [
                                {"match_phrase": {"body": key}} for key in allowed
                            ],
                            "minimum_should_match": 1,
                        }
                    },
                ]
            }
        },
    }
    try:
        url = _base_url("OPSPILOT_OPENSEARCH_URL")
        request = Request(
            f"{url}/otel-logs*/_search",
            data=json.dumps(query).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        response = _get_json(request, max_bytes=1_000_000, source="opensearch")
        if response.get("timed_out"):
            raise BackendTimedOut("backend_timeout")
        hits = response.get("hits", {}).get("hits")
        if (
            not isinstance(hits, list)
            or response.get("timed_out")
            or response.get("_shards", {}).get("failed")
        ):
            raise BackendUnavailable("opensearch_response_incomplete")
    except BackendUnavailable as exc:
        return {"status": backend_status(exc), "reason": str(exc), "changes": []}
    changes = {}
    for hit in hits:
        record = _normalize(hit, first, last, environment, allowed)
        if record:
            changes[record["id"]] = record
    result = list(changes.values())[:limit]
    return {"status": "ok" if result else "empty", "changes": result}
