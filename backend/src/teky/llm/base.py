from collections.abc import Sequence
from typing import Literal, Protocol, TypedDict

from pydantic import BaseModel


class Message(TypedDict):
    role: Literal["user", "assistant"]
    content: str


class LLMError(Exception):
    pass


class LLM(Protocol):
    async def structured[T: BaseModel](
        self,
        *,
        system: str,
        messages: Sequence[Message],
        schema: type[T],
        model: str,
        cache_system: bool = False,
    ) -> T: ...
