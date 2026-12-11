import re
from dataclasses import replace

from teky.apply.answers.questionnaire import (
    BY_ID,
    STRICT_SCORE,
    YES_NO,
    asked_wordings,
    question_score,
)
from teky.apply.form import FormField
from teky.apply.profile import Profile
from teky.apply.sheet import DETERMINISTIC_CONFIDENCE, Answer, Unanswered, is_placeholder, norm
from teky.resume.models import Experience, MasterResume

FORMER_EMPLOYEE = "former_employee"
# Shorter wordings than the saved answer's patterns, which the resume can answer safely since it
# names the company.
_MORE_WORDINGS = (
    "Have you previously worked for this company?",
    "Have you ever worked for this company?",
    "Have you ever worked for this company or any of its subsidiaries?",
)
_QUESTION = replace(
    BY_ID[FORMER_EMPLOYEE], patterns=(*BY_ID[FORMER_EMPLOYEE].patterns, *_MORE_WORDINGS)
)
# Asked alongside, these make it a question the resume can't answer.
_OTHER_QUESTION = re.compile(
    r"\b(?:rehire|terminat|fired|dismiss|discharg|reason for leaving|relative|family|related"
    r"|know (?:any|some))"
)
_REFERS_TO_COMPANY = re.compile(
    r"\b(?:this (?:company|organi[sz]ation|employer|firm)|our (?:company|organi[sz]ation|firm)"
    r"|us|here)\b"
)
_AFFILIATES = re.compile(r"\b(?:subsidiar|affiliat|parent compan|sister compan)")
_NUMBER = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve|several|few)"
_TIME_WINDOW = re.compile(
    rf"\b(?:(?:in|during|over) (?:the )?)?(?:last|past|previous|within)(?: the (?:last|past))?"
    rf"(?: {_NUMBER})? (?:years?|yrs?|months?|decades?)\b|\b(?:since|before|after) (?:19|20)\d\d\b"
)
_GENERIC_WORDS = frozenset(
    {"the", "inc", "llc", "ltd", "corp", "corporation", "co", "company", "group", "holdings"}
)


def _core(name: str) -> str:
    words = norm(name).split()
    if words and words[0] == "the":
        words = words[1:]
    while words and words[-1] in _GENERIC_WORDS:
        words = words[:-1]
    return " ".join(words)


# Words too common in company names to suggest two names are one company.
_COMMON_WORDS = frozenset(
    {
        "systems",
        "services",
        "solutions",
        "technologies",
        "technology",
        "global",
        "international",
        "consulting",
        "health",
        "healthcare",
        "financial",
        "partners",
        "labs",
        "software",
        "national",
        "american",
        "united",
    }
)


def company_match(org: str, company: str) -> bool | None:
    """True when the names are the same once case, punctuation, spacing and legal or generic
    words are dropped; None when they might be ("Delta Dental" and "Delta", "J.P. Morgan" and
    "JPMorgan Chase"), which only he can tell; False otherwise."""
    x, y = _core(org), _core(company)
    if not x or not y:
        return False
    if x.replace(" ", "") == y.replace(" ", ""):
        return True
    if re.search(rf"\b{re.escape(x)}\b", y) or re.search(rf"\b{re.escape(y)}\b", x):
        return None
    a, b = x.replace(" ", ""), y.replace(" ", "")
    if a.startswith(b) or b.startswith(a):
        return None
    shared = {w for w in set(x.split()) & set(y.split()) if len(w) >= 4}
    return None if shared - _COMMON_WORDS else False


def _asks_about(label: str, company: str) -> bool:
    if _OTHER_QUESTION.search(norm(label)):
        return False
    # Scored as the plain question, so the stops for these can find it.
    label = _TIME_WINDOW.sub("in the past", label.lower())
    label = re.sub(r"\baffiliat\w*", "subsidiaries", label)
    for name in {company, _core(company)}:
        if question_score(label, _QUESTION, name) >= STRICT_SCORE and any(
            _REFERS_TO_COMPANY.search(w) for w in asked_wordings(label, name)
        ):
            return True
    return False


def _yes_no(field: FormField, yes: bool) -> tuple[str, bool] | None:
    """The option meaning yes or no, and whether it's a menu whose rows are read only once
    opened."""
    options = [o for o in field.options if not is_placeholder(o)]
    if field.kind == "combobox" and not options:
        return ("Yes" if yes else "No"), True
    if field.kind not in {"radio", "select", "combobox"} or len(options) != 2:
        return None
    word = "yes" if yes else "no"
    # "Yes, I have" and "No, I have not" as well as plain Yes and No.
    picks = [o for o in options if norm(o) == word or norm(o).startswith(f"{word} ")]
    return (picks[0], False) if len(picks) == 1 else None


def _held(job: Experience) -> str:
    return f"{job.role}, {job.start} to {job.end}"


def _unsettled(
    asked: str, matches: list[tuple[Experience, bool | None]], company: str, *, worked: bool
) -> str | None:
    """Why the resume can't settle the question, or None when it can."""
    if _TIME_WINDOW.search(asked):
        return "it asks about a stretch of time your resume's dates may not settle"
    if worked:
        return None
    if maybe := next((e for e, same in matches if same is None), None):
        return f"your resume lists {maybe.org}: is that {company}?"
    if _AFFILIATES.search(asked):
        # One could be on the resume under a name of its own.
        return f"a subsidiary or affiliate of {company} could be on your resume"
    return None


def former_employer_answer(
    field: FormField, profile: Profile, master: MasterResume | None, company: str | None
) -> Answer | Unanswered | None:
    """Whether he has worked for the company applied to, from the resume's experience: projects
    aren't employers. A blanket saved answer can't know which companies he worked for; this can."""
    if not company or not _asks_about(field.label, company):
        return None
    if FORMER_EMPLOYEE in profile.ask_each_time:
        return Unanswered(field_key=field.key, reason="you asked to answer this yourself each time")
    if master is None or not master.experience:
        return None

    matches = [(e, company_match(e.org, company)) for e in master.experience]
    job = next((e for e, same in matches if same), None)
    if why := _unsettled(norm(field.label), matches, company, worked=job is not None):
        return Unanswered(field_key=field.key, reason=f"{why}: answer this yourself")
    pick = _yes_no(field, job is not None)
    if pick is None:
        return None
    option, lazy = pick
    return Answer(
        field_key=field.key,
        value=option,
        source="resume",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"{job.org} is on your resume ({_held(job)})"
        if job
        else f"{company} isn't an employer on your resume",
        exact_name=True,
        only_among=list(YES_NO) if lazy else [],
    )
