from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from teky.llm.base import Message


@dataclass(frozen=True, slots=True)
class LLMCall:
    system: str
    messages: list[Message]
    schema: type[BaseModel]
    model: str
    cache_system: bool


type Reply = (
    BaseModel | dict[str, Any] | Exception | Callable[[LLMCall], BaseModel | dict[str, Any]]
)


class FakeLLM:
    """Replays canned replies per schema name, in order, and records every call."""

    def __init__(self, replies: dict[str, Iterable[Reply]] | None = None) -> None:
        self.replies: defaultdict[str, deque[Reply]] = defaultdict(deque)
        self.calls: list[LLMCall] = []
        for name, queued in (replies or {}).items():
            self.add(name, *queued)

    def add(self, schema: str | type[BaseModel], *replies: Reply) -> None:
        name = schema if isinstance(schema, str) else schema.__name__
        self.replies[name].extend(replies)

    def calls_for(self, schema: type[BaseModel]) -> list[LLMCall]:
        return [call for call in self.calls if call.schema is schema]

    async def structured[T: BaseModel](
        self,
        *,
        system: str,
        messages: Sequence[Message],
        schema: type[T],
        model: str,
        cache_system: bool = False,
    ) -> T:
        call = LLMCall(system, list(messages), schema, model, cache_system)
        self.calls.append(call)
        queued = self.replies[schema.__name__]
        if not queued:
            raise AssertionError(f"FakeLLM has no reply left for {schema.__name__}")
        reply = queued.popleft()
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = reply(call)
        if isinstance(reply, BaseModel):
            reply = reply.model_dump(mode="json")
        return schema.model_validate(reply)
