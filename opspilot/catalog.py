"""Validated service catalog shared by the planner and telemetry tools."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

SERVICE_ID = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
LABEL_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
LABEL_VALUE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")
METRIC_INTENTS = {"request_error_rate", "request_rate", "latency_p95"}
SIGNALS = {"metrics", "traces", "logs"}


@dataclass(frozen=True)
class ServiceDefinition:
    id: str
    display_name: str
    aliases: tuple[str, ...]
    prometheus_service_name: str
    jaeger_service_name: str
    loki_service_label: str
    loki_service_value: str
    dependencies: tuple[str, ...]
    metric_intents: tuple[str, ...]
    signals: tuple[str, ...]

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "aliases": list(self.aliases),
            "dependencies": list(self.dependencies),
            "metric_intents": list(self.metric_intents),
            "signals": list(self.signals),
        }


class ServiceCatalog:
    """Immutable in-memory catalog loaded from one versioned JSON document."""

    def __init__(self, services: list[ServiceDefinition]):
        if not services:
            raise ValueError("Service catalog must include at least one service")
        self._services = {service.id: service for service in services}
        if len(self._services) != len(services):
            raise ValueError("Service catalog contains duplicate IDs")
        for service in services:
            unknown = set(service.dependencies) - self._services.keys()
            if unknown:
                raise ValueError(
                    f"{service.id} has unknown dependencies: "
                    f"{', '.join(sorted(unknown))}"
                )

    @classmethod
    def load(cls, path: str | Path | None = None) -> ServiceCatalog:
        source = Path(
            path
            or os.environ.get("OPSPILOT_SERVICE_CATALOG", "").strip()
            or Path(__file__).with_name("service_catalog.json")
        )
        try:
            document = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("Unable to load the configured service catalog") from exc
        if not isinstance(document, dict) or document.get("version") != 1:
            raise ValueError("Service catalog must use schema version 1")
        rows = document.get("services")
        if not isinstance(rows, list):
            raise ValueError("Service catalog 'services' must be an array")
        return cls([cls._parse_service(row) for row in rows])

    @staticmethod
    def _parse_service(row: Any) -> ServiceDefinition:
        fields = {
            "id",
            "display_name",
            "aliases",
            "prometheus_service_name",
            "jaeger_service_name",
            "loki_service_label",
            "loki_service_value",
            "dependencies",
            "metric_intents",
            "signals",
        }
        if not isinstance(row, dict) or set(row) != fields:
            raise ValueError("Each catalog service must use the exact version 1 fields")
        strings = (
            row["id"],
            row["display_name"],
            row["prometheus_service_name"],
            row["jaeger_service_name"],
            row["loki_service_label"],
            row["loki_service_value"],
        )
        if not all(isinstance(value, str) and value.strip() for value in strings):
            raise ValueError(
                "Service identity and backend labels must be nonempty text"
            )
        service_id = row["id"]
        if not SERVICE_ID.fullmatch(service_id):
            raise ValueError(f"Invalid service ID: {service_id}")
        if not LABEL_NAME.fullmatch(row["loki_service_label"]):
            raise ValueError(f"Invalid Loki label name for service {service_id}")
        if any(
            not LABEL_VALUE.fullmatch(row[key])
            for key in (
                "prometheus_service_name",
                "jaeger_service_name",
                "loki_service_value",
            )
        ):
            raise ValueError(f"Unsafe backend label value for service {service_id}")
        aliases = ServiceCatalog._string_list(row["aliases"], "aliases", service_id)
        if not aliases:
            raise ValueError(f"Service {service_id} needs at least one alias")
        metric_intents = ServiceCatalog._string_list(
            row["metric_intents"], "metric_intents", service_id
        )
        signals = ServiceCatalog._string_list(row["signals"], "signals", service_id)
        if not metric_intents or set(metric_intents) - METRIC_INTENTS:
            raise ValueError(f"Service {service_id} has invalid metric_intents")
        if not signals or set(signals) - SIGNALS:
            raise ValueError(f"Service {service_id} has invalid signals")
        dependencies = ServiceCatalog._string_list(
            row["dependencies"], "dependencies", service_id
        )
        return ServiceDefinition(
            id=service_id,
            display_name=row["display_name"].strip(),
            aliases=tuple(alias.strip() for alias in aliases),
            prometheus_service_name=row["prometheus_service_name"],
            jaeger_service_name=row["jaeger_service_name"],
            loki_service_label=row["loki_service_label"],
            loki_service_value=row["loki_service_value"],
            dependencies=tuple(dependencies),
            metric_intents=tuple(metric_intents),
            signals=tuple(signals),
        )

    @staticmethod
    def _string_list(value: Any, field: str, service_id: str) -> list[str]:
        if (
            not isinstance(value, list)
            or any(not isinstance(item, str) or not item.strip() for item in value)
            or len({item.strip().casefold() for item in value}) != len(value)
        ):
            raise ValueError(f"Service {service_id} has invalid {field}")
        return [item.strip() for item in value]

    def get(self, service_id: str) -> ServiceDefinition | None:
        return self._services.get(service_id)

    def resolve_backend_name(self, value: str) -> ServiceDefinition | None:
        normalized = value.casefold()
        for service in self.services:
            if normalized in {
                service.id,
                service.prometheus_service_name.casefold(),
                service.jaeger_service_name.casefold(),
                service.loki_service_value.casefold(),
            }:
                return service
        return None

    @cached_property
    def services(self) -> tuple[ServiceDefinition, ...]:
        return tuple(self._services.values())

    def public_services(self) -> list[dict[str, Any]]:
        return [service.public_dict() for service in self.services]

    def resolve_question(self, question: str) -> ServiceDefinition | None:
        normalized = question.casefold()
        matches = []
        for service in self.services:
            for alias in service.aliases:
                pattern = rf"(?<![a-z0-9]){re.escape(alias.casefold())}(?![a-z0-9])"
                if re.search(pattern, normalized):
                    matches.append((len(alias), service))
                    break
        if not matches:
            return None
        longest = max(length for length, _ in matches)
        winners = {
            service.id: service for length, service in matches if length == longest
        }
        return next(iter(winners.values())) if len(winners) == 1 else None


CATALOG = ServiceCatalog.load()
