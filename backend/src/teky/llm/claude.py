import time
from collections.abc import Sequence

import anthropic
import structlog
from anthropic.types.beta import BetaMessage, BetaTextBlockParam
from opentelemetry import trace
from pydantic import BaseModel, ValidationError

from teky.config import Settings
from teky.llm.base import LLMError, LLMNotConfigured, LLMRefused, LLMUnavailable, Message
from teky.observability.metrics import LLM_CALLS, LLM_COST, LLM_TOKENS
from teky.observability.tracing import tracer

log = structlog.get_logger()

# USD per million (input, output) tokens. Cache writes bill at 1.25x input and reads at 0.1x.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def cost_usd(response: BetaMessage) -> float | None:
    prices = PRICES.get(response.model)
    if prices is None:
        return None
    usage = response.usage
    input_price, output_price = prices
    total = (
        usage.input_tokens * input_price
        + (usage.cache_creation_input_tokens or 0) * input_price * 1.25
        + (usage.cache_read_input_tokens or 0) * input_price * 0.1
        + usage.output_tokens * output_price
    )
    return round(total / 1_000_000, 6)


class AnthropicLLM:
    def __init__(
        self,
        settings: Settings,
        *,
        client: anthropic.AsyncAnthropic | None = None,
        max_tokens: int = 16_000,
    ) -> None:
        key = settings.anthropic_api_key
        # Without a key the SDK falls back to ANTHROPIC_API_KEY or an `ant auth login` profile.
        self.client = client or anthropic.AsyncAnthropic(
            api_key=key.get_secret_value() if key else None,
            max_retries=settings.llm_max_retries,
        )
        self.max_tokens = max_tokens

    async def structured[T: BaseModel](
        self,
        *,
        system: str,
        messages: Sequence[Message],
        schema: type[T],
        model: str,
        cache_system: bool = False,
    ) -> T:
        system_block: BetaTextBlockParam = {"type": "text", "text": system}
        if cache_system:
            system_block["cache_control"] = {"type": "ephemeral"}
        client = self.client
        if client.api_key is None and client.auth_token is None and client.custom_auth is None:
            raise LLMNotConfigured("no Anthropic API key or login is set up")
        with tracer.start_as_current_span(
            f"llm {schema.__name__}",
            kind=trace.SpanKind.CLIENT,
            attributes={"gen_ai.provider.name": "anthropic", "gen_ai.request.model": model},
        ) as span:
            response = await self._create(model, system_block, messages, schema)
            _record(span, response, schema)
        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            raise LLMRefused(
                f"{response.model} declined the {schema.__name__} request ({category})"
            )
        if response.stop_reason == "max_tokens":
            raise LLMError(f"{schema.__name__} output hit max_tokens={self.max_tokens}")
        text = "".join(block.text for block in response.content if block.type == "text")
        try:
            return schema.model_validate_json(text)
        except ValidationError as exc:
            raise LLMError(f"{schema.__name__} output failed validation: {exc}") from exc

    async def _create(
        self,
        model: str,
        system_block: BetaTextBlockParam,
        messages: Sequence[Message],
        schema: type[BaseModel],
    ) -> BetaMessage:
        started = time.monotonic()
        try:
            response = await self.client.beta.messages.create(
                model=model,
                max_tokens=self.max_tokens,
                system=[system_block],
                messages=[{"role": m["role"], "content": m["content"]} for m in messages],
                output_config={
                    "format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}
                },
                betas=[_FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIError as exc:
            # A missing or revoked key fails every request until it's fixed, so it counts as
            # down rather than as an answer to give up on.
            if isinstance(exc, anthropic.APIStatusError) and exc.status_code in (401, 403):
                LLM_CALLS.labels(model, "unavailable").inc()
                raise LLMNotConfigured(f"{model} refused the API key: {exc}") from exc
            if _transient(exc):
                LLM_CALLS.labels(model, "unavailable").inc()
                raise LLMUnavailable(f"{model} request failed: {exc}") from exc
            # The request itself is wrong (too long, a bad schema), so sending it again won't help.
            LLM_CALLS.labels(model, "rejected").inc()
            raise LLMError(f"{model} rejected the request: {exc}") from exc

        usage = response.usage
        log.info(
            "llm.call",
            schema=schema.__name__,
            requested_model=model,
            model=response.model,
            stop_reason=response.stop_reason,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_input_tokens,
            cache_write_tokens=usage.cache_creation_input_tokens,
            cost_usd=cost_usd(response),
            seconds=round(time.monotonic() - started, 2),
            request_id=response._request_id,
        )
        return response


def _transient(exc: anthropic.APIError) -> bool:
    if isinstance(exc, anthropic.APIConnectionError):
        # Timeouts too.
        return True
    if not isinstance(exc, anthropic.APIStatusError):
        return False
    status = exc.status_code
    return status in (408, 409, 429) or status >= 500


def _record(span: trace.Span, response: BetaMessage, schema: type[BaseModel]) -> None:
    usage = response.usage
    model = response.model
    tokens = {
        "input": usage.input_tokens,
        "output": usage.output_tokens,
        "cache_read": usage.cache_read_input_tokens or 0,
        "cache_write": usage.cache_creation_input_tokens or 0,
    }
    LLM_CALLS.labels(model, response.stop_reason or "unknown").inc()
    for kind, count in tokens.items():
        LLM_TOKENS.labels(model, kind).inc(count)
    span.set_attributes(
        {
            "gen_ai.response.model": model,
            "gen_ai.response.finish_reasons": [response.stop_reason or "unknown"],
            "gen_ai.usage.input_tokens": tokens["input"],
            "gen_ai.usage.output_tokens": tokens["output"],
            "teky.llm.schema": schema.__name__,
            "teky.llm.cache_read_tokens": tokens["cache_read"],
            "teky.llm.cache_write_tokens": tokens["cache_write"],
            "teky.llm.cache_hit": tokens["cache_read"] > 0,
        }
    )
    cost = cost_usd(response)
    if cost is not None:
        LLM_COST.labels(model).inc(cost)
        span.set_attribute("teky.llm.cost_usd", cost)
