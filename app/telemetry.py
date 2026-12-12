"""OpenTelemetry setup (control 24). Spans are exported over OTLP only when
``OTEL_EXPORTER_OTLP_ENDPOINT`` is set; otherwise the API is a cheap no-op."""

from __future__ import annotations

import logging
import os

from opentelemetry import trace

logger = logging.getLogger(__name__)
_configured = False


def setup_tracing(service_name: str) -> None:
    global _configured
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if _configured or not endpoint:
        return
    try:
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=endpoint.startswith("http://"))))
        trace.set_tracer_provider(provider)
        _configured = True
    except Exception as exc:  # noqa: BLE001 - telemetry must never break the app
        logger.warning("OpenTelemetry setup failed (%s)", type(exc).__name__)
