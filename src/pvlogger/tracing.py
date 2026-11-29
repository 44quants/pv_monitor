"""OpenTelemetry tracing setup.

Tracing in pvlogger is deliberately small and high-value: one trace per polling
cycle, one span per RTU read. That makes bus faults (which register block,
how often, CRC vs timeout) inspectable in Jaeger without needing a full
collector. If no OTLP endpoint is configured, tracing is a no-op and the
poller overhead is negligible.
"""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from . import __version__
from .deye_sg05lp3 import MODEL

SERVICE = "pvlogger"


def configure_tracing(otlp_endpoint: str | None = None) -> trace.Tracer:
    """Return a tracer. With ``otlp_endpoint`` set, spans go to OTLP (e.g. Jaeger)."""
    if not otlp_endpoint:
        # No SDK installed in the global path → no-op tracer, zero overhead.
        return trace.get_tracer(SERVICE)

    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter,
    )

    resource = Resource.create(
        {
            "service.name": SERVICE,
            "service.version": __version__,
            "service.instance.id": "pvlogger",
            "pvlogger.inverter.model": MODEL,
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True))
    )
    trace.set_tracer_provider(provider)
    return trace.get_tracer(SERVICE)


def shutdown_tracing() -> None:
    provider = trace.get_tracer_provider()
    if hasattr(provider, "shutdown"):
        provider.shutdown()
