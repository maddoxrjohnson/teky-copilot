from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from teky.resume.models import PROJECTS, MasterResume, Project, TailoredResume
from teky.resume.pdf import page_count
from teky.resume.render import render

type CompileFn = Callable[[str], Awaitable[Path]]
type Cut = Callable[[TailoredResume], TailoredResume | None]

# Below this score a project or extra goes before any bullet is trimmed.
LOW_RELEVANCE = 5
# A project this far below the best one goes before the best ones lose bullets.
RELEVANCE_GAP = 3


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
    dropped_sections: list[str]


def unit_scores(master: MasterResume, tailored: TailoredResume) -> tuple[list[str], dict[str, int]]:
    """The projects and extras facts on the page, best first, with how much each matters.
    Experience, education and skills are never among them."""
    projects = [
        entry.entry_id
        for entry in tailored.entries
        if isinstance(master.entries_by_id.get(entry.entry_id), Project)
    ]
    extras = tailored.shown_extras(master)
    if tailored.relevance:
        units = [*projects, *extras]
        return units, {unit: tailored.relevance.get(unit, 0) for unit in units}
    # Without the tailor's scores: course projects matter least, then extras, then projects,
    # and within each the later in the master the less.
    shown = {*projects, *extras}
    ordered = [project for project in master.projects if project.id in shown]
    tiers = (
        [project.id for project in ordered if project.section != PROJECTS],
        [fact_id for fact_id in master.extra_sections if fact_id in shown],
        [project.id for project in ordered if project.section == PROJECTS],
    )
    scores = {unit: tier for tier, units in enumerate(tiers) for unit in units}
    return [unit for units in reversed(tiers) for unit in units], scores


def sacrifice_order(master: MasterResume, tailored: TailoredResume) -> list[str]:
    units, scores = unit_scores(master, tailored)
    rank = {unit: i for i, unit in enumerate(units)}
    # Ties go to whatever was ranked lower.
    return sorted(units, key=lambda unit: (scores[unit], -rank[unit]))


def _drop_unit(
    master: MasterResume, order: list[str], *, keep_projects: int, below: int | None = None
) -> Cut:
    def cut(tailored: TailoredResume) -> TailoredResume | None:
        extras = tailored.shown_extras(master)
        on_page = {entry.entry_id for entry in tailored.entries}
        projects = sum(unit in on_page for unit in order)
        for unit in order:
            if below is not None and tailored.relevance.get(unit, 0) >= below:
                continue
            if unit in extras:
                return tailored.model_copy(update={"extras": [e for e in extras if e != unit]})
            if unit in on_page and projects > keep_projects:
                entries = [entry for entry in tailored.entries if entry.entry_id != unit]
                return tailored.model_copy(update={"entries": entries})
        return None

    return cut


def _trim_longest(floor: int) -> Cut:
    def cut(tailored: TailoredResume) -> TailoredResume | None:
        entries = list(tailored.entries)
        if not entries:
            return None
        # Ties go to the lower-ranked entry, and within it the lowest-ranked bullet goes.
        i = max(reversed(range(len(entries))), key=lambda i: len(entries[i].bullets))
        if len(entries[i].bullets) <= floor:
            return None
        entries[i] = entries[i].model_copy(update={"bullets": entries[i].bullets[:-1]})
        return tailored.model_copy(update={"entries": entries})

    return cut


def cut_ladder(master: MasterResume, tailored: TailoredResume) -> list[Cut]:
    order = sacrifice_order(master, tailored)
    # Without scores the fixed order is all there is, so all of it counts as low relevance.
    low = None
    if tailored.relevance:
        best = max(tailored.relevance.values(), default=0)
        low = max(LOW_RELEVANCE, best - RELEVANCE_GAP)
    # Two projects and three bullets an entry still read as a full resume; below that, a little
    # off everything beats losing a relevant project outright.
    return [
        _drop_unit(master, order, keep_projects=2, below=low),
        _trim_longest(floor=3),
        _drop_unit(master, order, keep_projects=1),
        _trim_longest(floor=1),
        _drop_unit(master, order, keep_projects=0),
    ]


def next_cut(ladder: list[Cut], tailored: TailoredResume) -> TailoredResume | None:
    for cut in ladder:
        if (trimmed := cut(tailored)) is not None:
            return trimmed
    return None


def _sections(master: MasterResume, tailored: TailoredResume) -> list[str]:
    sections = [
        entry.section
        for tailored_entry in tailored.entries
        if isinstance(entry := master.entries_by_id.get(tailored_entry.entry_id), Project)
    ]
    sections += [master.extra_sections[fact_id] for fact_id in tailored.shown_extras(master)]
    return list(dict.fromkeys(sections))


def _fit_result(
    master: MasterResume,
    before: TailoredResume,
    after: TailoredResume,
    *,
    tex: str,
    pdf: Path,
    pages: int,
) -> FitResult:
    kept_facts = {*after.source_fact_ids, *after.shown_extras(master)}
    kept_entries = {entry.entry_id for entry in after.entries}
    kept_sections = set(_sections(master, after))
    return FitResult(
        tailored=after,
        tex=tex,
        pdf_path=pdf,
        pages=pages,
        dropped_fact_ids=[
            fact_id
            for fact_id in [*before.source_fact_ids, *before.shown_extras(master)]
            if fact_id not in kept_facts
        ],
        dropped_entry_ids=[e.entry_id for e in before.entries if e.entry_id not in kept_entries],
        dropped_sections=[s for s in _sections(master, before) if s not in kept_sections],
    )


def _restore(original: TailoredResume, current: TailoredResume, unit: str) -> TailoredResume:
    if unit in (original.extras or []):
        keep = {*(current.extras or []), unit}
        extras = [fact_id for fact_id in original.extras or [] if fact_id in keep]
        return current.model_copy(update={"extras": extras})
    now = {entry.entry_id: entry for entry in current.entries}
    entries = [
        now.get(entry.entry_id, entry)
        for entry in original.entries
        if entry.entry_id in now or entry.entry_id == unit
    ]
    return current.model_copy(update={"entries": entries})


async def ensure_fits_one_page(
    master: MasterResume,
    tailored: TailoredResume,
    template: Path,
    compile_tex: CompileFn,
    *,
    max_cuts: int = 60,
) -> FitResult:
    tailored = tailored.model_copy(update={"extras": tailored.shown_extras(master)})
    order = sacrifice_order(master, tailored)
    _, scores = unit_scores(master, tailored)
    ladder = cut_ladder(master, tailored)
    current = tailored
    for _ in range(max_cuts + 1):
        tex = render(master, current, template)
        pdf = await compile_tex(tex)
        pages = page_count(pdf)
        if pages <= 1:
            break
        trimmed = next_cut(ladder, current)
        if trimmed is None:
            raise FitError(f"still {pages} pages with nothing left to cut")
        current = trimmed
    else:
        raise FitError(f"still {pages} pages after {max_cuts} cuts")

    # Cutting a long entry can free more room than was needed, so something cut before it may
    # fit again, as long as nothing that matters more stays cut.
    for unit in reversed(order):
        on_page = {*current.shown_extras(master), *(e.entry_id for e in current.entries)}
        still_cut = [scores[other] for other in order if other not in on_page and other != unit]
        if unit in on_page or scores[unit] < max(still_cut, default=0):
            continue
        candidate = _restore(tailored, current, unit)
        candidate_tex = render(master, candidate, template)
        candidate_pdf = await compile_tex(candidate_tex)
        if (candidate_pages := page_count(candidate_pdf)) <= 1:
            current, tex, pdf, pages = candidate, candidate_tex, candidate_pdf, candidate_pages

    # Whatever room is left goes back to trimmed bullets, most relevant entry first, so a job
    # doesn't stay cut down while a side project keeps its length.
    originals = {entry.entry_id: entry for entry in tailored.entries}
    for entry_id in _bullet_refill_order(master, current):
        while True:
            entries = list(current.entries)
            i = next(i for i, e in enumerate(entries) if e.entry_id == entry_id)
            full = originals[entry_id].bullets
            if len(entries[i].bullets) >= len(full):
                break
            entries[i] = entries[i].model_copy(
                update={"bullets": full[: len(entries[i].bullets) + 1]}
            )
            candidate = current.model_copy(update={"entries": entries})
            candidate_tex = render(master, candidate, template)
            candidate_pdf = await compile_tex(candidate_tex)
            if (candidate_pages := page_count(candidate_pdf)) > 1:
                break
            current, tex, pdf, pages = candidate, candidate_tex, candidate_pdf, candidate_pages
    return _fit_result(master, tailored, current, tex=tex, pdf=pdf, pages=pages)


def _bullet_refill_order(master: MasterResume, tailored: TailoredResume) -> list[str]:
    ids = [entry.entry_id for entry in tailored.entries]
    if tailored.relevance:
        return sorted(ids, key=lambda i: -tailored.relevance.get(i, 0))
    # Without scores, real jobs come before projects.
    return sorted(ids, key=lambda i: isinstance(master.entries_by_id.get(i), Project))
