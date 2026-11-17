from teky.apply.answers.rules import _yes_or_no
from teky.apply.form import FormField
from teky.apply.sheet import DETERMINISTIC_CONFIDENCE, Answer, JobContext, norm, pick_option
from teky.apply.sheet import has as _has

_ASKS_SOURCE = (
    "hear about",
    "how did you hear",
    "where did you hear",
    "how did you find",
    "where did you find",
    "where did you see",
    "how did you learn",
    "referral source",
    "job source",
    "recruitment source",
)
# How forms name each place Teky finds jobs, then the kind of site it is.
_SOURCE_NAMES: dict[str, tuple[str, ...]] = {
    "linkedin": ("LinkedIn", "Social Media", "Social Network", "Job Board"),
    "handshake": ("Handshake", "University/College", "College", "Job Board"),
    "indeed": ("Indeed", "Job Board"),
    "hiringcafe": ("Hiring Cafe", "HiringCafe", "Job Board"),
    "adzuna": ("Adzuna", "Job Board"),
}
_COMPANY_SITE = ("Company Website", "Company Career Site", "Careers Page", "Company Site")
_ATS_SOURCES = (
    "greenhouse",
    "lever",
    "ashby",
    "workday",
    "smartrecruiters",
    "icims",
    "successfactors",
    "taleo",
    "oracle",
)
_POPULAR = ("Indeed", "Glassdoor", "Job Board", "ZipRecruiter", "Handshake", *_COMPANY_SITE)
# What a menu falls back to when a saved step isn't in its list: the source rule's own picks.
FALLBACK_SOURCES = (
    *_SOURCE_NAMES["linkedin"],
    *(name for name in _POPULAR if name not in _COMPANY_SITE),
)


def asks_source(field: FormField) -> bool:
    if not field.is_choice or field.kind == "checkbox" or _yes_or_no(field):
        return False
    # Eightfold's follow-up to "Social Media" is labelled only "Details"; its key says source.
    return _has(norm(field.label), _ASKS_SOURCE) or "source" in field.key.lower()


def source_answer(field: FormField, job: JobContext | None) -> Answer | None:
    """Where the job was found, which nothing hangs on: the board Teky saw it on, else
    LinkedIn, else the best-known job site the form lists."""
    if not asks_source(field):
        return None
    seen = job.platforms[0] if job and job.platforms else None
    if seen in _SOURCE_NAMES:
        tiers = [(_SOURCE_NAMES[seen], f"the job was found on {_SOURCE_NAMES[seen][0]}")]
    elif seen in _ATS_SOURCES:
        tiers = [(_COMPANY_SITE, "the job was found on the company's careers site")]
    else:
        tiers = []
    tiers += [
        (_SOURCE_NAMES["linkedin"], "LinkedIn, as the usual place jobs are found"),
        (_POPULAR, "the best-known job site the form lists"),
    ]
    for names, why in tiers:
        if (option := pick_option(field.options, names)) is not None:
            return Answer(
                field_key=field.key,
                value=option,
                source="default",
                confidence=DETERMINISTIC_CONFIDENCE,
                rationale=why,
            )
    return None
