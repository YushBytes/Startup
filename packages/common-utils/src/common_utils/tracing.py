"""OpenTelemetry setup. Spans are exported only when an OTLP endpoint is configured."""

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

tracer = trace.get_tracer("startup")


def setup_tracing(service: str, environment: str, otlp_endpoint: str | None) -> None:
    provider = TracerProvider(
        resource=Resource.create({"service.name": service, "deployment.environment.name": environment})
    )
    if otlp_endpoint:
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint)))
    trace.set_tracer_provider(provider)


def current_trace_parent() -> str | None:
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier.get("traceparent")


def context_from(trace_parent: str | None) -> Context:
    return propagate.extract({"traceparent": trace_parent} if trace_parent else {})
