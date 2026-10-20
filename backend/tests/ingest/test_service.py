from collections.abc import Iterator

import pytest
import respx
from google.oauth2.credentials import Credentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.models import IngestedEmail, Job, JobSourceRecord
from teky.domain.enums import JobSource, Workplace
from teky.ingest.fallback import ExtractedJob, ExtractedJobs, extract_with_llm
from teky.ingest.gmail import GmailClient, Pacer
from teky.ingest.message import MailMessage
from teky.ingest.parsers import linkedin
from teky.ingest.service import ingest_alerts
from teky.llm.base import LLMError, LLMUnavailable
from teky.llm.fake import FakeLLM
from tests.gmail_fakes import RawMailService, http_error
from tests.ingest.samples import EMAILS, FakeMailbox, load_email, mail

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def no_http() -> Iterator[None]:
    # Ingest reads alert emails only; any outbound httpx request here would be a bug.
    with respx.mock(assert_all_called=False) as router:
        yield
    assert not router.calls


async def ingested(sessionmaker: async_sessionmaker[AsyncSession]) -> dict[str, IngestedEmail]:
    async with sessionmaker() as session:
        rows = await session.scalars(select(IngestedEmail))
        return {row.gmail_id: row for row in rows}


async def sources(sessionmaker: async_sessionmaker[AsyncSession]) -> list[JobSourceRecord]:
    async with sessionmaker() as session:
        rows = await session.scalars(select(JobSourceRecord).order_by(JobSourceRecord.external_id))
        return list(rows)


async def test_ingests_every_platform_once(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FakeMailbox(
        *(load_email(name) for name in ("linkedin", "indeed", "handshake", "hiringcafe")),
        mail("news@example.com", "Weekly digest"),
    )
    llm = FakeLLM()

    summary = await ingest_alerts(committed, mailbox, llm=llm, settings=settings)

    assert (summary.listed, summary.jobs, summary.unrecognized, summary.failed) == (5, 10, 1, 0)
    assert mailbox.queries == ["label:teky-alerts newer_than:14d"]
    assert llm.calls == []
    rows = await ingested(committed)
    assert {gid: (r.source, r.parsed_count) for gid, r in rows.items()} == {
        "linkedin": (JobSource.LINKEDIN, 3),
        "indeed": (JobSource.INDEED, 3),
        "handshake": (JobSource.HANDSHAKE, 2),
        "hiringcafe": (JobSource.HIRINGCAFE, 2),
        "m1": (None, 0),
    }
    assert rows["m1"].error == "not a recognized job alert"
    assert rows["linkedin"].received_at is not None

    async with committed() as session:
        job = await session.scalar(
            select(Job)
            .join(JobSourceRecord)
            .where(JobSourceRecord.external_id == "4012345678")
            .options(selectinload(Job.company))
        )
    assert job is not None
    assert (job.title, job.company.name, job.workplace) == (
        "Senior Backend Engineer",
        "Northwind Robotics",
        Workplace.HYBRID,
    )
    assert job.apply_url == "https://www.linkedin.com/jobs/view/4012345678/"

    again = await ingest_alerts(committed, mailbox, llm=llm, settings=settings)
    assert (again.already_seen, again.jobs) == (5, 0)
    assert len(mailbox.fetched) == 5


async def test_alert_the_parser_cant_read_goes_to_the_llm(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    llm = FakeLLM(
        {
            "ExtractedJobs": [
                ExtractedJobs(
                    jobs=[
                        ExtractedJob(
                            title="Staff Data Engineer",
                            company="Tailspin Toys",
                            location="Remote",
                            salary="$190K/yr",
                            url="https://lnkd.in/gH7xQ2pA",
                        ),
                        ExtractedJob(
                            title="Site Reliability Engineer",
                            company="Wingtip Analytics",
                            location="Chicago, IL",
                            workplace=Workplace.ONSITE,
                            url="https://www.linkedin.com/jobs/view/4999999999/",
                        ),
                    ]
                )
            ]
        }
    )
    message = load_email("linkedin_redesign", gmail_id="g-redesign")

    summary = await ingest_alerts(committed, FakeMailbox(message), llm=llm, settings=settings)

    assert summary.jobs == 2
    (call,) = llm.calls
    assert call.model == settings.llm_model_fast
    # Short links can't be read without following them, so they aren't offered.
    assert "lnkd.in" not in call.messages[0]["content"]
    records = await sources(committed)
    assert {r.source for r in records} == {JobSource.LINKEDIN}
    assert all(r.raw["confidence"] == "low" for r in records)
    # The second url isn't in the email, so it can't be trusted as the job's link.
    assert all(r.url == "https://mail.google.com/mail/u/0/#all/g-redesign" for r in records)
    assert all(r.external_id.startswith("llm-") for r in records)
    assert (await ingested(committed))["g-redesign"].parsed_count == 2


async def test_the_llm_only_sees_canonical_job_links(settings: Settings) -> None:
    tracked = "https://www.linkedin.com/comm/jobs/view/4012345678/?otpToken=s3cr3t&midToken=x"
    message = mail(
        "jobalerts-noreply@linkedin.com",
        "New jobs",
        f'<p>Data Engineer at Acme</p><a href="{tracked}">View</a>'
        '<a href="https://www.linkedin.com/comm/feed/">Home</a>',
    )
    canonical = "https://www.linkedin.com/jobs/view/4012345678/"
    llm = FakeLLM(
        {
            "ExtractedJobs": [
                ExtractedJobs(
                    jobs=[ExtractedJob(title="Data Engineer", company="Acme", url=canonical)]
                )
            ]
        }
    )

    (posting,) = await extract_with_llm(llm, settings.llm_model_fast, message, linkedin)

    prompt = llm.calls[0].messages[0]["content"]
    assert canonical in prompt
    assert "otpToken" not in prompt
    assert "/feed/" not in prompt
    assert (posting.external_id, posting.url) == ("4012345678", canonical)


async def test_llm_outage_leaves_the_email_for_the_next_run(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    llm = FakeLLM({"ExtractedJobs": [LLMUnavailable("overloaded")]})
    mailbox = FakeMailbox(load_email("linkedin_redesign"))

    summary = await ingest_alerts(committed, mailbox, llm=llm, settings=settings)

    assert (summary.failed, summary.jobs) == (1, 0)
    assert await ingested(committed) == {}


async def test_an_answer_the_llm_cant_give_is_recorded_not_retried(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    llm = FakeLLM({"ExtractedJobs": [LLMError("ExtractedJobs output hit max_tokens=4096")]})
    mailbox = FakeMailbox(load_email("linkedin_redesign"))

    summary = await ingest_alerts(committed, mailbox, llm=llm, settings=settings)

    assert (summary.failed, summary.jobs) == (1, 0)
    row = (await ingested(committed))["linkedin_redesign"]
    assert row.error == "LLMError: ExtractedJobs output hit max_tokens=4096"


async def test_a_broken_alert_is_recorded_with_its_error(
    committed: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(message: MailMessage) -> list[object]:
        raise ValueError("template changed")

    monkeypatch.setattr("teky.ingest.parsers.indeed.parse", explode)
    mailbox = FakeMailbox(load_email("indeed"), load_email("hiringcafe"))

    summary = await ingest_alerts(committed, mailbox, llm=FakeLLM(), settings=settings)

    assert (summary.failed, summary.jobs) == (1, 2)
    rows = await ingested(committed)
    assert rows["indeed"].error == "ValueError: template changed"
    assert rows["hiringcafe"].error is None


async def test_an_email_that_wont_download_is_left_for_the_next_run(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    class FlakyMailbox(FakeMailbox):
        async def get_message(self, message_id: str) -> MailMessage:
            if message_id == "indeed":
                raise TimeoutError("gmail timed out")
            return await super().get_message(message_id)

    mailbox = FlakyMailbox(load_email("indeed"), load_email("hiringcafe"))

    summary = await ingest_alerts(committed, mailbox, llm=FakeLLM(), settings=settings)

    assert (summary.failed, summary.jobs) == (1, 2)
    assert set(await ingested(committed)) == {"hiringcafe"}


async def test_a_first_run_rides_out_gmail_rate_limits(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    names = ("linkedin", "linkedin_saved", "indeed_match", "handshake", "hiringcafe")
    raw = {name: (EMAILS / f"{name}.synthetic.eml").read_bytes() for name in names}
    burst = [http_error(403, "rateLimitExceeded"), http_error(429, "rateLimitExceeded")]
    service = RawMailService(raw, failures=burst * 2)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    gmail = GmailClient(
        Credentials(token="t"),  # type: ignore[no-untyped-call]
        service=service,
        pacer=Pacer(rate=1e9, burst=1e9),
        sleep=sleep,
    )

    summary = await ingest_alerts(committed, gmail, llm=FakeLLM(), settings=settings)

    assert (summary.listed, summary.failed, summary.unrecognized) == (5, 0, 0)
    assert summary.jobs == 3 + 3 + 1 + 2 + 2
    assert len(waits) == 4
    assert set(await ingested(committed)) == set(names)


async def test_seen_emails_are_skipped_before_their_bodies_are_fetched(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    async with committed() as session, session.begin():
        session.add(IngestedEmail(gmail_id="indeed", source=JobSource.INDEED, parsed_count=3))
    mailbox = FakeMailbox(load_email("indeed"), load_email("indeed_match"))

    summary = await ingest_alerts(committed, mailbox, llm=FakeLLM(), settings=settings)

    assert mailbox.fetched == ["indeed_match"]
    assert (summary.listed, summary.already_seen, summary.jobs) == (2, 1, 1)
