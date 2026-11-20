import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest
import structlog.testing
from pydantic import BaseModel, ConfigDict

from teky.config import Settings
from teky.llm.base import LLMError, LLMNotConfigured, LLMRefused, LLMUnavailable
from teky.llm.claude import AnthropicLLM


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int
    reasons: list[str]


type Handler = Callable[[httpx2.Request], httpx2.Response]


def message(text: str, *, stop_reason: str = "end_turn", **extra: Any) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 200,
            "cache_read_input_tokens": 10_000,
            "cache_creation_input_tokens": 0,
        },
        **extra,
    }


def make_llm(handler: Handler) -> AnthropicLLM:
    client = anthropic.AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicLLM(Settings(_env_file=None), client=client)  # type: ignore[call-arg]


async def ask(llm: AnthropicLLM, *, cache_system: bool = True) -> Answer:
    return await llm.structured(
        system="You answer.",
        messages=[{"role": "user", "content": "How many?"}],
        schema=Answer,
        model="claude-sonnet-5-5",
        cache_system=cache_system,
    )


async def test_sends_a_cached_system_prompt_and_the_output_schema() -> None:
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json=message('{"value": 3, "reasons": ["a"]}'))

    answer = await ask(make_llm(handler))

    assert answer == Answer(value=3, reasons=["a"])
    [request] = sent
    body = json.loads(request.content)
    assert request.headers["x-api-key"] == "test-key"
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
    assert body["model"] == "claude-sonnet-5-5"
    assert body["fallbacks"] == "default"
    assert body["system"] == [
        {"type": "text", "text": "You answer.", "cache_control": {"type": "ephemeral"}}
    ]
    assert body["messages"] == [{"role": "user", "content": "How many?"}]
    schema = body["output_config"]["format"]
    assert schema["type"] == "json_schema"
    assert schema["schema"]["additionalProperties"] is False
    assert set(schema["schema"]["required"]) == {"value", "reasons"}
    assert "thinking" not in body


async def test_uncached_system_prompts_have_no_cache_marker() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json=message('{"value": 1, "reasons": []}'))

    await ask(make_llm(handler), cache_system=False)

    assert sent[0]["system"] == [{"type": "text", "text": "You answer."}]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (
            message(
                "",
                stop_reason="refusal",
                stop_details={"type": "refusal", "category": "cyber", "explanation": None},
            ),
            "declined the Answer request \\(cyber\\)",
        ),
        (message('{"value": 1, "rea', stop_reason="max_tokens"), "hit max_tokens"),
        (message('{"value": "lots", "reasons": []}'), "failed validation"),
    ],
)
async def test_unusable_replies_raise(reply: dict[str, Any], error: str) -> None:
    llm = make_llm(lambda _: httpx2.Response(200, json=reply))

    with pytest.raises(LLMError, match=error) as raised:
        await ask(llm)
    assert not isinstance(raised.value, LLMUnavailable)


async def test_a_refusal_raises_llm_refused() -> None:
    reply = message(
        "",
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "bio", "explanation": None},
    )
    llm = make_llm(lambda _: httpx2.Response(200, json=reply))

    with pytest.raises(LLMRefused, match="\\(bio\\)"):
        await ask(llm)


@pytest.mark.parametrize("status", [400, 404, 413, 422])
async def test_a_request_the_api_rejects_is_an_error_not_an_outage(status: int) -> None:
    error = {"type": "error", "error": {"type": "invalid_request_error", "message": "bad model"}}
    llm = make_llm(lambda _: httpx2.Response(status, json=error))

    with pytest.raises(LLMError, match="bad model") as raised:
        await ask(llm)
    assert not isinstance(raised.value, LLMUnavailable)


@pytest.mark.parametrize("status", [401, 429, 500, 503, 529])
async def test_an_outage_raises_unavailable_after_the_sdk_gives_up(status: int) -> None:
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "try later"}}
    llm = make_llm(lambda _: httpx2.Response(status, json=error))

    with pytest.raises(LLMUnavailable, match="try later"):
        await ask(llm)


@pytest.mark.parametrize(("status", "configured"), [(401, False), (403, False), (429, True)])
async def test_a_refused_key_is_not_configured(status: int, configured: bool) -> None:
    error = {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}}
    llm = make_llm(lambda _: httpx2.Response(status, json=error))

    with pytest.raises(LLMUnavailable) as raised:
        await ask(llm)
    assert isinstance(raised.value, LLMNotConfigured) is not configured


async def test_a_dropped_connection_is_unavailable() -> None:
    def drop(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    with pytest.raises(LLMUnavailable):
        await ask(make_llm(drop))


async def test_no_key_or_login_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    client = anthropic.AsyncAnthropic(
        api_key=None,
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(
            transport=httpx2.MockTransport(lambda _: pytest.fail("sent without credentials"))
        ),
    )
    if client.api_key or client.auth_token or client.custom_auth:
        pytest.skip("a login profile supplied credentials")
    llm = AnthropicLLM(Settings(_env_file=None), client=client)  # type: ignore[call-arg]

    with pytest.raises(LLMNotConfigured, match="no Anthropic API key"):
        await ask(llm)


async def test_logs_usage_and_cost() -> None:
    llm = make_llm(lambda _: httpx2.Response(200, json=message('{"value": 1, "reasons": []}')))

    with structlog.testing.capture_logs() as logs:
        await ask(llm)

    [entry] = [log for log in logs if log["event"] == "llm.call"]
    assert entry["schema"] == "Answer"
    assert entry["input_tokens"] == 1000
    assert entry["cache_read_tokens"] == 10_000
    # 1000 * $2 + 10k cached * $0.20 + 200 * $10, per million tokens.
    assert entry["cost_usd"] == pytest.approx(0.006)


def test_uses_the_configured_key_and_retries() -> None:
    settings = Settings(_env_file=None, anthropic_api_key="sk-from-settings", llm_max_retries=5)  # type: ignore[call-arg]
    llm = AnthropicLLM(settings)
    assert llm.client.api_key == "sk-from-settings"
    assert llm.client.max_retries == 5
