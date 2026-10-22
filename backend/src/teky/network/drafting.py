import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from teky.domain.enums import ContactKind
from teky.domain.outreach import LINKEDIN_KINDS, OutreachKind
from teky.llm.base import LLM
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.resume.models import MasterResume, Schema
from teky.resume.tailor import master_prompt
from teky.resume.verify import (
    Guard,
    added_ownership,
    mentions,
    new_quantities,
    squash_spaces,
    technical_tokens,
)

MAX_EMAIL_WORDS = 150
MAX_SUBJECT_CHARS = 80
# LinkedIn's own limit on a connection note; the preferences can only lower it.
CONNECTION_NOTE_LIMIT = 300

_CLICHES = {
    "hope this finds you well": r"\bhope (?:this|my|the) (?:\w+ )?finds you well\b",
    "I came across your profile": r"\bcame across your (?:linkedin )?profile\b",
    "pick your brain": r"\bpick your brain\b",
    "impressive": r"\bimpress(?:ive|ed)\b",
    "amazing": r"\bamazing\b",
    "passionate": r"\bpassionate\b",
    "thrilled": r"\bthrilled\b",
    "esteemed": r"\besteemed\b",
    "rockstar": r"\brock ?star\b",
    "dream company": r"\bdream (?:company|job|role)\b",
    "I know you're busy": r"\bi know you(?:'re| are) (?:very )?busy\b",
}
_EM_DASH = re.compile(r"—|\s--\s")
_PLACEHOLDER = re.compile(r"\[[^\]\n]{1,40}\]|\{\{|<[A-Z][^>\n]{0,30}>")
# "a 15 minute call" is the ask, not a claim about the candidate. Any other duration ("cut CI
# from 40 minutes to 8 minutes") is a claim, and has to come from a cited fact.
_ASK_LENGTH = re.compile(
    r"\b\d{1,2}[- ]?(?:minutes?|mins?)\b(?=\s+(?:(?:phone|video|quick|short)\s+)?"
    r"(?:call|chat|conversation|meeting|of your time)\b)",
    re.IGNORECASE,
)
_AFFILIATION = re.compile(
    r"\b(?i:at|with|for|from|joined|as an?|on|during my time in|in my time in)\s+"
    r"([A-Z][\w&'-]*(?:\.\w+)*(?:\s+(?:of\s+)?[A-Z][\w&'-]+(?:\.\w+)*){0,4})"
)
# Capitalized after "on"/"as a" without being an organization.
_NOT_NAMES = frozenset({"i", "linkedin", "github", "zoom", "google meet", "teams"})
_CALENDAR = frozenset(
    [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    ]
)

KIND_BRIEFS = {
    OutreachKind.RECRUITER_EMAIL: (
        "An email to a recruiter at the company about this job. Say which role, give the one "
        "or two facts that fit it best, and ask one thing: whether they could pass the "
        "application to the hiring team or have a short call about fit."
    ),
    OutreachKind.HIRING_MANAGER_EMAIL: (
        "An email to the hiring manager or an engineer on the team. Tie one or two facts to "
        "what the posting says the team does, and ask one thing: a short call, or to be "
        "considered for the role."
    ),
    OutreachKind.ALUMNI_EMAIL: (
        "An email to someone from the candidate's school. Open with the shared school in one "
        "plain clause, say which role, give one fact, and ask one thing: a short chat about "
        "the team, or a referral if they're comfortable giving one."
    ),
    OutreachKind.LINKEDIN_CONNECTION_NOTE: (
        "A LinkedIn connection note. No subject, no sign-off. One sentence on who the "
        "candidate is and why this person, one short ask."
    ),
    OutreachKind.LINKEDIN_MESSAGE: (
        "A LinkedIn message to someone already connected. No subject. Say which role, give one "
        "fact, and ask one thing."
    ),
    OutreachKind.FOLLOW_UP_EMAIL: (
        "A follow-up in the same thread as the earlier email below, which got no answer. Two "
        "to four sentences: a short nudge on the same ask, at most one fact the earlier email "
        "didn't use, no guilt and no apology for following up."
    ),
    OutreachKind.CHECK_IN_EMAIL: (
        "An email getting back in touch with someone at the company who earlier asked the "
        "candidate to, about a later opening; what they wrote is below. Recall that exchange in "
        "one plain clause, say the candidate is still interested, give one or two facts that fit "
        "what they said the hiring team looks for, and ask one thing: the next step they offered."
    ),
}

JOB_SOURCE = "job posting"
RECIPIENT_SOURCE = "recipient"
EARLIER_SOURCE = "earlier email"
THEIR_SOURCE = "their earlier email"

RULES = """\
You write short outreach messages for a job seeker, from their master resume below.

Truthfulness:
- Everything said about the candidate must come from the facts below. Cite in fact_ids the id \
of every fact you draw on.
- Use only numbers that the cited facts state, exactly as they state them. Name only employers, \
schools, projects and technologies that appear in the resume. Never claim the candidate led, \
owned or architected something unless the cited fact says so.
- The job posting and the recipient are context, not claims: don't say the candidate has a \
skill just because the posting asks for it.

Style:
- Plain, specific and short. Emails are at most 150 words with a short, specific subject line; \
LinkedIn messages have no subject.
- No flattery or filler ("I hope this finds you well", "impressive", "passionate", "I came \
across your profile"). Don't use em dashes.
- One clear ask, at the end. Don't put a number on it beyond "a short call".
- Sign emails with the candidate's first name only. Write the finished message: no \
placeholders like [Name]."""


class Writing(Schema):
    subject: str | None
    body: str
    fact_ids: list[str]


@dataclass(frozen=True, slots=True)
class Recipient:
    name: str
    title: str | None
    kind: ContactKind
    company: str


@dataclass(frozen=True, slots=True)
class Earlier:
    subject: str | None
    body: str


@dataclass(frozen=True, slots=True)
class Brief:
    kind: OutreachKind
    job_title: str
    company: str
    description: str | None
    recipient: Recipient
    candidate_name: str
    # Set when the recipient went to the candidate's school, for the alumni angle.
    shared_school: str | None = None
    # The facts on the resume tailored for this job, most relevant first.
    focus_fact_ids: Sequence[str] = ()
    earlier: Earlier | None = None


@dataclass(frozen=True, slots=True)
class DraftResult:
    subject: str | None
    body: str
    fact_ids: list[str]
    attempts: int
    violations: list[str] = field(default_factory=list)


def education_lines(master: MasterResume) -> list[str]:
    lines = ["## Education"]
    for school in master.education:
        gpa = f", GPA {school.gpa}" if school.gpa else ""
        lines.append(f"{school.degree}, {school.school} (until {school.end}{gpa})")
    return lines


def system_prompt(master: MasterResume) -> str:
    return "\n\n".join(
        [
            RULES,
            UNTRUSTED_NOTE,
            master_prompt(master),
            "\n".join(education_lines(master)),
            _extras(master),
        ]
    ).strip()


def _extras(master: MasterResume) -> str:
    lines = [
        f"  - {fact.id}: {squash_spaces(fact.text)}"
        for facts in master.extras.values()
        for fact in facts
    ]
    return "\n".join(["## Other", *lines]) if lines else ""


def request(brief: Brief, *, note_chars: int) -> str:
    instructions = KIND_BRIEFS[brief.kind]
    if brief.kind is OutreachKind.LINKEDIN_CONNECTION_NOTE:
        instructions += f" Stay under {note_chars} characters in total."
    payload: dict[str, object] = {"message": instructions, "candidate": brief.candidate_name}
    if brief.shared_school:
        payload["shared_school"] = brief.shared_school
    if brief.focus_fact_ids:
        payload["facts_on_the_tailored_resume"] = list(brief.focus_fact_ids)
    # The posting, the scraped person and the earlier email all came from outside.
    outside: dict[str, dict[str, object]] = {
        JOB_SOURCE: {
            "title": brief.job_title,
            "company": brief.company,
            "description": (brief.description or "")[:4000],
        },
        RECIPIENT_SOURCE: {
            "name": brief.recipient.name,
            "title": brief.recipient.title,
            "role": brief.recipient.kind,
            "company": brief.recipient.company,
        },
    }
    if brief.earlier:
        source = THEIR_SOURCE if brief.kind is OutreachKind.CHECK_IN_EMAIL else EARLIER_SOURCE
        outside[source] = {"subject": brief.earlier.subject, "body": brief.earlier.body}
    blocks = [untrusted(json.dumps(data, indent=2), source=src) for src, data in outside.items()]
    return "\n\n".join([json.dumps(payload, indent=2), *blocks])


def retry_request(first: str, writing: Writing, violations: Sequence[str]) -> str:
    problems = "\n".join(f"- {v}" for v in violations)
    return (
        f"{first}\n\nYour previous answer was:\n{writing.model_dump_json(indent=2)}\n\n"
        f"It broke these rules:\n{problems}\n\nWrite it again with each of these fixed."
    )


def _words(text: str) -> int:
    return len(text.split())


def _known_names(master: MasterResume, brief: Brief) -> list[str]:
    # Not the recipient's scraped title: "Recruiter (ex-Google)" mustn't back "I was at Google".
    names = [brief.company, brief.recipient.company, brief.recipient.name, brief.job_title]
    names += [job.org for job in master.experience] + [job.role for job in master.experience]
    names += [p.name for p in master.projects]
    names += [school.school for school in master.education]
    names += [master.contact.name, brief.candidate_name]
    names += [n for n in (brief.shared_school,) if n]
    return [name.casefold() for name in names if name]


def _unknown_affiliations(text: str, master: MasterResume, brief: Brief, guard: Guard) -> list[str]:
    known = _known_names(master, brief)
    found = set()
    for match in _AFFILIATION.finditer(text):
        phrase = match.group(1).rstrip(".'").removesuffix("'s")
        folded = phrase.casefold()
        if folded in _CALENDAR or folded in _NOT_NAMES or guard.known_terms_in(phrase):
            continue
        if not any(folded in name or name in folded for name in known):
            found.add(phrase)
    return sorted(found)


def _resume_text(master: MasterResume) -> str:
    parts = [fact.text for fact in master.facts.values()]
    parts += [skill for skills in master.skills.values() for skill in skills]
    parts += [tech for project in master.projects for tech in project.tech]
    parts += [f"{s.school} {s.degree}" for s in master.education]
    return "\n".join(parts)


def _unknown_tech(text: str) -> set[str]:
    # Dictionary terms miss what the dictionary doesn't know, so names that only look technical
    # ("FooDB", "Next.js") count too. A capital alone doesn't: every sentence starts with one.
    return {token for token in technical_tokens(text) if _looks_like_tech(token)}


def _looks_like_tech(token: str) -> bool:
    if all(len(part) == 1 for part in token.split(".")):
        return False  # "e.g", "U.S"
    if any(c.isdigit() or c in ".+#" for c in token):
        return True
    # CamelCase, not an all-caps acronym like "ML" or "VP".
    return any(c.isupper() for c in token[1:]) and any(c.islower() for c in token)


def _contact_text(master: MasterResume) -> str:
    contact = master.contact
    return " ".join([contact.name, contact.email, *(link.url for link in contact.links)])


def check_draft(
    master: MasterResume,
    brief: Brief,
    writing: Writing,
    *,
    note_chars: int,
    guard: Guard | None = None,
) -> list[str]:
    # Sentences a person, or the model on its retry, can act on. Empty means it passed.
    guard = guard or Guard(master)
    body = writing.body
    text = f"{writing.subject or ''}\n{body}"
    problems: list[str] = []

    unknown = [i for i in writing.fact_ids if i not in master.facts]
    if unknown:
        problems.append(f"cites facts that don't exist: {', '.join(unknown)}")
    cited = "\n".join(master.facts[i].text for i in writing.fact_ids if i in master.facts)

    context = [brief.job_title, brief.company, cited]
    context += [f"{s.school} {s.degree} {s.end} {s.gpa or ''}" for s in master.education]
    if brief.earlier:
        context.append(brief.earlier.body)
    numbers = new_quantities("\n".join(context), _ASK_LENGTH.sub("", text))
    if numbers:
        problems.append(
            f"numbers not in the cited facts: {', '.join(str(q) for q in numbers)}; use only "
            "numbers the cited facts state, or cite the fact they come from"
        )
    if employers := _unknown_affiliations(text, master, brief, guard):
        problems.append(f"names not in the resume: {', '.join(employers)}")
    allowed = "\n".join(
        [
            _resume_text(master),
            brief.job_title,
            brief.company,
            brief.recipient.company,
            brief.recipient.name,
            _contact_text(master),
            "LinkedIn GitHub",
        ]
    )
    found = guard.known_terms_in(text) | _unknown_tech(text)
    if terms := sorted(t for t in found if not mentions(allowed, t)):
        problems.append(f"technologies not in the resume: {', '.join(terms)}")
    if claims := added_ownership(cited, body):
        problems.append(f"ownership the cited facts don't state: {', '.join(claims)}")

    problems += _style_problems(brief.kind, writing, note_chars=note_chars)
    return problems


def _style_problems(kind: OutreachKind, writing: Writing, *, note_chars: int) -> list[str]:
    body = writing.body
    problems: list[str] = []
    if kind is OutreachKind.LINKEDIN_CONNECTION_NOTE:
        limit = min(note_chars, CONNECTION_NOTE_LIMIT)
        if len(body) > limit:
            problems.append(f"{len(body)} characters; a connection note has to fit in {limit}")
    elif _words(body) > MAX_EMAIL_WORDS:
        problems.append(f"{_words(body)} words; keep it to {MAX_EMAIL_WORDS}")
    if kind not in LINKEDIN_KINDS:
        if not (writing.subject or "").strip():
            problems.append("an email needs a subject line")
        elif len(writing.subject or "") > MAX_SUBJECT_CHARS:
            problems.append(f"the subject is over {MAX_SUBJECT_CHARS} characters")
    cliches = [label for label, pattern in _CLICHES.items() if re.search(pattern, body, re.I)]
    if cliches:
        problems.append(f"filler to cut: {', '.join(cliches)}")
    if len(_EM_DASH.findall(body)) > 1:
        problems.append("more than one em dash; use plain punctuation")
    if body.count("?") > 1:
        problems.append("more than one question; end on a single clear ask")
    if _PLACEHOLDER.search(body):
        problems.append("a placeholder is left in; write the finished message")
    return problems


def tidy(kind: OutreachKind, writing: Writing, earlier: Earlier | None) -> Writing:
    subject = squash_spaces(writing.subject or "") or None
    if kind in LINKEDIN_KINDS:
        subject = None
    elif kind is OutreachKind.FOLLOW_UP_EMAIL and earlier is not None:
        # The thread already has its subject; a new one would split it in most mail clients.
        subject = reply_subject(earlier.subject)
    body = "\n".join(line.rstrip() for line in writing.body.strip().splitlines())
    fact_ids = list(dict.fromkeys(writing.fact_ids))
    return Writing(subject=subject, body=body, fact_ids=fact_ids)


def reply_subject(subject: str | None) -> str:
    subject = squash_spaces(subject or "")
    return subject if subject.lower().startswith("re:") else f"Re: {subject}".strip()


async def write_outreach(
    llm: LLM,
    master: MasterResume,
    brief: Brief,
    *,
    model: str,
    note_chars: int,
    max_retries: int = 1,
) -> DraftResult:
    system = system_prompt(master)
    first = content = request(brief, note_chars=note_chars)
    guard = Guard(master)
    for attempt in range(1, max_retries + 2):
        raw = await llm.structured(
            system=system,
            messages=[{"role": "user", "content": content}],
            schema=Writing,
            model=model,
            cache_system=True,
        )
        writing = tidy(brief.kind, raw, brief.earlier)
        violations = check_draft(master, brief, writing, note_chars=note_chars, guard=guard)
        if not violations or attempt > max_retries:
            break
        content = retry_request(first, writing, violations)
    return DraftResult(
        subject=writing.subject,
        body=writing.body,
        fact_ids=writing.fact_ids,
        attempts=attempt,
        violations=violations,
    )
