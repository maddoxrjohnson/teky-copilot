import asyncio
import uuid
from typing import Any

import httpx
import httpx2
import pytest
import structlog
from arq import Retry
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import RequestInfo
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from prometheus_client import REGISTRY

from teky.config import Settings
from teky.observability.tracing import (
    add_trace_context,
    configure_tracing,
    redact_request,
    traced_task,
)
from tests.llm.test_claude import ask, make_llm, message


def task_runs(task: str, outcome: str) -> float:
    labels = {"task": task, "outcome": outcome}
    return REGISTRY.get_sample_value("teky_task_duration_seconds_count", labels) or 0.0


def test_tracing_is_off_without_an_endpoint() -> None:
    assert configure_tracing(Settings(_env_file=None), "teky-test") is None  # type: ignore[call-arg]


async def test_a_task_runs_in_a_span_tagged_with_its_ids(spans: InMemorySpanExporter) -> None:
    seen: dict[str, Any] = {}

    async def tailor(ctx: dict[str, Any], application_id: str, note: str = "") -> str:
        seen.update(structlog.contextvars.get_contextvars())
        seen.update(add_trace_context(None, "info", {}))
        return "done"

    app_id = str(uuid.uuid4())
    before = task_runs("tailor", "ok")
    wrapped = traced_task("tailor", tailor)
    result = await wrapped({"job_id": f"tailor:{app_id}", "job_try": 1}, app_id, note="private")

    assert result == "done"
    assert wrapped.__name__ == "tailor"
    [span] = spans.get_finished_spans()
    assert span.name == "task tailor"
    assert span.kind is trace.SpanKind.CONSUMER
    assert dict(span.attributes or {}) == {
        "teky.task": "tailor",
        "teky.application_id": app_id,
        "messaging.message.id": f"tailor:{app_id}",
        "teky.task.try": 1,
    }
    assert seen["task"] == "tailor"
    assert seen["application_id"] == app_id
    assert seen["trace_id"] == format(span.context.trace_id, "032x")
    assert seen["span_id"] == format(span.context.span_id, "016x")
    assert "note" not in seen
    assert task_runs("tailor", "ok") == before + 1
    assert "task" not in structlog.contextvars.get_contextvars()


async def test_a_failed_task_marks_its_span_and_metric(spans: InMemorySpanExporter) -> None:
    async def ingest_now(ctx: dict[str, Any]) -> None:
        raise RuntimeError("gmail is down")

    before = task_runs("ingest_now", "error")
    with pytest.raises(RuntimeError):
        await traced_task("ingest_now", ingest_now)({})

    [span] = spans.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert task_runs("ingest_now", "error") == before + 1


async def test_a_failed_task_keeps_credentials_out_of_its_span(
    spans: InMemorySpanExporter,
) -> None:
    token = "ya29." + "leakedtoken" * 2

    async def refresh(ctx: dict[str, Any]) -> None:
        try:
            raise ValueError(f"cause carried {token}")
        except ValueError as cause:
            error = RuntimeError(f"refresh failed with {token}")
            error.add_note(f"note carried {token}")
            raise error from cause

    with pytest.raises(RuntimeError):
        await traced_task("refresh", refresh)({})

    [span] = spans.get_finished_spans()
    [event] = span.events
    assert token not in (span.status.description or "")
    assert span.status.description.startswith("RuntimeError: refresh failed with ")
    assert event.attributes is not None
    assert all(token not in str(value) for value in event.attributes.values())
    stacktrace = str(event.attributes["exception.stacktrace"])
    assert "cause carried [redacted]" in stacktrace
    assert "note carried [redacted]" in stacktrace
    assert event.attributes["exception.type"] == "RuntimeError"


async def test_a_timed_out_task_counts_as_cancelled(spans: InMemorySpanExporter) -> None:
    async def slow(ctx: dict[str, Any]) -> None:
        await asyncio.sleep(10)

    before = task_runs("slow", "cancelled")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(traced_task("slow", slow)({}), timeout=0.01)
    assert task_runs("slow", "cancelled") == before + 1


async def test_a_deferred_task_counts_as_deferred_not_an_error(
    spans: InMemorySpanExporter,
) -> None:
    async def prepare_application(ctx: dict[str, Any]) -> None:
        raise Retry(defer=60)

    before = task_runs("prepare_application", "deferred")
    errors = task_runs("prepare_application", "error")
    with pytest.raises(Retry):
        await traced_task("prepare_application", prepare_application)({})

    [span] = spans.get_finished_spans()
    assert span.status.status_code is not StatusCode.ERROR
    assert task_runs("prepare_application", "deferred") == before + 1
    assert task_runs("prepare_application", "error") == errors


def test_logs_outside_a_span_carry_no_trace_ids() -> None:
    assert add_trace_context(None, "info", {"event": "x"}) == {"event": "x"}


async def test_llm_calls_record_model_tokens_and_cache_hits(spans: InMemorySpanExporter) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=message('{"value": 3, "reasons": []}'))

    model = "claude-sonnet-5-5"
    tokens_before = REGISTRY.get_sample_value(
        "teky_llm_tokens_total", {"model": model, "kind": "cache_read"}
    )
    await ask(make_llm(handler))

    # The SDK's own span for the HTTP request sits inside ours.
    [span] = [s for s in spans.get_finished_spans() if s.name == "llm Answer"]
    attributes = dict(span.attributes or {})
    assert attributes["gen_ai.request.model"] == model
    assert attributes["gen_ai.usage.input_tokens"] == 1000
    assert attributes["gen_ai.usage.output_tokens"] == 200
    assert attributes["teky.llm.cache_hit"] is True
    assert attributes["teky.llm.cost_usd"] > 0
    # Prompts and answers stay out of traces.
    assert not any("How many" in str(value) for value in attributes.values())
    tokens_after = REGISTRY.get_sample_value(
        "teky_llm_tokens_total", {"model": model, "kind": "cache_read"}
    )
    assert tokens_after == (tokens_before or 0) + 10_000


def test_api_keys_in_a_query_string_stay_out_of_spans(spans: InMemorySpanExporter) -> None:
    url = httpx.URL("https://api.adzuna.com/v1/api/jobs/us/search/1?app_id=a&app_key=k&what=Buyer")
    with trace.get_tracer("test").start_as_current_span(
        "GET", attributes={"url.full": str(url), "http.url": str(url)}
    ) as span:
        redact_request(span, RequestInfo(b"GET", url, httpx.Headers(), None, {}))

    [finished] = spans.get_finished_spans()
    assert finished.attributes is not None
    for key in ("url.full", "http.url"):
        recorded = str(finished.attributes[key])
        assert "app_key=REDACTED" in recorded
        assert "app_id=REDACTED" in recorded
        assert "what=Buyer" in recorded
