"""Configure tracing for OpsPilot's own API, worker, and MCP execution."""

import base64
import os
from contextlib import contextmanager
from functools import wraps
from inspect import iscoroutinefunction
from time import monotonic
from urllib.parse import urlsplit

from opentelemetry import metrics, trace

tracer = trace.get_tracer("opspilot")

meter = metrics.get_meter("opspilot")
stage_duration = meter.create_histogram("opspilot.stage.duration", unit="s")
queue_wait = meter.create_histogram("opspilot.queue.wait", unit="s")
queue_depth = meter.create_gauge("opspilot.queue.depth", unit="{job}")
queue_oldest = meter.create_gauge("opspilot.queue.oldest", unit="s")
job_transitions = meter.create_counter("opspilot.job.transitions", unit="{job}")
model_tokens = meter.create_counter("opspilot.model.tokens", unit="{token}")


def start_span(name: str, **options):
    # Exception messages can quote capture content, so spans never record them.
    return tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False, **options
    )


def instrument(stage: str):
    """Record timing without capturing arguments, results, or exception messages."""

    def decorate(function):
        if iscoroutinefunction(function):

            @wraps(function)
            async def wrapped(*args, **kwargs):
                with stage_span(stage):
                    return await function(*args, **kwargs)
        else:

            @wraps(function)
            def wrapped(*args, **kwargs):
                with stage_span(stage):
                    return function(*args, **kwargs)

        return wrapped

    return decorate


@contextmanager
def stage_span(stage: str):
    before = monotonic()
    with start_span(f"opspilot.{stage}") as span:
        try:
            yield span
        except Exception:
            span.set_status(trace.StatusCode.ERROR)
            raise
        finally:
            stage_duration.record(monotonic() - before, {"stage": stage})


def langfuse_export_config() -> tuple[str, dict[str, str]]:
    host = os.environ.get("LANGFUSE_HOST", "").strip()
    public = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    url = urlsplit(host)
    loopback = url.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not public
        or not secret
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not (url.scheme == "https" or (url.scheme == "http" and loopback))
    ):
        raise ValueError("Configure a Langfuse HTTPS host and both project keys")
    encoded = base64.b64encode(f"{public}:{secret}".encode()).decode()
    return f"{host.rstrip('/')}/api/public/otel/v1/traces", {
        "Authorization": f"Basic {encoded}",
        "x-langfuse-ingestion-version": "4",
    }


"""
manages output or logs and duration it takes for span and incident.
"""


def configure_tracing(role: str = "api") -> None:
    mode = os.environ.get("OPSPILOT_TRACING", "").strip().lower()
    if not mode:
        return
    if mode not in {"console", "otlp", "langfuse"}:
        raise ValueError("OPSPILOT_TRACING must be console, otlp, or langfuse")

    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

    resource = Resource.create({"service.name": f"opspilot-{role}"})
    provider = TracerProvider(resource=resource)
    if mode in {"otlp", "langfuse"}:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )

        if mode == "langfuse":
            endpoint, headers = langfuse_export_config()
            exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers)
        else:
            exporter = OTLPSpanExporter()
    else:
        import sys

        exporter = ConsoleSpanExporter(out=sys.stderr)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    if mode == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        reader = PeriodicExportingMetricReader(OTLPMetricExporter())
        metrics.set_meter_provider(
            MeterProvider(resource=resource, metric_readers=[reader])
        )
