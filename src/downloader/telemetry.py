"""OpenTelemetry distributed tracing setup and context propagation helpers."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from . import __version__
from .config import TelemetryConfig

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter

_otel_propagate: Any = None
_otel_trace: Any = None
_OtelContext: Any = None
_OTEL_AVAILABLE = False

try:
    from opentelemetry import propagate as _imported_propagate
    from opentelemetry import trace as _imported_trace
    from opentelemetry.context import Context as _imported_context

    _otel_propagate = _imported_propagate
    _otel_trace = _imported_trace
    _OtelContext = _imported_context
    _OTEL_AVAILABLE = True
except ImportError:
    pass

logger = logging.getLogger(__name__)

_provider: TracerProvider | None = None
_instrumented_app: Any = None
_global_instrumented = False


class _NoopSpan:
    def set_attribute(self, _key: str, _value: Any) -> None:
        return None

    def record_exception(self, _exc: BaseException) -> None:
        return None

    def set_status(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _NoopTracer:
    @contextmanager
    def start_as_current_span(self, _name: str, **_kwargs: Any) -> Iterator[_NoopSpan]:
        yield _NoopSpan()


_NOOP_TRACER = _NoopTracer()


def get_tracer(name: str = "downloader") -> Any:
    """Return a tracer backed by the active TracerProvider (or no-op when disabled/uninstalled)."""
    if not _OTEL_AVAILABLE or _otel_trace is None:
        return _NOOP_TRACER
    return _otel_trace.get_tracer(name, __version__)


def get_current_trace_context() -> tuple[str | None, str | None]:
    """Return `(trace_id_hex, span_id_hex)` for the active valid span, or `(None, None)`."""
    if not _OTEL_AVAILABLE or _otel_trace is None:
        return None, None
    span = _otel_trace.get_current_span()
    if span is None:
        return None, None
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return None, None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")


def inject_trace_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Inject W3C traceparent/tracestate headers from the active context into a dict."""
    carrier: dict[str, str] = dict(headers) if headers else {}
    if _OTEL_AVAILABLE and _otel_propagate is not None:
        _otel_propagate.inject(carrier)
    return carrier


def extract_trace_context(headers: Mapping[str, str] | None) -> Any:
    """Extract an OpenTelemetry Context from W3C carrier headers (or `None` when unavailable)."""
    if not _OTEL_AVAILABLE or _otel_propagate is None or _OtelContext is None:
        return None
    if not headers:
        return _OtelContext()
    return _otel_propagate.extract(dict(headers))


def _resolve_otlp_traces_endpoint(endpoint: str) -> str:
    """Ensure explicit OTLP HTTP endpoints target `/v1/traces` (`R111`)."""
    cleaned = endpoint.strip().rstrip("/")
    return cleaned if cleaned.endswith("/v1/traces") else f"{cleaned}/v1/traces"


def _instrument_app_and_clients(app: Any, provider: TracerProvider) -> None:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    global _instrumented_app, _global_instrumented

    if app is not None and _instrumented_app is not app:
        try:
            FastAPIInstrumentor.instrument_app(
                app,
                tracer_provider=provider,
                excluded_urls=r"^https?://[^/]+/(health|metrics)(\?.*)?$",
            )
            # Rebuild Starlette's compiled middleware stack when instrumented inside lifespan.
            if hasattr(app, "middleware_stack"):
                app.middleware_stack = None
            _instrumented_app = app
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.warning(f"Failed to instrument FastAPI app with OpenTelemetry: {exc}")

    if not _global_instrumented:
        for instr_cls, label in (
            (HTTPXClientInstrumentor, "HTTPX"),
            (RedisInstrumentor, "Redis"),
        ):
            try:
                instr_cls().instrument(tracer_provider=provider)
            except (RuntimeError, ValueError, TypeError) as exc:
                logger.debug(f"{label} OpenTelemetry instrumentation skipped: {exc}")
        _global_instrumented = True


def configure_telemetry(
    config: TelemetryConfig,
    *,
    app: Any = None,
    service_version: str = __version__,
    extra_exporter: SpanExporter | None = None,
) -> TracerProvider | None:
    """Configure OpenTelemetry tracing and auto-instrumentation when enabled."""
    global _provider

    if not config.enabled:
        logger.debug("OpenTelemetry disabled (OTEL_ENABLED=false)")
        return None

    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import (
            BatchSpanProcessor,
            ConsoleSpanExporter,
            SimpleSpanProcessor,
        )
        from opentelemetry.sdk.trace.sampling import TraceIdRatioBased
    except ImportError as exc:
        raise RuntimeError(
            "OpenTelemetry requires optional dependencies: install downloader[telemetry]"
        ) from exc

    resource = Resource.create(
        {
            "service.name": config.service_name,
            "service.version": service_version,
        }
    )
    provider = TracerProvider(
        resource=resource,
        sampler=TraceIdRatioBased(config.traces_sample_rate),
    )

    if config.exporter_otlp_endpoint:
        resolved_endpoint = _resolve_otlp_traces_endpoint(config.exporter_otlp_endpoint)
        otlp_exporter = OTLPSpanExporter(endpoint=resolved_endpoint)
        provider.add_span_processor(BatchSpanProcessor(otlp_exporter))
        logger.info(f"OpenTelemetry OTLP HTTP exporter configured: {resolved_endpoint}")

    if config.console_exporter:
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))

    if extra_exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(extra_exporter))

    assert _otel_trace is not None
    _otel_trace.set_tracer_provider(provider)
    _provider = provider
    _instrument_app_and_clients(app, provider)

    logger.info(
        f"OpenTelemetry tracing initialized (service={config.service_name}, "
        f"sample_rate={config.traces_sample_rate})"
    )
    return provider


def shutdown_telemetry() -> None:
    """Flush and shut down the active OpenTelemetry TracerProvider."""
    global _provider, _instrumented_app, _global_instrumented

    if _instrumented_app is not None:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        try:
            FastAPIInstrumentor.uninstrument_app(_instrumented_app)
            if hasattr(_instrumented_app, "middleware_stack"):
                _instrumented_app.middleware_stack = None
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
            logger.debug(f"FastAPI OpenTelemetry uninstrument cleanup skipped: {exc}")
        _instrumented_app = None

    if _global_instrumented:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.instrumentation.redis import RedisInstrumentor

        for instr_cls, label in (
            (HTTPXClientInstrumentor, "HTTPX"),
            (RedisInstrumentor, "Redis"),
        ):
            try:
                instr_cls().uninstrument()
            except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                logger.debug(f"{label} OpenTelemetry uninstrument cleanup skipped: {exc}")
        _global_instrumented = False

    if _provider is not None:
        try:
            _provider.shutdown()
        except (RuntimeError, OSError, ValueError) as exc:
            logger.warning(f"Error shutting down OpenTelemetry provider: {exc}")
        _provider = None
