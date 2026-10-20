import time
from collections.abc import Sequence

import anthropic
import structlog
from anthropic.types.beta import BetaMessage, BetaTextBlockParam
from pydantic import BaseModel, ValidationError

from teky.config import Settings
from teky.llm.base import LLMError, LLMUnavailable, Message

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
            raise LLMUnavailable("no Anthropic API key or login is set up")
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
            raise LLMUnavailable(f"{model} request failed: {exc}") from exc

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

        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            raise LLMError(f"{response.model} declined the {schema.__name__} request ({category})")
        if response.stop_reason == "max_tokens":
            raise LLMError(f"{schema.__name__} output hit max_tokens={self.max_tokens}")
        text = "".join(block.text for block in response.content if block.type == "text")
        try:
            return schema.model_validate_json(text)
        except ValidationError as exc:
            raise LLMError(f"{schema.__name__} output failed validation: {exc}") from exc
