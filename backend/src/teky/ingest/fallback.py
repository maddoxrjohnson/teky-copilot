import hashlib

from pydantic import BaseModel, Field
from selectolax.lexbor import LexborHTMLParser

from teky.domain.enums import Workplace
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers import AlertParser
from teky.ingest.parsers.common import (
    Details,
    build_posting,
    candidate_urls,
    clean,
    text_lines,
)
from teky.llm.base import LLM
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted

MAX_EMAIL_CHARS = 40_000

SYSTEM = f"""\
You read job alert emails and list the job postings they contain.
Only report postings actually present in the email; never invent or complete missing details.
Skip ads for courses, premium upgrades, career events and anything that is not a single job.
For url, copy the link given for that posting from the LINKS section exactly, or leave it null.

{UNTRUSTED_NOTE}"""


class ExtractedJob(BaseModel):
    title: str
    company: str
    location: str | None = None
    workplace: Workplace = Workplace.UNKNOWN
    salary: str | None = None
    url: str | None = Field(default=None, description="copied verbatim from LINKS")


class ExtractedJobs(BaseModel):
    jobs: list[ExtractedJob]


async def extract_with_llm(
    llm: LLM, model: str, message: MailMessage, parser: AlertParser
) -> list[JobPosting]:
    body, links = _readable(message, parser)
    prompt = (
        f"From: {message.sender_name} <{message.sender}>\nSubject: {message.subject}\n\n"
        f"BODY\n{body}\n\nLINKS\n" + "\n".join(links)
    )[:MAX_EMAIL_CHARS]
    result = await llm.structured(
        system=SYSTEM,
        messages=[{"role": "user", "content": untrusted(prompt, source="email")}],
        schema=ExtractedJobs,
        model=model,
        cache_system=True,
    )

    postings = []
    for job in result.jobs:
        external_id, url = _identify(job, message, links)
        found = Details(company=clean(job.company), location=job.location, salary=job.salary)
        posting = build_posting(
            message,
            source=parser.SOURCE,
            external_id=external_id,
            url=url,
            title=clean(job.title),
            found=found,
            confidence="low",
            workplace=job.workplace,
        )
        if posting is not None:
            postings.append(posting)
    return postings


def _readable(message: MailMessage, parser: AlertParser) -> tuple[str, dict[str, str]]:
    if not message.html:
        return message.text or "", {}
    tree = LexborHTMLParser(message.html)
    # Only job links, rewritten to their canonical form: the raw ones carry one-time login
    # tokens, and a short link Teky will never follow tells the model nothing.
    links: dict[str, str] = {}
    for anchor in tree.css("a[href]"):
        for url in candidate_urls(anchor.attributes.get("href") or ""):
            if (found := parser.job_id(url)) is not None:
                links.setdefault(parser.canonical_url(found), found)
                break
    root = tree.body or tree.root
    body = "\n".join(text_lines(root)) if root is not None else ""
    return body or message.text or "", links


def _identify(job: ExtractedJob, message: MailMessage, links: dict[str, str]) -> tuple[str, str]:
    # A link the model made up must not become the job's url, so only links from the email count.
    if job.url and (found := links.get(job.url)) is not None:
        return found, job.url
    key = "|".join((job.company, job.title, job.location or "")).casefold()
    external_id = "llm-" + hashlib.sha256(key.encode()).hexdigest()[:24]
    return external_id, f"https://mail.google.com/mail/u/0/#all/{message.gmail_id}"
