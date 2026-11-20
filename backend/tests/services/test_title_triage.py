import re
from collections.abc import Callable

import pytest

from teky.llm.base import LLMError, LLMRefused
from teky.llm.fake import FakeLLM, LLMCall
from teky.preferences import ExcludedKeywords, Preferences
from teky.services.title_triage import TitleTriage, triage_titles

PREFS = Preferences(
    titles=["Business Analyst"],
    keywords=["SQL"],
    excluded_keywords=ExcludedKeywords(title=["Director"]),
)


def _numbers(call: LLMCall) -> list[int]:
    return [int(n) for n in re.findall(r"^(\d+)\. ", call.messages[0]["content"], re.M)]


async def test_triage_returns_relevant_indexes() -> None:
    llm = FakeLLM({"TitleTriage": [TitleTriage(relevant=[0, 2])]})
    titles = ["Systems Analyst", "Forklift Operator", "Business Analyst II"]

    relevant = await triage_titles(llm, PREFS, titles, model="haiku")

    assert relevant == {0, 2}
    (call,) = llm.calls
    assert call.model == "haiku"
    assert call.cache_system
    assert "Business Analyst" in call.system
    assert "SQL" in call.system
    assert "Director" in call.system
    assert '<untrusted source="job titles">' in call.messages[0]["content"]
    assert "Forklift Operator" in call.messages[0]["content"]


async def test_triage_batches_over_150_titles() -> None:
    def last_of_batch(call: LLMCall) -> TitleTriage:
        return TitleTriage(relevant=[max(_numbers(call))])

    llm = FakeLLM({"TitleTriage": [last_of_batch, last_of_batch]})
    titles = [f"Analyst {n}" for n in range(200)]

    relevant = await triage_titles(llm, PREFS, titles, model="haiku")

    assert len(llm.calls) == 2
    assert [len(_numbers(c)) for c in llm.calls] == [150, 50]
    assert relevant == {149, 199}


async def test_triage_ignores_out_of_range_indexes() -> None:
    llm = FakeLLM({"TitleTriage": [TitleTriage(relevant=[1, 2, 7, -1])]})

    relevant = await triage_titles(llm, PREFS, ["A", "B", "C"], model="haiku")

    assert relevant == {1, 2}


async def test_triage_with_no_titles_makes_no_call() -> None:
    llm = FakeLLM()

    assert await triage_titles(llm, PREFS, [], model="haiku") == set()
    assert llm.calls == []


def _refuse_if(bad: str) -> Callable[[LLMCall], TitleTriage]:
    def reply(call: LLMCall) -> TitleTriage:
        if bad in call.messages[0]["content"]:
            raise LLMRefused("claude-haiku-5-5 declined the TitleTriage request (bio)")
        return TitleTriage(relevant=_numbers(call))

    return reply


async def test_a_refused_batch_is_split_and_only_the_refused_title_dropped() -> None:
    llm = FakeLLM({"TitleTriage": [_refuse_if("Virology")] * 20})
    titles = [f"Analyst {n}" for n in range(7)] + ["Virology Research Associate"]

    relevant = await triage_titles(llm, PREFS, titles, model="haiku")

    assert relevant == set(range(7))
    assert len(llm.calls) < 10


async def test_a_refused_single_title_is_left_out() -> None:
    llm = FakeLLM({"TitleTriage": [_refuse_if("Virology")]})

    assert await triage_titles(llm, PREFS, ["Virology Lab Tech"], model="haiku") == set()


async def test_other_llm_errors_still_raise() -> None:
    llm = FakeLLM({"TitleTriage": [LLMError("output failed validation")]})

    with pytest.raises(LLMError, match="validation"):
        await triage_titles(llm, PREFS, ["A", "B"], model="haiku")


async def test_a_refusal_in_a_later_batch_keeps_its_offsets() -> None:
    llm = FakeLLM({"TitleTriage": [_refuse_if("Virology")] * 30})
    titles = [f"Analyst {n}" for n in range(160)]
    titles[155] = "Virology Research Associate"

    relevant = await triage_titles(llm, PREFS, titles, model="haiku")

    assert relevant == set(range(160)) - {155}


async def test_a_request_refused_whatever_the_titles_still_raises() -> None:
    llm = FakeLLM({"TitleTriage": [_refuse_if("")] * 30})

    with pytest.raises(LLMRefused):
        await triage_titles(llm, PREFS, [f"Analyst {n}" for n in range(150)], model="haiku")
    assert len(llm.calls) < 20
