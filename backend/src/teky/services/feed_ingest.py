import uuid
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats import known_ats
from teky.ats.discovery import Found, ats_board, probe_found
from teky.config import Settings
from teky.db.models import Company, FeedCursor, JobSourceRecord
from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.feeds import FEEDS, Feed
from teky.llm.base import LLM
from teky.preferences import Preferences
from teky.services.jobs import upsert_job_from_source
from teky.services.listings import keep_board
from teky.services.scoring import INTERN_WORDS, excluded_title
from teky.services.title_triage import triage_titles

log = structlog.get_logger()

UNKNOWN_FEED = "no such feed"
# Enough for a few days of a list's new titles.
MAX_TURNED_DOWN = 2000


@dataclass(frozen=True, slots=True)
class FeedResult:
    name: str
    fetched: int
    triaged: int
    new: int
    error: str | None


async def run_feeds(
    session: AsyncSession,
    http: httpx.AsyncClient,
    llm: LLM,
    settings: Settings,
    prefs: Preferences,
    *,
    now: datetime,
    deadline: float,
) -> list[FeedResult]:
    """Bring in the new jobs from each list the preferences name. Linking each to its company's
    ATS and scoring it happen in the next ingest run, as for an alert's jobs."""
    results: list[FeedResult] = []
    for name in prefs.discovery.feeds:
        feed = FEEDS.get(name)
        if feed is None:
            log.warning("feed.unknown", feed=name)
            results.append(FeedResult(name, 0, 0, 0, error=UNKNOWN_FEED))
            continue
        if monotonic() > deadline:
            break
        try:
            result = await _run(
                session, http, llm, settings, prefs, feed, now=now, deadline=deadline
            )
            await session.commit()
        except Exception as exc:
            # The cursor stays where it was, so the next run reads the same jobs again.
            await session.rollback()
            error = _describe(exc)
            log.warning("feed.failed", feed=name, error=error)
            row = await _cursor(session, name)
            row.failures += 1
            row.error = error
            row.last_run_at = now
            await session.commit()
            result = FeedResult(name, 0, 0, 0, error=error)
        results.append(result)
    return results


async def _run(  # noqa: PLR0917
    session: AsyncSession,
    http: httpx.AsyncClient,
    llm: LLM,
    settings: Settings,
    prefs: Preferences,
    feed: Feed,
    *,
    now: datetime,
    deadline: float,
) -> FeedResult:
    # Nothing stays open in the database while the file downloads or the model answers.
    cursor = dict((await _cursor(session, feed.name)).cursor)
    await session.rollback()
    fetched = await feed.fetch(http, settings, prefs, cursor=cursor, now=now)
    known = set(
        await session.scalars(
            select(JobSourceRecord.external_id).where(
                JobSourceRecord.source == JobSource.AGGREGATOR,
                JobSourceRecord.external_id.in_([p.external_id for p in fetched.postings]),
            )
        )
    )
    await session.rollback()
    turned_down: list[str] = list(cursor.get("turned_down") or [])
    skipped = known | set(turned_down)
    candidates = [
        posting
        for posting in fetched.postings
        if posting.external_id not in skipped
        and not excluded_title(prefs, posting.title, internship=feed.internships)
    ]
    picked = (
        await triage_titles(
            llm,
            prefs,
            [_kind_of_work(p.title) if feed.internships else p.title for p in candidates],
            model=settings.llm_model_fast,
        )
        if candidates
        else set()
    )
    relevant = [posting for n, posting in enumerate(candidates) if n in picked]
    # Remembered so each read, which looks back a few days, doesn't ask about them again.
    turned_down += [p.external_id for n, p in enumerate(candidates) if n not in picked]
    new = 0
    for posting in relevant:
        new += await _take(session, http, feed, posting, deadline=deadline)
    row = await _cursor(session, feed.name)
    row.cursor = fetched.cursor | {"turned_down": turned_down[-MAX_TURNED_DOWN:]}
    row.failures = 0
    row.error = None
    row.last_run_at = now
    log.info("feed.done", feed=feed.name, fetched=len(fetched.postings), new=new)
    return FeedResult(feed.name, len(fetched.postings), len(candidates), new, None)


async def _take(
    session: AsyncSession,
    http: httpx.AsyncClient,
    feed: Feed,
    posting: JobPosting,
    *,
    deadline: float,
) -> bool:
    # One at a time, so a listing that always fails can't hold the rest of the list back.
    try:
        async with session.begin_nested():
            job = await upsert_job_from_source(session, posting)
            company_id = job.company_id
        await session.commit()
    except Exception:
        await session.rollback()
        log.exception("feed.posting_failed", feed=feed.name, external_id=posting.external_id)
        return False
    # Past the deadline, discovery in the ingest run looks for the board by name instead.
    if (board := ats_board(posting.apply_url)) is not None and monotonic() < deadline:
        await _pin_board(session, http, company_id, board, posting.apply_url)
    return True


async def _pin_board(
    session: AsyncSession, http: httpx.AsyncClient, company_id: uuid.UUID, board: Found, page: str
) -> None:
    # Only a link on an ATS gets here, and only its board's API is asked, with no row locked
    # while it answers.
    company = await session.get_one(Company, company_id)
    known = known_ats(company) is not None
    await session.rollback()
    if known:
        return
    probed = await probe_found(http, board)
    company = await session.get_one(
        Company, company_id, with_for_update=True, populate_existing=True
    )
    if known_ats(company) is None:
        keep_board(company, page, probed)
    await session.commit()


def _kind_of_work(title: str) -> str:
    # Triage is asked about the kind of work only; the list already says it's an internship.
    trimmed = " ".join(INTERN_WORDS.sub(" ", title).split())
    return trimmed or title


async def _cursor(session: AsyncSession, name: str) -> FeedCursor:
    row = await session.get(FeedCursor, name)
    if row is None:
        row = FeedCursor(name=name, cursor={}, failures=0)
        session.add(row)
    return row


def _describe(exc: BaseException) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code} from {exc.request.url.host}"
    return (str(exc) or type(exc).__name__)[:500]
