import pytest
from pydantic import BaseModel, ValidationError

from teky.llm.base import LLMError
from teky.llm.fake import FakeLLM


class Answer(BaseModel):
    value: int


class Other(BaseModel):
    name: str


async def ask(llm: FakeLLM, schema: type[BaseModel] = Answer) -> BaseModel:
    return await llm.structured(
        system="sys", messages=[{"role": "user", "content": "q"}], schema=schema, model="m"
    )


async def test_replays_replies_in_order_per_schema() -> None:
    llm = FakeLLM({"Answer": [Answer(value=1), {"value": 2}]})
    llm.add(Other, {"name": "x"})

    assert await ask(llm) == Answer(value=1)
    assert await ask(llm, Other) == Other(name="x")
    assert await ask(llm) == Answer(value=2)
    assert [call.schema for call in llm.calls] == [Answer, Other, Answer]
    assert llm.calls_for(Other)[0].messages == [{"role": "user", "content": "q"}]


async def test_replies_can_be_computed_from_the_call() -> None:
    llm = FakeLLM()
    llm.add(Answer, lambda call: {"value": len(call.system)})

    assert await ask(llm) == Answer(value=3)


async def test_raises_queued_errors_and_validates_replies() -> None:
    llm = FakeLLM({"Answer": [LLMError("busy"), {"value": "many"}]})

    with pytest.raises(LLMError, match="busy"):
        await ask(llm)
    with pytest.raises(ValidationError):
        await ask(llm)


async def test_running_out_of_replies_fails_loudly() -> None:
    with pytest.raises(AssertionError, match="no reply left for Answer"):
        await ask(FakeLLM())
