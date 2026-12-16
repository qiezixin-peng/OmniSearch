import logging
from threading import Lock
from typing import Any

import structlog
from opentelemetry import metrics, trace

_lock = Lock()
_configured = False
_NOISY_WARNING_LOGGERS = (
    "httpx",
    "httpcore",
    "trafilatura",
    "trafilatura.core",
    "trafilatura.utils",
    "urllib3",
)


class _OAuthWellKnownAccessFilter(logging.Filter):
    """Suppress noisy OAuth well-known probe lines from uvicorn access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        return "/.well-known/oauth-protected-resource" not in message


class _ProactorDisconnectNoiseFilter(logging.Filter):
    """Suppress Windows Proactor _call_connection_lost socket shutdown disconnect noise."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        if "_call_connection_lost" not in message:
            return True
        if "10053" in message or "10054" in message:
            return False
        if record.exc_info and len(record.exc_info) >= 2:
            exc = record.exc_info[1]
            if isinstance(exc, (ConnectionAbortedError, ConnectionResetError)):
                code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
                exc_text = str(exc)
                if (
                    code in {10053, 10054}
                    or "10053" in exc_text
                    or "10054" in exc_text
                    or not exc_text
                ):
                    return False
        return True


def _ensure_filter(logger: logging.Logger, filter_cls: type[logging.Filter]) -> None:
    if not any(isinstance(existing, filter_cls) for existing in logger.filters):
        logger.addFilter(filter_cls())


def _configure_logger_noise() -> None:
    for name in _NOISY_WARNING_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    scrapling_logger = logging.getLogger("scrapling")
    scrapling_logger.setLevel(logging.WARNING)
    scrapling_logger.propagate = False
    _ensure_filter(logging.getLogger("uvicorn.access"), _OAuthWellKnownAccessFilter)
    _ensure_filter(logging.getLogger("asyncio"), _ProactorDisconnectNoiseFilter)


def configure_observability(service_name: str = "omnisearch", endpoint: str | None = None) -> None:
    global _configured
    with _lock:
        _configure_logger_noise()
        if _configured:
            return
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        structlog.configure(
            processors=[
                structlog.contextvars.merge_contextvars,
                structlog.processors.add_log_level,
                structlog.processors.TimeStamper(fmt="iso", utc=True),
                structlog.processors.JSONRenderer(),
            ],
            wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
            logger_factory=structlog.stdlib.LoggerFactory(),
        )
        provider: Any = None
        try:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
        except ImportError as error:
            # The local Windows profile only needs the lightweight API. Install the
            # telemetry extra when exporting production traces.
            if endpoint:
                raise RuntimeError(
                    "OTLP export requires the OmniSearch telemetry extra: "
                    "pip install -e '.[telemetry]'"
                ) from error
        else:
            provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        if endpoint and provider is not None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            exporter_endpoint = (
                endpoint
                if endpoint.rstrip("/").endswith("/v1/traces")
                else endpoint.rstrip("/") + "/v1/traces"
            )
            provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=exporter_endpoint))
            )
        if provider is not None:
            trace.set_tracer_provider(provider)
        _configured = True


tracer = trace.get_tracer("omnisearch")
meter = metrics.get_meter("omnisearch")
search_requests = meter.create_counter("omnisearch.search.requests")
search_failures = meter.create_counter("omnisearch.search.failures")
documents_fetched = meter.create_counter("omnisearch.documents.fetched")
