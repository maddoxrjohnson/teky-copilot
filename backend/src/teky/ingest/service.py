from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import IngestedEmail
from teky.domain.jobs import JobPosting
from teky.ingest.fallback import extract_with_llm
from teky.ingest.gmail import (
    PROVIDER,
    GmailAuthError,
    GmailClient,
    Mailbox,
    alert_query,
    load_credentials,
    save_credentials,
)
from teky.ingest.message import MailMessage
from teky.ingest.parsers import AlertParser, parser_for
from teky.ingest.tokens import TokenCipher, mark_expired
from teky.llm.base import LLM, LLMUnavailable
from teky.services.jobs import upsert_job_from_source

log = structlog.get_logger()


@dataclass(slots=True)
class IngestSummary:
    listed: int = 0
    already_seen: int = 0
    unrecognized: int = 0
    failed: int = 0
    jobs: int = 0


async def parse_alert(
    message: MailMessage, parser: AlertParser, *, llm: LLM, settings: Settings
) -> list[JobPosting]:
    postings = parser.parse(message)
    if postings:
        return postings
    # A recognized alert with nothing parsed most likely means the template changed.
    log.warning("ingest.parser_found_nothing", source=parser.SOURCE, gmail_id=message.gmail_id)
    return await extract_with_llm(llm, settings.llm_model_fast, message, parser)


async def ingest_alerts(
    sessionmaker: async_sessionmaker[AsyncSession],
    mailbox: Mailbox,
    *,
    llm: LLM,
    settings: Settings,
) -> IngestSummary:
    summary = IngestSummary()
    ids = await mailbox.list_message_ids(alert_query(settings))
    summary.listed = len(ids)
    async with sessionmaker() as session:
        seen = set(
            await session.scalars(
                select(IngestedEmail.gmail_id).where(IngestedEmail.gmail_id.in_(ids))
            )
        )
    summary.already_seen = len(seen)

    for gmail_id in ids:
        if gmail_id in seen:
            continue
        try:
            message = await mailbox.get_message(gmail_id)
        except Exception:
            # Unrecorded, so the next run fetches it again.
            log.exception("ingest.fetch_failed", gmail_id=gmail_id)
            summary.failed += 1
            continue
        parser = parser_for(message)
        postings: list[JobPosting] = []
        error = None
        if parser is None:
            summary.unrecognized += 1
            error = "not a recognized job alert"
        else:
            try:
                postings = await parse_alert(message, parser, llm=llm, settings=settings)
            except LLMUnavailable:
                # Left unrecorded so the next run retries it once the LLM is reachable again. A
                # refusal or an unusable answer would only repeat, so it's recorded below.
                log.exception("ingest.llm_failed", gmail_id=gmail_id, source=parser.SOURCE)
                summary.failed += 1
                continue
            except Exception as exc:
                log.exception("ingest.parse_failed", gmail_id=gmail_id, source=parser.SOURCE)
                error = f"{type(exc).__name__}: {exc}"

        try:
            async with sessionmaker() as session, session.begin():
                for posting in postings:
                    await upsert_job_from_source(session, posting)
                await _record(session, message, parser, len(postings), error)
        except Exception as exc:
            log.exception("ingest.store_failed", gmail_id=gmail_id)
            error = f"{type(exc).__name__}: {exc}"
            postings = []
            try:
                async with sessionmaker() as session, session.begin():
                    await _record(session, message, parser, 0, error)
            except Exception:
                # Most likely the database itself; the email stays unrecorded and is retried
                # next run, like one that couldn't be fetched.
                log.exception("ingest.record_failed", gmail_id=gmail_id)
                summary.failed += 1
                continue

        if error and parser is not None:
            summary.failed += 1
        summary.jobs += len(postings)
        log.info(
            "ingest.email",
            gmail_id=gmail_id,
            source=parser.SOURCE if parser else None,
            jobs=len(postings),
            error=error,
        )
    return summary


@asynccontextmanager
async def open_gmail(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
) -> AsyncIterator[GmailClient]:
    if settings.demo:
        # Every send and read in Teky goes through here, so this one check keeps a demo
        # from ever touching a real mailbox.
        raise GmailAuthError("demo mode never connects to Gmail")
    cipher = TokenCipher(settings)
    async with sessionmaker() as session:
        credentials = await load_credentials(session, cipher)
    gmail = GmailClient(credentials, read_only=settings.gmail_readonly)
    try:
        yield gmail
    finally:
        if gmail.lapsed:
            async with sessionmaker() as session, session.begin():
                newly = await mark_expired(session, PROVIDER)
            if newly:
                log.warning("gmail.access_lapsed")
        elif gmail.refreshed:
            # google-auth refreshes expired tokens in memory; keeping the new one saves a refresh.
            async with sessionmaker() as session, session.begin():
                await save_credentials(session, cipher, gmail.credentials, consented=False)


async def _record(
    session: AsyncSession,
    message: MailMessage,
    parser: AlertParser | None,
    parsed_count: int,
    error: str | None,
) -> None:
    await session.execute(
        insert(IngestedEmail)
        .values(
            gmail_id=message.gmail_id,
            source=parser.SOURCE if parser else None,
            received_at=message.date,
            parsed_count=parsed_count,
            error=error,
        )
        .on_conflict_do_nothing(index_elements=[IngestedEmail.gmail_id])
    )
