from collections.abc import Sequence

from pydantic import BaseModel

from teky.llm.base import LLM
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.preferences import Preferences

BATCH_SIZE = 150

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
    for start in range(0, len(titles), BATCH_SIZE):
        batch = titles[start : start + BATCH_SIZE]
        listing = "\n".join(f"{n}. {' '.join(title.split())}" for n, title in enumerate(batch))
        answer = await llm.structured(
            system=system,
            messages=[{"role": "user", "content": untrusted(listing, source="job titles")}],
            schema=TitleTriage,
            model=model,
            cache_system=True,
        )
        relevant.update(start + n for n in answer.relevant if 0 <= n < len(batch))
    return relevant
