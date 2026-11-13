import json
import uuid
from dataclasses import dataclass
from typing import Literal

from teky.llm.base import LLM
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.resume.models import (
    Fact,
    MasterResume,
    Schema,
    TailoredBullet,
    TailoredEntry,
    TailoredResume,
)
from teky.resume.structure import PLACEMENT, Violation, lay_out
from teky.resume.verify import (
    Guard,
    enforce,
    find_violations,
    is_rewritten,
    judge_rewrites,
    squash_spaces,
)


class TailorError(Exception):
    pass


Seniority = Literal[
    "intern",
    "new_grad",
    "junior",
    "mid",
    "senior",
    "lead",
    "staff",
    "principal",
    "manager",
    "director",
    "unknown",
]


class JobRequirements(Schema):
    must_have: list[str]
    nice_to_have: list[str]
    responsibilities: list[str]
    seniority: Seniority
    keywords: list[str]


class DraftBullet(Schema):
    fact_id: str
    text: str


class DraftEntry(Schema):
    entry_id: str
    relevance: int
    bullets: list[DraftBullet]


class DraftExtra(Schema):
    fact_id: str
    relevance: int


class SkillGroup(Schema):
    category: str
    items: list[str]


class TailorDraft(Schema):
    entries: list[DraftEntry]
    extras: list[DraftExtra]
    skills: list[SkillGroup]


@dataclass(frozen=True, slots=True)
class TailorResult:
    tailored: TailoredResume
    requirements: JobRequirements
    rewritten: list[str]
    reverted: list[str]
    attempts: int
    violations: list[Violation]


REQUIREMENTS_SYSTEM = f"""\
You read job postings and pull out what the employer is screening for.

- must_have: skills, technologies and qualifications the posting requires.
- nice_to_have: ones it lists as preferred, a plus or a bonus.
- responsibilities: the main duties, each as a short phrase.
- seniority: the level the posting hires at.
- keywords: the exact words and phrases a resume screen would look for, spelled as the posting \
spells them.

Use the posting's own wording and leave out boilerplate about benefits and the company.

{UNTRUSTED_NOTE}"""

TAILOR_RULES = """\
You tailor a candidate's resume to one job posting by choosing, ordering and lightly rewording \
facts from their master resume, which is below. Every bullet must stay true to its fact.

Choosing and ordering:
- Return every experience entry, plus any project entries worth showing for this job, most \
relevant first, and within each entry its bullets most relevant first. Leave out bullets and \
projects that don't help. The resume must fit on one page: whole projects and extras are cut \
lowest relevance first, then bullets from the bottom of each entry, so rank carefully.
- Each bullet cites the fact_id of one fact listed under that same entry, and each fact is \
used at most once.
- relevance: score each entry and each extra you return from 0 (no use for this job) to 10 \
(exactly what it screens for), whatever section it sits in.
- extras: the certifications, leadership and other extra items worth showing, by fact_id, \
most relevant first. They go on the page as written.
- skills: for each category worth showing, its skills most relevant first. Use only the \
category names and skills listed in the master resume.

Rewording:
- You may reword a bullet into the posting's plain wording for something the fact already says, \
tighten it, or move the most relevant part to the front.
- Never add a claim. Keep every number exactly as the fact states it, with its unit, and add \
none. Name only the technologies, products and other proper nouns the fact itself names (for a \
project, also its listed tech); a skill listed elsewhere in the resume doesn't count. Don't \
inflate scope or impact ("company-wide", "team of"), don't upgrade ownership ("built" or \
"contributed" never becomes "led", "owned" or "architected"), and don't add outcomes.
- Keep each bullet about as long as its fact or shorter. When a fact already fits, copy its \
text exactly.
- Backticks mark code, such as a command or function name. Keep them around the same words \
when you reuse those words."""


def _fact_line(fact: Fact) -> str:
    return f"  - {fact.id}: {squash_spaces(fact.text)}"


def master_prompt(master: MasterResume) -> str:
    lines = ["# Master resume", "", "## Experience"]
    for job in master.experience:
        lines.append(f"[{job.id}] {job.role}, {job.org} ({job.start} to {job.end})")
        lines.extend(_fact_line(fact) for fact in job.bullets)
    for section in dict.fromkeys(project.section for project in master.projects):
        lines += ["", f"## {section}"]
        for project in master.projects:
            if project.section == section:
                tech = f" ({', '.join(project.tech)})" if project.tech else ""
                lines.append(f"[{project.id}] {project.name}{tech}")
                lines.extend(_fact_line(fact) for fact in project.bullets)
    if master.extras:
        lines += ["", "## Extras"]
        for title, facts in master.extras.items():
            lines.append(title)
            lines.extend(_fact_line(fact) for fact in facts)
    lines += ["", "## Skills"]
    lines.extend(f"{category}: {', '.join(items)}" for category, items in master.skills.items())
    return "\n".join(lines)


def tailor_system(master: MasterResume) -> str:
    return f"{TAILOR_RULES}\n\n{UNTRUSTED_NOTE}\n\n{master_prompt(master)}"


def tailor_request(title: str, company: str, requirements: JobRequirements) -> str:
    return (
        f"Job: {title} at {company}\n\n"
        "What the posting asks for:\n"
        f"{untrusted(requirements.model_dump_json(indent=2), source='job posting')}\n\n"
        "Tailor the resume to this job."
    )


def retry_request(request: str, draft: TailorDraft, violations: list[Violation]) -> str:
    problems = "\n".join(f"- {v.fact_id or 'resume'}: {v.kind}: {v.detail}" for v in violations)
    return (
        f"{request}\n\nYour previous answer was:\n{draft.model_dump_json(indent=2)}\n\n"
        f"It broke these rules:\n{problems}\n\n"
        "Return the complete resume again. Fix each flagged bullet, or copy its fact text "
        "exactly, and keep everything else as it was."
    )


async def extract_requirements(
    llm: LLM, *, title: str, company: str, description: str, model: str
) -> JobRequirements:
    posting = json.dumps({"title": title, "company": company, "description": description})
    return await llm.structured(
        system=REQUIREMENTS_SYSTEM,
        messages=[{"role": "user", "content": untrusted(posting, source="job posting")}],
        schema=JobRequirements,
        model=model,
    )


def to_tailored(
    master: MasterResume, draft: TailorDraft, job_id: uuid.UUID | None
) -> TailoredResume:
    entries: list[TailoredEntry] = []
    relevance: dict[str, int] = {}
    for entry in draft.entries:
        bullets: list[TailoredBullet] = []
        for bullet in entry.bullets:
            text = squash_spaces(bullet.text)
            fact = master.facts.get(bullet.fact_id)
            # A copy that only lost its backticks or spacing goes back to the fact's own text.
            if fact is not None and (not text or not is_rewritten(fact, text)):
                text = squash_spaces(fact.text)
            if text:
                bullets.append(TailoredBullet(fact_id=bullet.fact_id, text=text))
        if bullets:
            entries.append(TailoredEntry(entry_id=entry.entry_id, bullets=bullets))
            relevance.setdefault(entry.entry_id, _score(entry.relevance))
    for extra in draft.extras:
        relevance.setdefault(extra.fact_id, _score(extra.relevance))
    skills: dict[str, list[str]] = {}
    for group in draft.skills:
        skills.setdefault(group.category, []).extend(group.items)
    return TailoredResume(
        job_id=job_id,
        entries=entries,
        skills=skills,
        extras=[extra.fact_id for extra in draft.extras],
        relevance=relevance,
    )


def _score(relevance: int) -> int:
    return min(max(relevance, 0), 10)


async def tailor_resume(
    llm: LLM,
    master: MasterResume,
    *,
    job_id: uuid.UUID | None,
    title: str,
    company: str,
    description: str,
    smart_model: str,
    fast_model: str,
    max_retries: int = 2,
) -> TailorResult:
    requirements = await extract_requirements(
        llm, title=title, company=company, description=description, model=fast_model
    )
    system = tailor_system(master)
    request = content = tailor_request(title, company, requirements)
    guard = Guard(master)
    # (fact id, text) pairs both layers passed; only these rewrites make it onto the page.
    approved: set[tuple[str, str]] = set()

    for attempt in range(1, max_retries + 2):
        draft = await llm.structured(
            system=system,
            messages=[{"role": "user", "content": content}],
            schema=TailorDraft,
            model=smart_model,
            cache_system=True,
        )
        tailored = to_tailored(master, draft, job_id)
        violations = find_violations(master, tailored, guard)
        flagged = {v.fact_id for v in violations if v.kind not in PLACEMENT}
        pending = [
            (p.fact, p.bullet)
            for p in lay_out(master, tailored).placed
            if is_rewritten(p.fact, p.bullet.text)
            and p.fact.id not in flagged
            and (p.fact.id, p.bullet.text) not in approved
        ]
        unsupported = await judge_rewrites(llm, pending, model=smart_model)
        rejected = {v.fact_id for v in unsupported}
        approved.update((f.id, b.text) for f, b in pending if f.id not in rejected)
        violations += unsupported
        if not violations or attempt > max_retries:
            break
        content = retry_request(request, draft, violations)

    final, reverted = enforce(master, tailored, approved)
    if not final.entries:
        raise TailorError("no tailored entry could be traced back to the master resume")
    facts = master.facts
    return TailorResult(
        tailored=final,
        requirements=requirements,
        rewritten=[b.fact_id for b in final.bullets if is_rewritten(facts[b.fact_id], b.text)],
        reverted=reverted,
        attempts=attempt,
        violations=violations,
    )
