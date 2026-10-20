from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from teky.resume.models import MasterResume, TailoredResume
from teky.resume.pdf import page_count
from teky.resume.render import render

type CompileFn = Callable[[str], Awaitable[Path]]


class FitError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class FitResult:
    tailored: TailoredResume
    tex: str
    pdf_path: Path
    pages: int
    dropped_fact_ids: list[str]
    dropped_entry_ids: list[str]


def drop_lowest_ranked(tailored: TailoredResume) -> TailoredResume | None:
    entries = list(tailored.entries)
    for i in reversed(range(len(entries))):
        entry = entries[i]
        if len(entry.bullets) > 1:
            entries[i] = entry.model_copy(update={"bullets": entry.bullets[:-1]})
            return tailored.model_copy(update={"entries": entries})
    if len(entries) > 1:
        return tailored.model_copy(update={"entries": entries[:-1]})
    return None


async def ensure_fits_one_page(
    master: MasterResume,
    tailored: TailoredResume,
    template: Path,
    compile_tex: CompileFn,
    *,
    max_drops: int = 20,
) -> FitResult:
    current = tailored
    for _ in range(max_drops + 1):
        tex = render(master, current, template)
        pdf = await compile_tex(tex)
        pages = page_count(pdf)
        if pages <= 1:
            kept_facts = set(current.source_fact_ids)
            kept_entries = {entry.entry_id for entry in current.entries}
            return FitResult(
                tailored=current,
                tex=tex,
                pdf_path=pdf,
                pages=pages,
                dropped_fact_ids=[f for f in tailored.source_fact_ids if f not in kept_facts],
                dropped_entry_ids=[
                    e.entry_id for e in tailored.entries if e.entry_id not in kept_entries
                ],
            )
        trimmed = drop_lowest_ranked(current)
        if trimmed is None:
            raise FitError(f"still {pages} pages with a single bullet left")
        current = trimmed
    raise FitError(f"still {pages} pages after dropping {max_drops} bullets or entries")
