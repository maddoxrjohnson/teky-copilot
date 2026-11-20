from collections.abc import Sequence

import structlog
from pydantic import BaseModel

from teky.llm.base import LLM, LLMRefused
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.preferences import Preferences

log = structlog.get_logger()

BATCH_SIZE = 150
# More refused titles than this in one run means the request itself is refused, not a title.
MAX_REFUSED = 3

_SYSTEM = """\
You pick out which job titles on a company's job board a job seeker would want to look at.

The roles they are looking for: {titles}
Keywords they care about: {keywords}
Words they never want in a title: {excluded}

The user message lists titles, one per line, each with its number. Answer with the numbers of
the titles a person seeking those roles would want to see, including closely adjacent roles
(for "Business Analyst", a "Systems Analyst" or "Operations Analyst" too). Judge the kind of work
only: never leave a title out for its seniority, level or location, since later steps check
those. Leave out titles for clearly different work.

{note}"""


class TitleTriage(BaseModel):
    relevant: list[int]


def _system(prefs: Preferences) -> str:
    return _SYSTEM.format(
        titles="; ".join(prefs.titles),
        keywords="; ".join(prefs.keywords) or "none given",
        excluded="; ".join(prefs.excluded_keywords.title) or "none given",
        note=UNTRUSTED_NOTE,
    )


async def triage_titles(
    llm: LLM, prefs: Preferences, titles: Sequence[str], *, model: str
) -> set[int]:
    system = _system(prefs)
    relevant: set[int] = set()
    refused: list[str] = []
    for start in range(0, len(titles), BATCH_SIZE):
        relevant |= await _triage(
            llm, system, titles, start, start + BATCH_SIZE, model=model, refused=refused
        )
    return relevant


async def _triage(
    llm: LLM,
    system: str,
    titles: Sequence[str],
    start: int,
    end: int,
    *,
    model: str,
    refused: list[str],
) -> set[int]:
    batch = titles[start:end]
    listing = "\n".join(f"{n}. {' '.join(title.split())}" for n, title in enumerate(batch))
    try:
        answer = await llm.structured(
            system=system,
            messages=[{"role": "user", "content": untrusted(listing, source="job titles")}],
            schema=TitleTriage,
            model=model,
            cache_system=True,
        )
    except LLMRefused as exc:
        # One title can trip the safety classifier (a lab or virology role, say). Halve the
        # batch until that title is alone and leave it out rather than lose the whole feed.
        if len(batch) == 1:
            refused.append(batch[0])
            if len(refused) > MAX_REFUSED:
                raise
            log.warning("title_triage.refused", title=batch[0], error=str(exc))
            return set()
        middle = start + len(batch) // 2
        first = await _triage(llm, system, titles, start, middle, model=model, refused=refused)
        return first | await _triage(llm, system, titles, middle, end, model=model, refused=refused)
    return {start + n for n in answer.relevant if 0 <= n < len(batch)}
