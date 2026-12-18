import asyncio
import functools
import inspect
import time
import traceback
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import structlog
from arq import Retry
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor, RequestInfo
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.types import EventDict, WrappedLogger

from teky import __version__
from teky.config import Settings
from teky.observability.metrics import TASK_DURATION
from teky.redaction import redact_text

# A proxy until a provider is set, so with tracing off every span is a no-op.
tracer = trace.get_tracer("teky")

type Task = Callable[..., Coroutine[Any, Any, Any]]

# APIs that take their key in the query string; spans record the full URL otherwise.
_SECRET_PARAMS = ("app_id", "app_key")


def configure_tracing(settings: Settings, service: str) -> TracerProvider | None:
    """Export spans to the OTLP endpoint and instrument httpx; None when tracing is off."""
    if not settings.otel_endpoint:
        return None
    exporter = OTLPSpanExporter(endpoint=f"{settings.otel_endpoint.rstrip('/')}/v1/traces")
    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": service,
                "service.version": __version__,
                "deployment.environment.name": settings.env,
            }
        )
    )
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument(
        tracer_provider=provider,
        request_hook=redact_request,
        async_request_hook=redact_request_async,
    )
    return provider


def redact_request(span: trace.Span, request: RequestInfo) -> None:
    attributes = getattr(span, "attributes", None)
    if not span.is_recording() or not attributes:
        return
    url = httpx.URL(str(request.url))
    secrets = [name for name in _SECRET_PARAMS if name in url.params]
    if not secrets:
        return
    for name in secrets:
        url = url.copy_set_param(name, "REDACTED")
    for key in ("url.full", "http.url"):
        if key in attributes:
            span.set_attribute(key, str(url))


async def redact_request_async(span: trace.Span, request: RequestInfo) -> None:
    redact_request(span, request)


def instrument_engine(engine: AsyncEngine, provider: TracerProvider | None) -> None:
    if provider is None:
        return
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, tracer_provider=provider)


def add_trace_context(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event_dict["trace_id"] = format(context.trace_id, "032x")
        event_dict["span_id"] = format(context.span_id, "016x")
    return event_dict


def traced_task(name: str, task: Task) -> Task:
    """Wrap an arq task in a span, a duration metric and log context.

    Only `*_id` arguments become attributes; the tasks take nothing else worth tagging, and
    nothing personal (addresses, message bodies) ever rides along.
    """
    signature = inspect.signature(task)

    @functools.wraps(task)
    async def run(ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        bound = signature.bind_partial(ctx, *args, **kwargs).arguments
        ids = {k: str(v) for k, v in bound.items() if k.endswith("_id") and v is not None}
        attributes: dict[str, str | int] = {"teky.task": name}
        attributes |= {f"teky.{k}": v for k, v in ids.items()}
        if job_id := ctx.get("job_id"):
            attributes["messaging.message.id"] = str(job_id)
        if job_try := ctx.get("job_try"):
            attributes["teky.task.try"] = int(job_try)
        outcome = "error"
        started = time.perf_counter()
        with (
            tracer.start_as_current_span(
                f"task {name}",
                kind=trace.SpanKind.CONSUMER,
                attributes=attributes,
                record_exception=False,
                set_status_on_exception=False,
            ) as span,
            structlog.contextvars.bound_contextvars(task=name, **ids),
        ):
            try:
                result = await task(ctx, *args, **kwargs)
            except Retry:
                # A job sent back to the queue to run later (a prepare with no free slot).
                outcome = "deferred"
                raise
            except asyncio.CancelledError:
                # How arq ends a run that hit its timeout.
                outcome = "cancelled"
                raise
            except Exception as exc:
                # The SDK would copy the raw message and traceback into the span.
                trace_text = "".join(traceback.format_exception(exc))
                span.record_exception(
                    exc,
                    attributes={
                        "exception.message": redact_text(str(exc)),
                        "exception.stacktrace": redact_text(trace_text),
                    },
                )
                span.set_status(
                    trace.Status(
                        trace.StatusCode.ERROR, f"{type(exc).__name__}: {redact_text(str(exc))}"
                    )
                )
                raise
            else:
                outcome = "ok"
                return result
            finally:
                TASK_DURATION.labels(name, outcome).observe(time.perf_counter() - started)

    return run
