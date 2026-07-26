"""
OpenTelemetry setup for RAG Pipeline services.
Provides unified tracing and metrics initialization.
"""

import logging
from collections.abc import Callable
from functools import wraps
from time import time
from typing import Any, TypeVar

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])

# Global providers
_tracer: trace.Tracer | None = None
_meter: metrics.Meter | None = None
_query_latency_histogram: metrics.Histogram | None = None
_ingestion_counter: metrics.Counter | None = None
_error_counter: metrics.Counter | None = None
_llm_token_counter: metrics.Counter | None = None


def init_telemetry(
    service_name: str,
    otlp_endpoint: str = "http://jaeger:4317",
    enable_metrics: bool = True,
) -> None:
    """Initialize OpenTelemetry tracing and metrics for a service."""
    global _tracer, _meter, _query_latency_histogram
    global _ingestion_counter, _error_counter, _llm_token_counter

    resource = Resource.create({SERVICE_NAME: service_name})

    # Tracing
    tracer_provider = TracerProvider(resource=resource)
    span_exporter = OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True)
    tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
    trace.set_tracer_provider(tracer_provider)
    _tracer = trace.get_tracer(service_name)

    if enable_metrics:
        # Metrics
        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=otlp_endpoint, insecure=True),
            export_interval_millis=15000,
        )
        meter_provider = MeterProvider(
            resource=resource, metric_readers=[metric_reader]
        )
        metrics.set_meter_provider(meter_provider)
        _meter = metrics.get_meter(service_name)

        # Pre-register common metrics
        _query_latency_histogram = _meter.create_histogram(
            name="rag_query_latency_ms",
            description="Query processing latency in milliseconds",
            unit="ms",
        )

        _ingestion_counter = _meter.create_counter(
            name="rag_ingestion_docs_processed",
            description="Number of documents processed",
            unit="1",
        )

        _error_counter = _meter.create_counter(
            name="rag_errors_total",
            description="Total error count by type",
            unit="1",
        )

        _llm_token_counter = _meter.create_counter(
            name="rag_llm_tokens_total",
            description="Total LLM tokens used by model",
            unit="1",
        )

    logger.info(
        "Telemetry initialized: service=%s endpoint=%s", service_name, otlp_endpoint
    )


def get_tracer() -> trace.Tracer:
    if _tracer is None:
        raise RuntimeError("Telemetry not initialized. Call init_telemetry() first.")
    return _tracer


def get_meter() -> metrics.Meter:
    if _meter is None:
        raise RuntimeError("Telemetry not initialized. Call init_telemetry() first.")
    return _meter


def traced(name: str | None = None, attrs_fn: Callable[..., dict[str, str]] | None = None) -> Callable[[F], F]:
    """Decorator: wrap a function in an OpenTelemetry span."""

    def decorator(func: F) -> F:
        span_name = name or func.__qualname__

        @wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            tracer = get_tracer()
            attributes = attrs_fn(*args, **kwargs) if attrs_fn else {}
            with tracer.start_as_current_span(span_name, attributes=attributes) as span:
                start = time()
                try:
                    result = await func(*args, **kwargs)
                    span.set_attribute("success", True)
                    span.set_attribute("duration_ms", (time() - start) * 1000)
                    return result
                except Exception as e:
                    span.set_attribute("success", False)
                    span.set_attribute("error", str(e))
                    span.record_exception(e)
                    if _error_counter:
                        _error_counter.add(1, {"type": type(e).__name__})
                    raise

        @wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            tracer = get_tracer()
            attributes = attrs_fn(*args, **kwargs) if attrs_fn else {}
            with tracer.start_as_current_span(span_name, attributes=attributes) as span:
                start = time()
                try:
                    result = func(*args, **kwargs)
                    span.set_attribute("success", True)
                    span.set_attribute("duration_ms", (time() - start) * 1000)
                    return result
                except Exception as e:
                    span.set_attribute("success", False)
                    span.set_attribute("error", str(e))
                    span.record_exception(e)
                    if _error_counter:
                        _error_counter.add(1, {"type": type(e).__name__})
                    raise

        import asyncio

        if asyncio.iscoroutinefunction(func):
            return async_wrapper  # type: ignore[return-value]
        return sync_wrapper  # type: ignore[return-value]

    return decorator


def record_query_latency(latency_ms: float, tenant_id: str = "unknown") -> None:
    if _query_latency_histogram:
        _query_latency_histogram.record(latency_ms, {"tenant_id": tenant_id})


def record_ingestion(count: int = 1, source_type: str = "unknown") -> None:
    if _ingestion_counter:
        _ingestion_counter.add(count, {"source_type": source_type})


def record_llm_tokens(
    prompt_tokens: int, completion_tokens: int, model: str = "unknown"
) -> None:
    if _llm_token_counter:
        _llm_token_counter.add(
            prompt_tokens, {"model": model, "token_type": "prompt"}
        )
        _llm_token_counter.add(
            completion_tokens, {"model": model, "token_type": "completion"}
        )


def record_error(error_type: str) -> None:
    if _error_counter:
        _error_counter.add(1, {"type": error_type})
