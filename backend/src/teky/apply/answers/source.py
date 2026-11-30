import re
from collections.abc import Sequence

from teky.apply.answers.bank import bank_answer
from teky.apply.answers.facts import _yes_or_no
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    PATH,
    Answer,
    JobContext,
    Unanswered,
    norm,
    pick_option,
)
from teky.apply.sheet import has as _has

_ASKS_SOURCE = (
    "hear about",
    "how did you hear",
    "where did you hear",
    "how did you find",
    "where did you find",
    "where did you see",
    "how did you learn",
    "first learn about",
    "referral source",
    "job source",
    "recruitment source",
)
# How forms name each place Teky finds jobs, then the kind of site it is.
_SOURCE_NAMES: dict[str, tuple[str, ...]] = {
    "linkedin": ("LinkedIn", "Social Media", "Social Network", "Job Board", "Job Sites"),
    "handshake": ("Handshake", "University/College", "College", "Job Board"),
    "indeed": ("Indeed", "Job Board"),
    "hiringcafe": ("Hiring Cafe", "HiringCafe", "Job Board"),
    "adzuna": ("Adzuna", "Job Board"),
}
COMPANY_SITE = ("Company Website", "Company Career Site", "Careers Page", "Company Site")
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
# How a tenant ends its name for the company's own site: "<Company> Career Page", or just "Website".
_SITE_ENDINGS = (
    "website",
    "web site",
    "career page",
    "careers page",
    "career site",
    "careers site",
    "careers",
)
# Leading words that make a "... Website" row something other than the company's own site.
_NOT_OWN = {"other", "job", "jobs", "external", "third", "party"}
_ADDRESS = re.compile(r"^(?P<first>[\w-]+)(\.[\w-]+)+$")
_NAME_FILLER = {"the", "inc", "corp", "corporation", "company", "co", "llc", "group", "holdings"}
_POPULAR = ("Indeed", "Glassdoor", "Job Board", "ZipRecruiter", "Handshake", *COMPANY_SITE)
# What a menu falls back to when a saved step isn't in its list: the source rule's own picks.
FALLBACK_SOURCES = (
    *_SOURCE_NAMES["linkedin"],
    *(name for name in _POPULAR if name not in COMPANY_SITE),
)


def _numbered(option: str) -> str:
    return re.sub(r"^\s*\d+[.)]\s*", "", option)


def _pick(options: Sequence[str], names: Sequence[str]) -> str | None:
    """pick_option that sees past a "2. " some menus put in front of every option."""
    originals = {_numbered(option): option for option in reversed(options)}
    hit = pick_option(list(originals), names)
    return originals[hit] if hit is not None else None


def _site_lead(option: str) -> list[str] | None:
    """The words before a site ending ("Acme" in "Acme Website"), or None if it isn't a site row."""
    text = norm(_numbered(option))
    for ending in _SITE_ENDINGS:
        if text == ending or text.endswith(f" {ending}"):
            return text.removesuffix(ending).split()
    return None


def _own_site(options: Sequence[str], company: str) -> str | None:
    """The option naming the company's own site, like "<Company> Website" or a bare "Website"."""
    words = [w for w in norm(company).split() if w not in _NAME_FILLER]
    initials = "".join(w[0] for w in words) if len(words) > 1 else None
    for option in options:
        before = _site_lead(option)
        if before is not None and (all(w in words for w in before) or "".join(before) == initials):
            return option
    return None


def _is_site_row(parent: str) -> bool:
    lead = _site_lead(parent)
    own = lead is not None and not _NOT_OWN.intersection(lead)
    return own or _pick([parent], COMPANY_SITE) is not None


def own_site_choice(parent: str, choices: Sequence[str]) -> str | None:
    """The row of the list a company-site choice opens that names that same site, never a board
    or "Other Website". Nothing for a parent that isn't a site row, like "Job Boards"."""
    if not _is_site_row(parent):
        return None
    lead = _site_lead(parent) or []
    parent_text = norm(_numbered(parent))
    if hit := next((c for c in choices if norm(_numbered(c)) == parent_text), None):
        return hit
    allowed = {"corporate", "company", "official", *lead}
    for choice in choices:
        before = _site_lead(choice)
        if before is not None and set(before) <= allowed:
            return choice
    labels = {*lead, "".join(lead)} - {""}
    for choice in choices:
        match = _ADDRESS.match(choice.strip().lower())
        if match and match["first"] in labels:
            return choice
    return choices[0] if len(choices) == 1 else None


def names_own_site(pick: str, company: str) -> bool:
    """Whether a pick names the company's own site, by its own words and with no fallback to
    a lone choice: "Acme Website", "Corporate Website", "acme.org", "ACME Career Page"."""
    if _own_site([pick], company) == pick or _pick([pick], COMPANY_SITE) is not None:
        return True
    words = [w for w in norm(company).split() if w not in _NAME_FILLER]
    spelled = [w for w in norm(company).split() if w != "the"]
    initials = {"".join(w[0] for w in group) for group in (words, spelled) if len(group) > 1}
    lead = _site_lead(pick)
    if lead is not None:
        allowed = {"corporate", "company", "official", *words}
        return not _NOT_OWN.intersection(lead) and (
            set(lead) <= allowed or "".join(lead) in initials
        )
    match = _ADDRESS.match(pick.strip().lower())
    return match is not None and match["first"] in {*words, "".join(words), *initials} - {""}


def asks_source(field: FormField) -> bool:
    if not field.is_choice or _yes_or_no(field):
        return False
    # A lone checkbox is a consent or yes/no box, not a menu; a group is a multi-select list.
    if field.kind == "checkbox" and len(field.options) < 2:
        return False
    # Eightfold's follow-up to "Social Media" is labelled only "Details"; its key says source.
    return _has(norm(field.label), _ASKS_SOURCE) or "source" in field.key.lower()


def asks_where_found(field: FormField) -> bool:
    """Whether the field asks where the job was seen, typed in or picked."""
    return asks_source(field) or _has(norm(field.label), _ASKS_SOURCE)


def source_answer(
    field: FormField, job: JobContext | None, saved: str | None = None
) -> Answer | None:
    """Where the job was found, which nothing hangs on: the board Teky saw it on, else the
    user's saved answer, else LinkedIn, else the best-known job site the form lists."""
    if not asks_source(field):
        return None
    seen = job.platforms[0] if job and job.platforms else None
    tiers: list[tuple[tuple[str, ...], str]] = []
    company_site = "the job was found on the company's careers site"
    if seen in _SOURCE_NAMES:
        tiers.append((_SOURCE_NAMES[seen], f"the job was found on {_SOURCE_NAMES[seen][0]}"))
    elif seen in _ATS_SOURCES:
        tiers.append((COMPANY_SITE, company_site))
        if job and (own := _own_site(field.options, job.company)):
            tiers.append(((_numbered(own),), company_site))
    # "Job Boards > LinkedIn" for a menu whose choice opens another list; a radio group,
    # select or checkbox group has no second step, so only the first is kept.
    first, *rest = saved.split(PATH) if saved else ("",)
    if field.kind != "combobox":
        rest = []
    if first:
        tiers.append(((first,), "the saved answer for where jobs are found"))
    tiers += [
        (_SOURCE_NAMES["linkedin"], "LinkedIn, as the usual place jobs are found"),
        (_POPULAR, "the best-known job site the form lists"),
    ]
    for names, why in tiers:
        if (option := _pick(field.options, names)) is not None:
            value = PATH.join([option, *rest]) if names == (first,) else option
            return Answer(
                field_key=field.key,
                value=[value] if field.kind == "checkbox" else value,
                source="default",
                confidence=DETERMINISTIC_CONFIDENCE,
                rationale=why,
            )
    return None


def covered_pick(field: FormField) -> str | None:
    """The one pick a source menu shows over its search box, as a Workday draft keeps an
    earlier run's; no options can be read behind it."""
    pick = field.current_value
    if field.options or field.kind != "combobox" or not isinstance(pick, list) or len(pick) != 1:
        return None
    return pick[0] if asks_source(field.model_copy(update={"options": pick})) else None


def read_menu(field: FormField) -> FormField:
    """The field with the options an earlier prepare read, where a pick now covers them."""
    if field.options or not field.menu_before:
        return field
    return field.model_copy(update={"options": field.menu_before, "menu_before": []})


def kept_pick(
    field: FormField,
    pick: str,
    bank: Sequence[BankAnswer],
    before: tuple[FormField, Answer] | None,
    *,
    company: str | None,
    job: JobContext | None,
    saved: str | None,
) -> Answer | Unanswered:
    """A covered pick stands only where his own saved answer names it, or where it is what
    Teky picked on the earlier form and would pick again from that form's menu now. Anything
    else may be a person's choice or a stale one, and typing over it finds nothing."""
    menu, made = before or (None, None)
    if menu is not None and (menu.label, menu.kind) != (field.label, field.kind):
        menu = made = None
    # Saved answers are tried on the menu the pick was made from, as they would be then: one
    # none of its rows takes leaves the pick to the source rule, as it did on that form.
    banked = bank_answer(menu or field, bank, company)
    if banked is not None:
        if ends_in(banked.value, pick):
            return banked.model_copy(update={"field_key": field.key})
    elif (
        menu is not None
        and made is not None
        and _made_again(menu, made, job, saved)
        and ends_in(made.value, pick)
    ):
        rationale = (
            f"Teky picked {made.value} on the form before; only {pick} shows over the menu "
            "now, so only that last step was seen here"
        )
        return made.model_copy(update={"rationale": rationale})
    elif (
        banked is None
        and job is not None
        and job.platforms
        and job.platforms[0] in _ATS_SOURCES
        and job.platforms[0] not in _SOURCE_NAMES
        and names_own_site(pick, job.company)
    ):
        # The source rule's first pick for a job seen on its ATS, though the menu walk's last
        # step may never have been stored (a fill that didn't take writes nothing back).
        return Answer(
            field_key=field.key,
            value=pick,
            source="default",
            confidence=DETERMINISTIC_CONFIDENCE,
            rationale=(
                f"the job was found on the company's careers site; {pick}, its own site, "
                "already shows over the menu"
            ),
        )
    return Unanswered(field_key=field.key, reason=already_chosen(pick))


def already_chosen(pick: str) -> str:
    return f"{pick} is already chosen on the form; check it"


def ends_in(value: object, pick: str) -> bool:
    return isinstance(value, str) and norm(value.rsplit(PATH, 1)[-1]) == norm(pick)


def _made_again(menu: FormField, made: Answer, job: JobContext | None, saved: str | None) -> bool:
    if made.source != "default":
        return False
    again = source_answer(menu, job, saved)
    if again is None or not isinstance(again.value, str) or not isinstance(made.value, str):
        return False
    path, made_path = again.value.split(PATH), made.value.split(PATH)
    if made_path == path:
        return True
    # A step past the rule's pick may have come from his saved answer then, not the menu walk.
    # Only LinkedIn is the walk's for certain: it is the first row it looks for, whatever else
    # the list holds, under any row that isn't a site's own.
    return (
        made_path == [*path, made_path[-1]]
        and norm(made_path[-1]) == norm(FALLBACK_SOURCES[0])
        and not _is_site_row(path[-1])
    )
