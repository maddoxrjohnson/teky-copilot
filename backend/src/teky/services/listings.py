"""Jobs the user sends from the page they have open, with the extension's "Send this job to Teky".

All of it comes from what the extension read off that page after the click; Teky never opens a
LinkedIn, Handshake or Indeed page itself. A send from a board's listing makes the job if Teky
didn't have it, and asks for an application whatever its fit score. A send from the company's own
apply page, which LinkedIn's Apply button leads to, ties that page to the job sent before it.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import httpx
from rapidfuzz import fuzz
from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from teky.ats import known_ats
from teky.ats.base import Board
from teky.ats.discovery import Found, detect_embedded_ats, probe_found
from teky.db.models import (
    Application,
    Company,
    Event,
    Job,
    JobSourceRecord,
    PreparedForm,
    holds_job,
    in_flight,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, DescriptionSource, EntityType, JobSource
from teky.domain.jobs import JobPosting, normalize_company_name, normalize_text, usable_description
from teky.http import is_blocked_host
from teky.ingest.parsers import PARSERS, hiringcafe
from teky.ingest.parsers.common import clean_location, guess_workplace
from teky.services.copilot import FUZZY_MAX_CONFIDENCE, FUZZY_MIN, closest, listing_key
from teky.services.descriptions import (
    DescriptionRefused,
    DescriptionTooShort,
    described,
    set_description,
    waiting_for_description,
)
from teky.services.events import record_event
from teky.services.jobs import find_job, upsert_job_from_source
from teky.services.workflow import (
    channel_for,
    create_application,
    fills_in_chrome_only,
    transition_application,
)

SENT = "sent_from_extension"
APPLY_PAGE_LINKED = "apply_page_linked"
APPLY_PAGE_CHECKED = "apply_page_checked"
ATS_RATE_LIMITED = "ats_lookup_rate_limited"
ATS_RETRIED = "ats_lookup_retried"
# Discovery waited on a web search the day's budget refused or that failed.
ATS_SEARCH_DEFERRED = "ats_search_deferred"
# An apply page sent without a hint is matched against jobs sent this recently.
LINK_WINDOW = timedelta(days=7)
# Moved to the ATS only while nothing has been tailored for the copilot yet.
_MOVABLE = frozenset({ApplicationStatus.DISCOVERED, ApplicationStatus.MATCHED})

_PARSERS = {parser.SOURCE: parser for parser in PARSERS}
# What an older extension could read in place of a listing's title: its pay line
# ("$100.8K/yr - $151.2K/yr") or one of the labels beside it.
_PAY_UNITS = re.compile(r"\b(?:yr|hr|year|hour|mo|month)\b|(?<=\d)k\b", re.IGNORECASE)
_LABEL = re.compile(
    r"full[- ]time|part[- ]time|contract|temporary|internship|volunteer|entry level|associate"
    r"|mid-senior level|remote|hybrid|on-?site",
    re.IGNORECASE,
)


def not_a_title(title: str | None) -> bool:
    if not title:
        return False
    if _LABEL.fullmatch(title.strip()):
        return True
    return any(c.isdigit() for c in title) and not any(
        c.isalpha() for c in _PAY_UNITS.sub("", title)
    )


class ApplyKind(StrEnum):
    # LinkedIn's own form: the user applies there, with the copilot filling it in.
    EASY_APPLY = "easy_apply"
    # The company's site, where Teky can fill the form if it finds the ATS listing.
    EXTERNAL = "external"


class SendOutcome(StrEnum):
    SENT = "sent"
    LINKED = "linked"
    # Matched by text alone; nothing was saved until the user says it's the right job.
    CONFIRM = "confirm"


class ListingUnreadable(Exception):
    def __init__(self) -> None:
        super().__init__("couldn't read the job's title and company off the page")


class NotAnApplyPage(Exception):
    def __init__(self) -> None:
        super().__init__("this page is neither a job's listing nor a company's apply page")


class NoJobForPage(Exception):
    def __init__(self) -> None:
        super().__init__("no job Teky knows matches this page; send the job from its listing first")


@dataclass(frozen=True, slots=True)
class Listing:
    url: str
    title: str | None = None
    company: str | None = None
    location: str | None = None
    text: str | None = None
    apply: ApplyKind | None = None
    apply_url: str | None = None
    # The job last sent from the tab this page was opened from, as the extension remembers it.
    job_id: uuid.UUID | None = None
    confirmed: bool = False


@dataclass(slots=True)
class Sent:
    outcome: SendOutcome
    job: Job
    company: Company
    confidence: float = 1.0
    created: bool = False
    description_saved: bool = False
    # One already made for the job, so the send asks for nothing new.
    application: Application | None = None


async def send_listing(
    session: AsyncSession, http: httpx.AsyncClient, listing: Listing, *, pairing_id: uuid.UUID
) -> Sent:
    if (key := _board_listing(listing.url)) is not None:
        return await _from_board(session, http, listing, *key, pairing_id=pairing_id)
    return await _from_apply_page(session, http, listing, pairing_id=pairing_id)


async def _titled_by_extension(session: AsyncSession, job: Job | None) -> bool:
    """Nothing but an earlier read of a listing page named this job, so a newer read wins."""
    if job is None or job.ats_job_id is not None:
        return False
    raws = await session.scalars(
        select(JobSourceRecord.raw).where(JobSourceRecord.job_id == job.id)
    )
    return all(raw.get("via") == "extension" and "gmail_id" not in raw for raw in raws)


def _board_listing(url: str) -> tuple[JobSource, str] | None:
    key = listing_key(url)
    if key is None:
        return None
    source, external_id = key
    if source is JobSource.HIRINGCAFE:
        # Its ids are stored as the alerts spell them; listing_key folds them for comparing.
        external_id = hiringcafe.job_id(url) or external_id
    return source, external_id


def outside_page(url: str | None) -> str | None:
    """The URL, if it's a page Teky may look at: not one of the boards it never opens."""
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return None if is_blocked_host(parts.hostname) else url


async def _from_board(
    session: AsyncSession,
    http: httpx.AsyncClient,
    listing: Listing,
    source: JobSource,
    external_id: str,
    *,
    pairing_id: uuid.UUID,
) -> Sent:
    canonical = _PARSERS[source].canonical_url(external_id)
    page = outside_page(listing.apply_url) if listing.apply is ApplyKind.EXTERNAL else None
    record = await session.scalar(
        select(JobSourceRecord).where(
            JobSourceRecord.source == source, JobSourceRecord.external_id == external_id
        )
    )
    created = False
    title = None if not_a_title(listing.title) else listing.title
    if title and listing.company:
        # The alert's own notes stay; the page only vouches for what the alert said.
        raw: dict[str, Any] = {"confidence": "high", **(record.raw if record else {})}
        posting = JobPosting(
            company_name=listing.company,
            title=title,
            apply_url=page or canonical,
            source=source,
            external_id=external_id,
            url=canonical,
            location=clean_location(listing.location),
            workplace=guess_workplace(listing.location, title),
            raw=raw | {"via": "extension"},
        )
        known = await session.get(Job, record.job_id) if record else None
        known = known or await find_job(session, posting)
        # Asked before the upsert marks this listing's record as the extension's too.
        renamable = await _titled_by_extension(session, known)
        job = await upsert_job_from_source(session, posting)
        created = known is None or known.id != job.id
        if not_a_title(job.title) or (renamable and not created):
            job.title = title
    elif record is not None:
        job = await session.get_one(Job, record.job_id)
    else:
        raise ListingUnreadable
    if job.closed_at is not None:
        raise DescriptionRefused(f"job {job.id} is closed")

    if page is not None and job.ats_job_id is None:
        await _link_apply_page(session, http, job, page, pairing_id=pairing_id)
    extra = {"pairing_id": str(pairing_id), "page_url": listing.url}
    saved = await _describe(session, job, listing.text, extra)
    application = await _holding(session, job)
    company_page = listing.apply is ApplyKind.EXTERNAL and outside_page(job.apply_url) is not None
    if application is not None and company_page:
        await _hand_to_teky(session, application)
    if application is None:
        # Nothing to score or tailor against without it.
        if not job.has_description:
            raise DescriptionTooShort
        _request(session, job, listing.url, listing.apply, page, pairing_id=pairing_id)
    return Sent(
        SendOutcome.SENT,
        job,
        await session.get_one(Company, job.company_id),
        created=created,
        description_saved=saved,
        application=application,
    )


async def _from_apply_page(
    session: AsyncSession, http: httpx.AsyncClient, listing: Listing, *, pairing_id: uuid.UUID
) -> Sent:
    page = outside_page(listing.url)
    if page is None:
        raise NotAnApplyPage
    job, confidence = await _job_for_page(session, listing)
    company = await session.get_one(Company, job.company_id)
    if confidence < 1.0 and not listing.confirmed:
        return Sent(SendOutcome.CONFIRM, job, company, confidence=confidence)

    # An ATS listing already found for the job says more than any page the user is on.
    if job.ats_job_id is None:
        await _link_apply_page(session, http, job, page, pairing_id=pairing_id)
    extra = {"pairing_id": str(pairing_id), "page_url": page}
    saved = await _describe(session, job, listing.text, extra)
    application = await _holding(session, job)
    if application is not None:
        # The company's own form, reached from a listing whose Apply hid its address.
        await _hand_to_teky(session, application)
    elif job.has_description:
        _request(session, job, page, ApplyKind.EXTERNAL, page, pairing_id=pairing_id)
    return Sent(
        SendOutcome.LINKED,
        job,
        company,
        confidence=confidence,
        description_saved=saved,
        application=application,
    )


async def _job_for_page(session: AsyncSession, listing: Listing) -> tuple[Job, float]:
    if listing.job_id is not None:
        hinted = await session.get(Job, listing.job_id)
        if hinted is not None and hinted.closed_at is None:
            company = await session.get_one(Company, hinted.company_id)
            return hinted, _agreement(hinted.title, company.name, listing)
    since = datetime.now(UTC) - LINK_WINDOW
    candidates = await session.scalars(
        select(Job)
        .where(Job.closed_at.is_(None), or_(waiting_for_description(), _sent_since(since)))
        .options(selectinload(Job.company))
        .order_by(Job.created_at.desc(), Job.id)
    )
    found = closest(list(candidates), lambda job: job, listing.title, listing.company)
    if found is None:
        raise NoJobForPage
    return found


def _agreement(title: str, company: str, listing: Listing) -> float:
    # The tab this page came from sent the job, so a page whose heading names it is enough. A
    # company's site often adds to the title ("..., Remote"), hence the subset match.
    if not listing.title:
        return 0.0
    score = fuzz.token_set_ratio(normalize_text(listing.title), normalize_text(title)) / 100
    if listing.company:
        named = fuzz.token_set_ratio(
            normalize_company_name(listing.company), normalize_company_name(company)
        )
        score = min(score, named / 100)
    if score >= FUZZY_MIN:
        return 1.0
    return round(min(score, FUZZY_MAX_CONFIDENCE), 2)


def _sent_since(since: datetime) -> ColumnElement[bool]:
    return exists().where(
        Event.entity_type == EntityType.JOB,
        Event.entity_id == Job.id,
        Event.kind == SENT,
        Event.created_at >= since,
    )


async def _link_apply_page(
    session: AsyncSession, http: httpx.AsyncClient, job: Job, page: str, *, pairing_id: uuid.UUID
) -> None:
    """The company's apply page for the job, to look for its ATS listing by. The next pass looks
    again even for a job it already looked up (see relink_due)."""
    job.apply_url = page
    company = await session.get_one(Company, job.company_id)
    board = await adopt_board(http, company, page)
    record_event(
        session,
        EntityType.JOB,
        job.id,
        APPLY_PAGE_LINKED,
        {"url": page, "board": list(board) if board else None, "pairing_id": str(pairing_id)},
    )
    await session.flush()


async def adopt_board(http: httpx.AsyncClient, company: Company, page: str) -> Found | None:
    """The board a page's address names, kept as the company's once it's known to exist."""
    board = detect_embedded_ats(page)
    if known_ats(company) is None:
        # An address can name a board that's gone or a section that lists nothing; pinned, it
        # would stop the company's real board from ever being looked for.
        probed = await probe_found(http, board) if board is not None else None
        board = keep_board(company, page, probed)
    return board


def keep_board(company: Company, page: str, probed: Board | None) -> Found | None:
    # The board says which one it is; the address may have used another name for it.
    board = (probed.provider, probed.slug) if probed is not None else None
    if board is not None:
        company.ats_provider, company.ats_slug = board
    else:
        # The page may embed the board; discovery starts there, now rather than in a month.
        company.careers_url = company.careers_url or page
        company.ats_checked_at = None
    return board


async def _describe(
    session: AsyncSession, job: Job, text: str | None, extra: dict[str, Any]
) -> bool:
    if not usable_description(text) or job.has_description:
        return False
    assert text is not None
    # set_description reloads the job under a lock, which would drop edits not yet flushed.
    await session.flush()
    try:
        await set_description(
            session, job, text, DescriptionSource.EXTENSION, extra=extra, only_if_missing=True
        )
    except (DescriptionRefused, DescriptionTooShort):
        return False
    return True


async def _holding(session: AsyncSession, job: Job) -> Application | None:
    return await session.scalar(
        select(Application)
        .where(Application.job_id == job.id, holds_job())
        .order_by(Application.created_at.desc(), Application.id)
        .limit(1)
    )


def _request(
    session: AsyncSession,
    job: Job,
    page_url: str,
    apply: ApplyKind | None,
    apply_url: str | None,
    *,
    pairing_id: uuid.UUID,
) -> None:
    payload = {
        "pairing_id": str(pairing_id),
        "page_url": page_url,
        "apply": apply,
        "apply_url": apply_url,
    }
    record_event(session, EntityType.JOB, job.id, SENT, payload)


def relink_due() -> ColumnElement[bool]:
    """An apply page came in for the job since its ATS was last looked for with one."""
    linked, checked = aliased(Event), aliased(Event)
    # Correlated by hand: inside the exists it would otherwise pull in every job.
    last_check = (
        select(func.coalesce(func.max(checked.id), 0))
        .where(
            checked.entity_type == EntityType.JOB,
            checked.entity_id == Job.id,
            checked.kind == APPLY_PAGE_CHECKED,
        )
        .correlate(Job)
        .scalar_subquery()
    )
    return and_(
        Job.ats_job_id.is_(None),
        exists().where(
            linked.entity_type == EntityType.JOB,
            linked.entity_id == Job.id,
            linked.kind == APPLY_PAGE_LINKED,
            linked.id > last_check,
        ),
    )


def rate_limit_retry_due(now: datetime) -> ColumnElement[bool]:
    """A recent job's Workday lookup hit a 429 since it was last retried. Whether Workday is
    accepting requests again is up to the lookup, which has the pacer."""
    limited, retried = aliased(Event), aliased(Event)
    # Correlated by hand: inside the exists it would otherwise pull in every job.
    last_retry = (
        select(func.coalesce(func.max(retried.id), 0))
        .where(
            retried.entity_type == EntityType.JOB,
            retried.entity_id == Job.id,
            retried.kind == ATS_RETRIED,
        )
        .correlate(Job)
        .scalar_subquery()
    )
    return and_(
        Job.ats_job_id.is_(None),
        Job.closed_at.is_(None),
        func.coalesce(Job.posted_at, Job.created_at) >= now - LINK_WINDOW,
        exists().where(
            limited.entity_type == EntityType.JOB,
            limited.entity_id == Job.id,
            limited.kind == ATS_RATE_LIMITED,
            limited.id > last_retry,
        ),
    )


async def pending_requests(session: AsyncSession) -> list[tuple[uuid.UUID, dict[str, Any]]]:
    """Jobs the user sent that are scored and described but have no application since, with
    what the latest send said, oldest first."""
    other = aliased(Event)
    latest = (
        select(func.max(other.id))
        .where(other.entity_type == EntityType.JOB, other.entity_id == Job.id, other.kind == SENT)
        .scalar_subquery()
    )
    answered = exists().where(
        Application.job_id == Job.id,
        Application.practice.is_(False),
        or_(holds_job(), Application.created_at >= Event.created_at),
    )
    rows = await session.execute(
        select(Job.id, Event.payload)
        .join(
            Event,
            and_(
                Event.entity_type == EntityType.JOB, Event.entity_id == Job.id, Event.kind == SENT
            ),
        )
        .where(
            Event.id == latest,
            Job.closed_at.is_(None),
            Job.fit_score.is_not(None),
            Job.fit_provisional.is_(False),
            described(),
            ~answered,
        )
        .order_by(Event.id)
    )
    return [(job_id, payload) for job_id, payload in rows]


async def apply_requested(
    session: AsyncSession, job_id: uuid.UUID, payload: dict[str, Any], *, min_fit_score: float
) -> Application | None:
    """The application the user asked for by sending the job. Unlike one Teky picks itself, the
    fit score, the daily cap and the wait after an earlier application don't hold it back: the
    dashboard's "Create application" doesn't either. Review still comes before anything is sent."""
    job = await session.get_one(Job, job_id, options=[selectinload(Job.sources)])
    application = await create_application(session, job, _channel_for_send(job, payload))
    if application is None:
        return None
    score = job.fit_score or 0.0
    reason = f"sent from the extension, fit score {score:.2f}"
    if score < min_fit_score:
        reason += f" (under your {min_fit_score:.2f} bar, applied anyway since you sent it)"
    await transition_application(
        session, application, ApplicationStatus.MATCHED, reason=reason, actor="ingest"
    )
    return application


def _channel_for_send(job: Job, payload: dict[str, Any]) -> ApplicationChannel:
    """Easy Apply is LinkedIn's own form, left to the user. Any other Apply that led to the
    company's own page is Teky's to fill there, whatever system the page runs on."""
    if payload.get("apply") == ApplyKind.EASY_APPLY:
        return ApplicationChannel.COPILOT
    if (
        payload.get("apply") == ApplyKind.EXTERNAL
        and outside_page(job.apply_url)
        and not fills_in_chrome_only(job.apply_url)
    ):
        return ApplicationChannel.ATS
    return channel_for(job)


# A copilot application nobody has approved yet, which a send can still hand to Teky.
_HANDABLE = frozenset(
    {
        ApplicationStatus.DISCOVERED,
        ApplicationStatus.MATCHED,
        ApplicationStatus.TAILORED,
        ApplicationStatus.PENDING_REVIEW,
    }
)


async def _hand_to_teky(session: AsyncSession, application: Application) -> None:
    """The job was sent again from a listing whose Apply leads to the company's page, so Teky
    fills the form there rather than the user. A resume already tailored is kept; the form is
    filled before it comes back for review."""
    if application.channel is not ApplicationChannel.COPILOT or application.status not in _HANDABLE:
        return
    job = await session.get_one(Job, application.job_id)
    if fills_in_chrome_only(job.apply_url) or await _kept_in_chrome(session, application):
        return
    application.channel = ApplicationChannel.ATS
    record_event(
        session,
        EntityType.APPLICATION,
        application.id,
        "channel_changed",
        {"from": ApplicationChannel.COPILOT, "to": ApplicationChannel.ATS},
    )
    if application.status is ApplicationStatus.PENDING_REVIEW:
        await transition_application(
            session,
            application,
            ApplicationStatus.TAILORED,
            reason="sent again with the company's apply page, so Teky fills the form there",
            actor="ingest",
        )


async def _kept_in_chrome(session: AsyncSession, application: Application) -> bool:
    """Sent to the user's Chrome after Teky's own window was turned away, or already read there
    by the extension: handing it back would reopen the window that couldn't get through."""
    sent = exists().where(
        Event.entity_type == EntityType.APPLICATION,
        Event.entity_id == application.id,
        Event.kind == "sent_to_chrome",
    )
    read = exists().where(
        PreparedForm.application_id == application.id, PreparedForm.adapter == "extension"
    )
    return bool(await session.scalar(select(or_(sent, read))))


async def move_to_ats(session: AsyncSession, job: Job) -> Application | None:
    """Puts the job's copilot application on its ATS listing, found through the apply page the
    user sent, while it's early enough that nothing was tailored for the copilot yet."""
    application = await session.scalar(
        select(Application).where(Application.job_id == job.id, in_flight()).with_for_update()
    )
    if (
        application is None
        or application.channel is not ApplicationChannel.COPILOT
        or application.status not in _MOVABLE
        or fills_in_chrome_only(job.apply_url)
    ):
        return None
    application.channel = ApplicationChannel.ATS
    record_event(
        session,
        EntityType.APPLICATION,
        application.id,
        "channel_changed",
        {"from": ApplicationChannel.COPILOT, "to": ApplicationChannel.ATS},
    )
    return application


async def carry_request(
    session: AsyncSession, duplicate_id: uuid.UUID, keeper_id: uuid.UUID
) -> None:
    """A sent job merged into its twin is still asked for, under the twin's id."""
    payload = await session.scalar(
        select(Event.payload)
        .where(
            Event.entity_type == EntityType.JOB,
            Event.entity_id == duplicate_id,
            Event.kind == SENT,
        )
        .order_by(Event.id.desc())
        .limit(1)
    )
    if payload is not None:
        merged = payload | {"merged_from": str(duplicate_id)}
        record_event(session, EntityType.JOB, keeper_id, SENT, merged)
