from collections.abc import Sequence
from typing import Literal, Protocol, TypedDict

from pydantic import BaseModel


class Message(TypedDict):
    role: Literal["user", "assistant"]
    content: str


class LLMError(Exception):
    pass


# The model's safety classifier turned the request down; resending the same content won't help.
class LLMRefused(LLMError):
    pass


# The request never got an answer, so the same request may well work later. Any other LLMError
# is about the answer itself and will most likely come back the same.
class LLMUnavailable(LLMError):
    pass


# No key, or one Anthropic refuses: down until someone fixes the setup, not just for a while.
class LLMNotConfigured(LLMUnavailable):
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
