import asyncio
import base64
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import yaml
from asgi_lifespan import LifespanManager
from pydantic import BaseModel, SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.api.app import create_app
from teky.api.routes import copilot as copilot_routes
from teky.api.schemas.copilot import PageField
from teky.apply.adapters.base import CAPTCHA_AFTER_SUBMIT
from teky.apply.answers import DraftAnswer, DraftAnswers
from teky.apply.form import FormField
from teky.apply.sheet import Answer, AnswerSheet
from teky.config import REPO_ROOT, Settings
from teky.db.models import (
    Application,
    Company,
    Contact,
    CopilotPairing,
    Job,
    Notification,
    OutreachDraft,
    PreparedForm,
    ResumeVersion,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    DescriptionSource,
    EntityType,
    JobSource,
    NotificationKind,
    OutreachChannel,
    ReviewStatus,
    Workplace,
)
from teky.domain.outreach import OutreachStatus
from teky.ingest.gmail import PROVIDER
from teky.ingest.tokens import TokenCipher, mark_expired, save_token
from teky.llm.base import LLMUnavailable, Message
from teky.llm.fake import FakeLLM
from teky.preferences import load_preferences
from teky.services.applying import (
    SubmitOutcome,
    due_for_submit,
    get_prepared,
    submit_application,
    submitting,
)
from teky.services.copilot import OnFile, _approved_sheet, connection_code, valid_version
from teky.services.events import record_event
from teky.services.jobs import upsert_company, upsert_job_from_source
from teky.services.workflow import resolve_review, transition_application
from tests.api.test_watchlist import mock_greenhouse_board
from tests.clients import client_with
from tests.factories import DESCRIPTION, events_for, make_application, posting, reviews_for
from tests.fakes import FakeQueue
from tests.resume.canned import FIXTURES, MASTER

pytestmark = pytest.mark.db

EXTENSION = "chrome-extension://" + "a" * 32
LINKEDIN_ID = "4012345678"


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path) -> Settings:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"name": "Teky Copilot", "version": "0.3.0"}))
    return settings.model_copy(
        update={
            "profile_path": FIXTURES / "profile.yaml",
            "resume_path": MASTER,
            "copilot_manifest_path": manifest,
        }
    )


@pytest.fixture
async def token(client: httpx.AsyncClient) -> str:
    resp = await client.post("/api/copilot/pairings", json={"label": "laptop"})
    assert resp.status_code == 201
    value: str = resp.json()["token"]
    return value


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def board_job(
    db: AsyncSession,
    source: JobSource = JobSource.LINKEDIN,
    external_id: str = LINKEDIN_ID,
    url: str = f"https://www.linkedin.com/jobs/view/{LINKEDIN_ID}/",
    *,
    title: str = "Platform Engineer",
    company: str = "Lumen Freight",
) -> Job:
    return await upsert_job_from_source(
        db,
        posting(
            company_name=company,
            title=title,
            location="Columbus, OH",
            apply_url=url,
            source=source,
            external_id=external_id,
            url=url,
            description="Build the platform.",
        ),
    )


async def approved(
    db: AsyncSession, tmp_path: Path, job: Job | None = None, *, pdf: bool = True
) -> Application:
    """A copilot application taken through tailoring and an approved review, as in real use."""
    job = job or await board_job(db)
    app = await make_application(
        db, job, ApplicationStatus.TAILORED, channel=ApplicationChannel.COPILOT
    )
    if pdf:
        path = tmp_path / f"{app.id}.pdf"
        path.write_bytes(b"%PDF-1.7 tailored")
        version = await db.get_one(ResumeVersion, app.resume_version_id)
        version.pdf_path = str(path)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
    [item] = await reviews_for(db, app.id, ReviewStatus.PENDING)
    await resolve_review(db, item, ReviewStatus.APPROVED)
    return app


async def linkedin_draft(
    db: AsyncSession,
    body: str = "Hi Sam, I applied to the platform role and would love to connect.",
    status: OutreachStatus = OutreachStatus.APPROVED,
    channel: OutreachChannel = OutreachChannel.LINKEDIN,
) -> OutreachDraft:
    company = await upsert_company(db, "Lumen Freight")
    contact = await db.scalar(select(Contact).where(Contact.company_id == company.id))
    if contact is None:
        contact = Contact(
            company_id=company.id,
            full_name="Sam Ortiz",
            title="Engineering Manager",
            linkedin_url="https://www.linkedin.com/in/sam-ortiz-example",
            source="manual",
            confidence=0.9,
        )
        db.add(contact)
        await db.flush()
    draft = OutreachDraft(contact_id=contact.id, channel=channel, status=status, body=body)
    db.add(draft)
    await db.flush()
    return draft


async def event_kinds(db: AsyncSession, entity_id: uuid.UUID) -> list[str]:
    return [e.kind for e in await events_for(db, entity_id)]


def decode_code(code: str) -> dict[str, Any]:
    decoded: dict[str, Any] = json.loads(base64.urlsafe_b64decode(code + "=" * (-len(code) % 4)))
    return decoded


class TestConnectionCode:
    @pytest.fixture
    def api_settings(self, settings: Settings) -> Settings:
        return settings.model_copy(
            update={
                "profile_path": FIXTURES / "profile.yaml",
                "resume_path": MASTER,
                "public_url": "https://teky.example.com/some/path/",
                "access_client_id": "id.access",
                "access_client_secret": SecretStr("not a real secret"),
            }
        )

    async def test_the_code_carries_the_address_token_and_access_keys(
        self, client: httpx.AsyncClient
    ) -> None:
        created = (await client.post("/api/copilot/pairings", json={"label": "laptop"})).json()

        code = created["connection_code"]
        assert "=" not in code
        assert decode_code(code) == {
            "v": 1,
            "url": "https://teky.example.com",
            "token": created["token"],
            "access_id": "id.access",
            "access_secret": "not a real secret",
        }
        me = await client.get("/api/copilot/me", headers=auth(decode_code(code)["token"]))
        assert me.status_code == 200

    @pytest.mark.parametrize(
        "update",
        [
            {},
            {"access_client_id": "id.access"},
            {"access_client_secret": SecretStr("not a real secret")},
            {"access_client_id": "", "access_client_secret": SecretStr("")},
        ],
    )
    def test_access_keys_go_in_only_when_both_are_set(
        self, settings: Settings, update: dict[str, Any]
    ) -> None:
        ours = settings.model_copy(update={"public_url": "http://localhost:8000", **update})
        assert decode_code(connection_code(ours, "tok")) == {
            "v": 1,
            "url": "http://localhost:8000",
            "token": "tok",
        }


class TestPairing:
    async def test_a_pairing_token_is_shown_once_and_stored_hashed(
        self, client: httpx.AsyncClient, token: str
    ) -> None:
        listed = await client.get("/api/copilot/pairings")

        assert listed.status_code == 200
        [pairing] = listed.json()
        assert pairing["label"] == "laptop"
        assert "token" not in pairing
        assert token not in listed.text
        me = await client.get("/api/copilot/me", headers=auth(token))
        assert me.status_code == 200
        assert me.json() == {
            "ok": True,
            "pairing_id": pairing["id"],
            "gmail": {
                "connected": False,
                "expired": False,
                "expires_soon": False,
                "connect_url": "http://localhost:8000/api/gmail/connect",
            },
            "latest_version": "0.3.0",
            "download_url": "http://localhost:3000/teky-copilot.zip",
        }
        assert (await client.get("/api/copilot/pairings")).json()[0]["last_used_at"] is not None

    async def test_the_extension_reports_its_version_on_the_pairing(
        self, client: httpx.AsyncClient, token: str
    ) -> None:
        [pairing] = (await client.get("/api/copilot/pairings")).json()
        assert pairing["extension_version"] is None

        versioned = {**auth(token), "X-Teky-Copilot-Version": "0.2.0"}
        assert (await client.get("/api/copilot/me", headers=versioned)).status_code == 200
        [pairing] = (await client.get("/api/copilot/pairings")).json()
        assert pairing["extension_version"] == "0.2.0"

        await client.get("/api/copilot/me", headers=auth(token))
        [pairing] = (await client.get("/api/copilot/pairings")).json()
        assert pairing["extension_version"] == "0.2.0"

    @pytest.mark.parametrize("version", ["", "latest", "1.x", "1..2", "1." + "1" * 40, "<b>1</b>"])
    async def test_a_malformed_version_header_is_ignored(
        self, client: httpx.AsyncClient, token: str, version: str
    ) -> None:
        headers = {**auth(token), "X-Teky-Copilot-Version": version}
        assert (await client.get("/api/copilot/me", headers=headers)).status_code == 200
        [pairing] = (await client.get("/api/copilot/pairings")).json()
        assert pairing["extension_version"] is None

    def test_a_version_is_ascii_digits_only(self) -> None:
        assert valid_version("0.10.2") == "0.10.2"
        # Arabic-Indic two, which \d would take.
        assert valid_version("1.\u0662") is None

    @pytest.mark.parametrize("manifest", [None, "not json", '{"version": 2}', '{"version": "x"}'])
    async def test_no_latest_version_without_a_readable_manifest(
        self, api_settings: Settings, db: AsyncSession, tmp_path: Path, manifest: str | None
    ) -> None:
        path = tmp_path / "missing" / "manifest.json"
        if manifest is not None:
            path.parent.mkdir()
            path.write_text(manifest)
        ours = api_settings.model_copy(update={"copilot_manifest_path": path})
        me = await copilot_routes.me(db, ours, CopilotPairing(id=uuid.uuid4()))
        assert me.latest_version is None
        assert me.download_url == "http://localhost:3000/teky-copilot.zip"

    async def test_the_dashboard_gets_the_latest_version(
        self, client: httpx.AsyncClient, token: str
    ) -> None:
        resp = await client.get("/api/copilot/extension")
        assert resp.status_code == 200
        assert resp.json() == {
            "latest_version": "0.3.0",
            "download_url": "http://localhost:3000/teky-copilot.zip",
        }
        # A dashboard route: the extension's own origin can't call it.
        theirs = await client.get("/api/copilot/extension", headers={"Origin": EXTENSION})
        assert theirs.status_code == 403

    async def test_me_says_when_gmail_needs_reconnecting(
        self, client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings, token: str
    ) -> None:
        keyed = api_settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
        await save_token(db, TokenCipher(keyed), PROVIDER, '{"token": "t"}', ["a"])
        await mark_expired(db, PROVIDER)

        gmail = (await client.get("/api/copilot/me", headers=auth(token))).json()["gmail"]

        assert gmail["connected"] is True
        assert gmail["expired"] is True
        assert gmail["expires_soon"] is False
        assert gmail["connect_url"].endswith("/api/gmail/connect")

    async def test_me_offers_no_gmail_link_in_the_demo(
        self, api_settings: Settings, db: AsyncSession
    ) -> None:
        demo = api_settings.model_copy(update={"demo": True})
        me = await copilot_routes.me(db, demo, CopilotPairing(id=uuid.uuid4()))
        assert me.gmail.connect_url is None

    async def test_the_token_response_is_never_cached(self, client: httpx.AsyncClient) -> None:
        resp = await client.post("/api/copilot/pairings", json={"label": "laptop"})

        assert resp.status_code == 201
        assert resp.headers["cache-control"] == "no-store"

    async def test_last_used_is_written_at_most_once_a_minute(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        assert (await client.get("/api/copilot/me", headers=auth(token))).status_code == 200
        pairing = await db.scalar(select(CopilotPairing))
        assert pairing is not None
        first = pairing.last_used_at
        assert first is not None

        assert (await client.get("/api/copilot/me", headers=auth(token))).status_code == 200
        await db.refresh(pairing)
        assert pairing.last_used_at == first

        pairing.last_used_at = first - timedelta(minutes=2)
        await db.flush()
        assert (await client.get("/api/copilot/me", headers=auth(token))).status_code == 200
        await db.refresh(pairing)
        assert pairing.last_used_at is not None
        assert pairing.last_used_at >= first

    async def test_a_revoked_token_stops_working(
        self, client: httpx.AsyncClient, token: str
    ) -> None:
        [pairing] = (await client.get("/api/copilot/pairings")).json()

        assert (await client.delete(f"/api/copilot/pairings/{pairing['id']}")).status_code == 204
        assert (await client.delete(f"/api/copilot/pairings/{pairing['id']}")).status_code == 204

        resp = await client.get("/api/copilot/me", headers=auth(token))
        assert resp.status_code == 401
        assert (await client.get("/api/copilot/pairings")).json()[0]["revoked_at"] is not None

    async def test_revoking_an_unknown_pairing_is_a_404(self, client: httpx.AsyncClient) -> None:
        assert (await client.delete(f"/api/copilot/pairings/{uuid.uuid4()}")).status_code == 404

    @pytest.mark.parametrize(
        "headers",
        [{}, {"Authorization": "Bearer not-a-token"}, {"Authorization": "Basic dXNlcjpwdw=="}],
    )
    async def test_the_extension_endpoints_need_a_valid_token(
        self, client: httpx.AsyncClient, headers: dict[str, str]
    ) -> None:
        for path in ("/api/copilot/me", "/api/copilot/queue", "/api/copilot/outreach/linkedin"):
            resp = await client.get(path, headers=headers)
            assert resp.status_code == 401, path
            assert resp.json()["code"] == "unauthorized"
            assert resp.headers["www-authenticate"] == "Bearer"


async def test_the_queue_holds_only_approved_copilot_applications(
    client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
) -> None:
    app = await approved(db, tmp_path)
    await make_application(db, status=ApplicationStatus.APPROVED)
    await make_application(
        db, status=ApplicationStatus.PENDING_REVIEW, channel=ApplicationChannel.COPILOT
    )

    resp = await client.get("/api/copilot/queue", headers=auth(token))

    assert resp.status_code == 200
    [item] = resp.json()
    assert item["application_id"] == str(app.id)
    assert item["job"] == {
        "title": "Platform Engineer",
        "company": "Lumen Freight",
        "location": "Columbus, OH",
        "url": f"https://www.linkedin.com/jobs/view/{LINKEDIN_ID}/",
        "platform": "linkedin",
    }
    assert item["resume_pdf_url"] == f"/api/copilot/applications/{app.id}/resume.pdf"
    [review] = await reviews_for(db, app.id, ReviewStatus.APPROVED)
    assert review.resolved_at is not None
    assert datetime.fromisoformat(item["approved_at"]) == review.resolved_at


def canonical(source: JobSource, external_id: str) -> str:
    return {
        JobSource.LINKEDIN: f"https://www.linkedin.com/jobs/view/{external_id}/",
        JobSource.HANDSHAKE: f"https://app.joinhandshake.com/jobs/{external_id}",
        JobSource.INDEED: f"https://www.indeed.com/viewjob?jk={external_id}",
    }[source]


class TestSendingAJob:
    """The popup's "Send this job to Teky": the description off the listing the user has open."""

    async def waiting(self, db: AsyncSession, **kwargs: Any) -> Job:
        job = await board_job(db, **kwargs)
        job.fit_score, job.fit_provisional = 0.8, True
        await db.flush()
        return job

    @pytest.mark.parametrize(
        ("source", "external_id", "url", "page"),
        [
            (
                JobSource.LINKEDIN,
                LINKEDIN_ID,
                canonical(JobSource.LINKEDIN, LINKEDIN_ID),
                f"https://www.linkedin.com/jobs/search/?currentJobId={LINKEDIN_ID}",
            ),
            (
                JobSource.HIRINGCAFE,
                "Ab12Cd34Ef",
                "https://hiring.cafe/viewjob/Ab12Cd34Ef",
                "https://hiring.cafe/viewjob/Ab12Cd34Ef?ref=alert",
            ),
        ],
    )
    async def test_the_listing_matches_its_job_by_the_id_in_its_url(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        source: JobSource,
        external_id: str,
        url: str,
        page: str,
    ) -> None:
        job = await self.waiting(db, source=source, external_id=external_id, url=url)
        decoy = "https://www.linkedin.com/jobs/view/4099999999/"
        await self.waiting(db, external_id="4099999999", url=decoy, title="QA Engineer")

        resp = await client.post(
            "/api/copilot/jobs/match",
            headers=auth(token),
            json={"url": page, "title": "Something Else", "company": "Nobody"},
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "job_id": str(job.id),
            "title": "Platform Engineer",
            "company": "Lumen Freight",
            "fit_score": 0.8,
            "confidence": 1.0,
        }

    async def test_without_an_id_a_close_title_and_company_match(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        job = await self.waiting(db)

        resp = await client.post(
            "/api/copilot/jobs/match",
            headers=auth(token),
            json={
                "url": "http://localhost:8301/job.html",
                "title": "Platform engineer",
                "company": "Lumen Freight Inc",
            },
        )

        assert resp.status_code == 200
        assert resp.json()["job_id"] == str(job.id)
        assert resp.json()["confidence"] < 1.0

    async def test_jobs_with_a_description_or_an_application_are_not_offered(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        described = await self.waiting(db)
        described.description = DESCRIPTION
        applied = await self.waiting(db, external_id="4099999999", title="Data Engineer")
        await make_application(db, applied)

        for page in (
            canonical(JobSource.LINKEDIN, LINKEDIN_ID),
            canonical(JobSource.LINKEDIN, "4099999999"),
        ):
            resp = await client.post(
                "/api/copilot/jobs/match", headers=auth(token), json={"url": page}
            )
            assert resp.status_code == 404

    async def test_the_description_is_stored_and_the_job_rescored(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, queue: FakeQueue
    ) -> None:
        job = await self.waiting(db)
        page = canonical(JobSource.LINKEDIN, LINKEDIN_ID)

        resp = await client.put(
            f"/api/copilot/jobs/{job.id}/description",
            headers=auth(token),
            json={"text": DESCRIPTION, "page_url": page},
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "job_id": str(job.id),
            "chars": len(DESCRIPTION),
            "rescore_queued": True,
        }
        await db.refresh(job)
        assert (job.description, job.description_source) == (
            DESCRIPTION,
            DescriptionSource.EXTENSION,
        )
        assert queue.jobs == {f"rescore:{job.id}": ("rescore_job", (str(job.id),))}
        [event] = [e for e in await events_for(db, job.id) if e.kind == "description_added"]
        pairing = await db.scalar(select(CopilotPairing.id))
        assert event.payload == {
            "source": "extension",
            "chars": len(DESCRIPTION),
            "replaced": "alert",
            "pairing_id": str(pairing),
            "page_url": page,
        }

    async def test_it_only_fills_a_gap(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, queue: FakeQueue
    ) -> None:
        job = await self.waiting(db)
        job.description = DESCRIPTION
        body = {"text": DESCRIPTION.upper(), "page_url": "https://www.linkedin.com/jobs/"}

        resp = await client.put(
            f"/api/copilot/jobs/{job.id}/description", headers=auth(token), json=body
        )
        assert resp.status_code == 409
        short = await client.put(
            f"/api/copilot/jobs/{job.id}/description",
            headers=auth(token),
            json={"text": "Apply now", "page_url": "https://www.linkedin.com/jobs/"},
        )
        assert short.status_code == 422
        assert queue.jobs == {}

    async def test_it_needs_the_pairing_token(
        self, client: httpx.AsyncClient, db: AsyncSession
    ) -> None:
        job = await self.waiting(db)
        body = {"text": DESCRIPTION, "page_url": "https://www.linkedin.com/jobs/"}
        assert (
            await client.put(f"/api/copilot/jobs/{job.id}/description", json=body)
        ).status_code == 401
        match = await client.post("/api/copilot/jobs/match", json={"url": body["page_url"]})
        assert match.status_code == 401


NEW_ID = "4055555555"
NEW_LISTING = f"https://www.linkedin.com/jobs/view/{NEW_ID}/"


def sent_page(**overrides: Any) -> dict[str, Any]:
    """What the popup sends from a LinkedIn listing the user has open."""
    return {
        "url": f"https://www.linkedin.com/jobs/search/?currentJobId={NEW_ID}",
        "title": "Backend Engineer, New Grad",
        "company": "Quillon Labs",
        "location": "Columbus, OH (Hybrid)",
        "text": DESCRIPTION,
        "apply": {"kind": "easy_apply", "url": None},
    } | overrides


async def requests_for(db: AsyncSession, job_id: uuid.UUID) -> list[dict[str, Any]]:
    return [e.payload for e in await events_for(db, job_id) if e.kind == "sent_from_extension"]


class TestSendingAJobTekyLacks:
    """ "Send this job to Teky" on a listing, whether or not Teky had the job."""

    async def test_an_unknown_listing_becomes_a_job_asked_for(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, queue: FakeQueue
    ) -> None:
        resp = await client.post("/api/copilot/jobs", headers=auth(token), json=sent_page())

        assert resp.status_code == 200
        body = resp.json()
        job = await db.get_one(Job, uuid.UUID(body["job_id"]), options=[selectinload(Job.sources)])
        assert body == {
            "outcome": "sent",
            "job_id": str(job.id),
            "title": "Backend Engineer, New Grad",
            "company": "Quillon Labs",
            "fit_score": None,
            "confidence": 1.0,
            "created": True,
            "description_saved": True,
            "has_description": True,
            "ats_linked": False,
            "application_id": None,
            "application_status": None,
            "rescore_queued": True,
        }
        assert (job.location, job.workplace) == ("Columbus, OH", Workplace.HYBRID)
        assert (job.description, job.description_source) == (
            DESCRIPTION,
            DescriptionSource.EXTENSION,
        )
        # Keyed by its LinkedIn id, the way the alert for it would have been.
        [source] = job.sources
        assert (source.source, source.external_id, source.url) == (
            JobSource.LINKEDIN,
            NEW_ID,
            NEW_LISTING,
        )
        assert job.apply_url == NEW_LISTING
        pairing = await db.scalar(select(CopilotPairing.id))
        assert await requests_for(db, job.id) == [
            {
                "pairing_id": str(pairing),
                "page_url": sent_page()["url"],
                "apply": "easy_apply",
                "apply_url": None,
            }
        ]
        assert queue.jobs == {f"rescore:{job.id}": ("rescore_job", (str(job.id),))}

    async def test_a_newer_read_renames_a_job_only_a_listing_page_named(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        misread = sent_page(title="Good Match, Continue to Make it Unmissable.")
        first = await client.post("/api/copilot/jobs", headers=auth(token), json=misread)
        again = await client.post("/api/copilot/jobs", headers=auth(token), json=sent_page())
        assert again.json()["job_id"] == first.json()["job_id"]
        assert again.json()["title"] == "Backend Engineer, New Grad"

    async def test_an_alerts_title_stands_whatever_the_page_reads(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        listing = f"https://www.linkedin.com/jobs/view/{LINKEDIN_ID}/"
        job = await upsert_job_from_source(
            db,
            posting(
                company_name="Lumen Freight",
                title="Platform Engineer",
                apply_url=listing,
                source=JobSource.LINKEDIN,
                external_id=LINKEDIN_ID,
                url=listing,
                description=DESCRIPTION,
                raw={"gmail_id": "alert-1", "subject": "New jobs", "confidence": "high"},
            ),
        )
        await db.commit()
        resp = await client.post(
            "/api/copilot/jobs",
            headers=auth(token),
            json=sent_page(url=listing, title="Something Else", company="Lumen Freight"),
        )
        assert resp.json()["job_id"] == str(job.id)
        assert resp.json()["title"] == "Platform Engineer"

    @pytest.mark.parametrize("misread", ["$100.8K/yr - $151.2K/yr", "Full-time"])
    async def test_a_pay_line_or_label_read_as_the_title_is_never_kept(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, misread: str
    ) -> None:
        resp = await client.post(
            "/api/copilot/jobs", headers=auth(token), json=sent_page(title=misread)
        )
        assert resp.status_code == 422
        assert "title and company" in resp.text

        # A job an earlier extension saved under one takes the title the next send reads.
        first = await client.post("/api/copilot/jobs", headers=auth(token), json=sent_page())
        job = await db.get_one(Job, uuid.UUID(first.json()["job_id"]))
        job.title = misread
        await db.commit()
        again = await client.post("/api/copilot/jobs", headers=auth(token), json=sent_page())
        assert again.json()["title"] == "Backend Engineer, New Grad"

    async def test_a_job_from_an_alert_is_found_by_its_listing_id(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        alert = await board_job(db, external_id=NEW_ID, url=NEW_LISTING, title="Backend Eng")
        alert.fit_score, alert.fit_provisional = 0.4, True
        await db.flush()

        resp = await client.post("/api/copilot/jobs", headers=auth(token), json=sent_page())

        assert resp.status_code == 200
        assert resp.json()["job_id"] == str(alert.id)
        assert (resp.json()["created"], resp.json()["description_saved"]) == (False, True)
        assert await db.scalar(select(func.count()).select_from(Job)) == 1
        await db.refresh(alert)
        # The alert's title stays; the page only fills what it left out.
        assert (alert.title, alert.description) == ("Backend Eng", DESCRIPTION)
        assert alert.fit_provisional
        assert len(await requests_for(db, alert.id)) == 1

    async def test_a_job_known_from_its_ats_is_found_by_company_title_and_place(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        ats = await upsert_job_from_source(
            db,
            posting(
                company_name="Quillon Labs, Inc.",
                title="Backend Engineer, New Grad",
                location="Columbus, OH",
                ats_provider=AtsProvider.GREENHOUSE,
                ats_job_id="1",
                description=DESCRIPTION.upper(),
            ),
        )

        resp = await client.post("/api/copilot/jobs", headers=auth(token), json=sent_page())

        assert resp.status_code == 200
        body = resp.json()
        assert (body["job_id"], body["created"], body["ats_linked"]) == (str(ats.id), False, True)
        # The ATS's own text beats the page's.
        assert body["description_saved"] is False
        await db.refresh(ats)
        assert ats.description == DESCRIPTION.upper()
        assert len(await requests_for(db, ats.id)) == 1

    async def test_an_external_apply_link_on_the_page_points_teky_at_the_ats(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, respx_mock: respx.MockRouter
    ) -> None:
        mock_greenhouse_board(respx_mock, "quillon", "Quillon")
        board = "https://job-boards.greenhouse.io/quillon/jobs/4400?gh_src=linkedin"
        apply = {"kind": "external", "url": board}

        resp = await client.post(
            "/api/copilot/jobs", headers=auth(token), json=sent_page(apply=apply)
        )

        assert resp.status_code == 200
        job = await db.get_one(Job, uuid.UUID(resp.json()["job_id"]))
        company = await db.get_one(Company, job.company_id)
        assert job.apply_url == board
        assert (company.ats_provider, company.ats_slug) == (AtsProvider.GREENHOUSE, "quillon")
        [request] = await requests_for(db, job.id)
        assert (request["apply"], request["apply_url"]) == ("external", board)

    async def test_an_oracle_apply_link_with_the_sites_name_is_pinned_under_its_number(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, respx_mock: respx.MockRouter
    ) -> None:
        pod = "https://abcd.fa.us2.oraclecloud.com"
        site = f"{pod}/hcmUI/CandidateExperience/en/sites/careers"
        respx_mock.get(f"{pod}/robots.txt").respond(404)
        respx_mock.get(site).respond(
            200, html=f'<base href="/" data-apibaseurl="{pod}:443" data-sitenumber="CX_1">'
        )
        apply = {"kind": "external", "url": f"{site}/job/4400"}

        resp = await client.post(
            "/api/copilot/jobs", headers=auth(token), json=sent_page(apply=apply)
        )

        assert resp.status_code == 200
        job = await db.get_one(Job, uuid.UUID(resp.json()["job_id"]))
        company = await db.get_one(Company, job.company_id)
        assert (company.ats_provider, company.ats_slug) == (
            AtsProvider.ORACLE,
            "abcd.fa.us2.oraclecloud.com|CX_1",
        )

    @pytest.mark.parametrize(
        ("status", "apply", "moved"),
        [
            (ApplicationStatus.PENDING_REVIEW, "external", True),
            (ApplicationStatus.MATCHED, "external", True),
            (ApplicationStatus.PENDING_REVIEW, "easy_apply", False),
            (ApplicationStatus.APPROVED, "external", False),
        ],
    )
    async def test_sending_again_with_the_company_page_hands_the_job_to_teky(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        status: ApplicationStatus,
        apply: str,
        moved: bool,
    ) -> None:
        """IBM's first send left it with the user; sent again, its Apply leads to IBM's own
        site, so Teky fills the form there, keeping the resume it tailored."""
        job = await board_job(db, external_id=NEW_ID, url=NEW_LISTING)
        job.description = DESCRIPTION
        app = await make_application(db, job, status, channel=ApplicationChannel.COPILOT)
        await db.commit()
        page = "https://ibmglobal.avature.net/en_US/careers/JobDetail?jobId=133630"
        sent = sent_page(apply={"kind": apply, "url": page if apply == "external" else None})

        resp = await client.post("/api/copilot/jobs", headers=auth(token), json=sent)

        assert resp.status_code == 200
        await db.refresh(app)
        if moved:
            assert app.channel is ApplicationChannel.ATS
            # One waiting for review goes back to tailored, for its form to be filled on the
            # company's site first; one not yet tailored carries on as it was.
            reviewing = status is ApplicationStatus.PENDING_REVIEW
            assert app.status is (ApplicationStatus.TAILORED if reviewing else status)
        else:
            assert (app.channel, app.status) == (ApplicationChannel.COPILOT, status)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/jobs/view/externalApply/4055555555",
            "https://www.indeed.com/viewjob?jk=0123456789abcdef",
            "javascript:alert(1)",
        ],
    )
    async def test_an_apply_link_to_a_board_teky_never_opens_is_dropped(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, url: str
    ) -> None:
        apply = {"kind": "external", "url": url}

        resp = await client.post(
            "/api/copilot/jobs", headers=auth(token), json=sent_page(apply=apply)
        )

        assert resp.status_code == 200
        job = await db.get_one(Job, uuid.UUID(resp.json()["job_id"]))
        assert job.apply_url == NEW_LISTING
        [request] = await requests_for(db, job.id)
        assert request["apply_url"] is None

    async def test_a_job_with_an_application_is_not_asked_for_again(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        job = await board_job(db, external_id=NEW_ID, url=NEW_LISTING)
        job.description = DESCRIPTION
        app = await make_application(db, job, ApplicationStatus.SUBMITTED)

        resp = await client.post("/api/copilot/jobs", headers=auth(token), json=sent_page())

        assert resp.status_code == 200
        assert resp.json()["application_id"] == str(app.id)
        assert resp.json()["application_status"] == "submitted"
        assert await requests_for(db, job.id) == []

    async def test_a_new_job_needs_its_description(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, queue: FakeQueue
    ) -> None:
        resp = await client.post(
            "/api/copilot/jobs", headers=auth(token), json=sent_page(text=None)
        )

        assert resp.status_code == 422
        assert resp.json()["code"] == "description_too_short"
        assert await db.scalar(select(func.count()).select_from(Job)) == 0
        assert queue.jobs == {}

    async def test_a_listing_without_a_title_or_company_only_finds_a_known_job(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        resp = await client.post(
            "/api/copilot/jobs", headers=auth(token), json=sent_page(title=None)
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "listing_unreadable"

        job = await board_job(db, external_id=NEW_ID, url=NEW_LISTING)
        resp = await client.post(
            "/api/copilot/jobs", headers=auth(token), json=sent_page(title=None, company=None)
        )
        assert resp.status_code == 200
        assert resp.json()["job_id"] == str(job.id)

    async def test_it_needs_the_pairing_token(self, client: httpx.AsyncClient) -> None:
        assert (await client.post("/api/copilot/jobs", json=sent_page())).status_code == 401


class TestSendingTheApplyPage:
    """The company's page LinkedIn's Apply button led to, sent to tie it to the job."""

    APPLY_PAGE = "https://careers.quillon.example/jobs/backend-new-grad?src=linkedin"

    async def sent(self, client: httpx.AsyncClient, db: AsyncSession, token: str) -> Job:
        resp = await client.post(
            "/api/copilot/jobs",
            headers=auth(token),
            json=sent_page(apply={"kind": "external", "url": None}),
        )
        assert resp.status_code == 200
        return await db.get_one(Job, uuid.UUID(resp.json()["job_id"]))

    async def test_the_tab_it_came_from_names_the_job(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, queue: FakeQueue
    ) -> None:
        job = await self.sent(client, db, token)
        queue.jobs.clear()

        resp = await client.post(
            "/api/copilot/jobs",
            headers=auth(token),
            json={
                "url": self.APPLY_PAGE,
                "title": "Backend Engineer, New Grad (Columbus)",
                "company": None,
                "job_id": str(job.id),
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert (body["outcome"], body["job_id"], body["confidence"]) == ("linked", str(job.id), 1.0)
        await db.refresh(job)
        assert job.apply_url == self.APPLY_PAGE
        company = await db.get_one(Company, job.company_id)
        # No board in its address, so discovery starts again from the page itself.
        assert (company.careers_url, company.ats_checked_at) == (self.APPLY_PAGE, None)
        assert "apply_page_linked" in await event_kinds(db, job.id)
        assert len(await requests_for(db, job.id)) == 2
        assert queue.jobs == {f"rescore:{job.id}": ("rescore_job", (str(job.id),))}

    async def test_the_company_page_hands_a_listings_application_to_teky(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        """LinkedIn's Apply hid where it leads; the user followed it and sent that page."""
        job = await self.sent(client, db, token)
        app = await make_application(
            db, job, ApplicationStatus.PENDING_REVIEW, channel=ApplicationChannel.COPILOT
        )
        await db.commit()

        resp = await client.post(
            "/api/copilot/jobs",
            headers=auth(token),
            json={
                "url": self.APPLY_PAGE,
                "title": "Backend Engineer, New Grad (Columbus)",
                "company": None,
                "job_id": str(job.id),
            },
        )

        assert resp.status_code == 200
        await db.refresh(app)
        assert (app.channel, app.status) == (ApplicationChannel.ATS, ApplicationStatus.TAILORED)

    async def test_an_application_sent_to_chrome_stays_there(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        """Teky's own window was turned away from this form; sending the page mustn't reopen it."""
        job = await self.sent(client, db, token)
        app = await make_application(
            db, job, ApplicationStatus.PENDING_REVIEW, channel=ApplicationChannel.COPILOT
        )
        record_event(db, EntityType.APPLICATION, app.id, "sent_to_chrome", {})
        await db.commit()

        resp = await client.post(
            "/api/copilot/jobs",
            headers=auth(token),
            json={
                "url": self.APPLY_PAGE,
                "title": "Backend Engineer, New Grad (Columbus)",
                "company": None,
                "job_id": str(job.id),
            },
        )

        assert resp.status_code == 200
        await db.refresh(app)
        assert app.channel is ApplicationChannel.COPILOT

    async def test_without_a_hint_it_asks_before_linking(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        job = await self.sent(client, db, token)
        page = {
            "url": self.APPLY_PAGE,
            "title": "Backend engineer new grad",
            "company": "Quillon Labs Inc",
        }

        asked = await client.post("/api/copilot/jobs", headers=auth(token), json=page)

        assert asked.status_code == 200
        assert asked.json()["outcome"] == "confirm"
        assert asked.json()["job_id"] == str(job.id)
        assert asked.json()["confidence"] < 1.0
        await db.refresh(job)
        assert job.apply_url == NEW_LISTING

        confirmed = await client.post(
            "/api/copilot/jobs",
            headers=auth(token),
            json=page | {"job_id": str(job.id), "confirmed": True},
        )
        assert confirmed.json()["outcome"] == "linked"
        await db.refresh(job)
        assert job.apply_url == self.APPLY_PAGE

    async def test_a_page_matching_no_job_is_a_404(
        self, client: httpx.AsyncClient, token: str
    ) -> None:
        page = {"url": self.APPLY_PAGE, "title": "Barista", "company": "Somewhere Else"}
        resp = await client.post("/api/copilot/jobs", headers=auth(token), json=page)
        assert resp.status_code == 404
        assert resp.json()["code"] == "no_job_for_page"

    async def test_a_board_page_that_isnt_a_listing_is_refused(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        job = await self.sent(client, db, token)
        page = {"url": "https://www.linkedin.com/feed/", "title": job.title, "job_id": str(job.id)}
        resp = await client.post("/api/copilot/jobs", headers=auth(token), json=page)
        assert resp.status_code == 422
        assert resp.json()["code"] == "not_an_apply_page"


class TestMatch:
    @pytest.mark.parametrize(
        ("source", "external_id", "page"),
        [
            (
                JobSource.LINKEDIN,
                LINKEDIN_ID,
                f"https://www.linkedin.com/jobs/view/platform-engineer-at-lumen-{LINKEDIN_ID}/?trk=x",
            ),
            (
                JobSource.LINKEDIN,
                LINKEDIN_ID,
                f"https://www.linkedin.com/jobs/search/?currentJobId={LINKEDIN_ID}&keywords=eng",
            ),
            (
                JobSource.HANDSHAKE,
                "9876543",
                "https://nsu.joinhandshake.com/stu/jobs/9876543?searchId=abc",
            ),
            (JobSource.HANDSHAKE, "9876543", "https://app.joinhandshake.com/jobs/9876543/apply"),
            (
                JobSource.INDEED,
                "0123456789abcdef",
                "https://www.indeed.com/viewjob?jk=0123456789ABCDEF&from=serp",
            ),
            (
                JobSource.INDEED,
                "0123456789abcdef",
                "https://ca.indeed.com/jobs?q=engineer&vjk=0123456789abcdef",
            ),
        ],
    )
    async def test_a_page_matches_by_the_job_id_in_its_url(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        source: JobSource,
        external_id: str,
        page: str,
    ) -> None:
        app = await approved(
            db, tmp_path, await board_job(db, source, external_id, canonical(source, external_id))
        )
        other = "1111111111abcdef"
        await approved(
            db, tmp_path, await board_job(db, source, other, canonical(source, other), title="QA")
        )

        resp = await client.post(
            "/api/copilot/match",
            headers=auth(token),
            json={"url": page, "title": "Something Else", "company": "Nobody"},
        )

        assert resp.status_code == 200
        assert resp.json() == {"application_id": str(app.id), "confidence": 1.0}

    async def test_without_a_job_id_a_close_title_and_company_match(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
    ) -> None:
        app = await approved(db, tmp_path)
        await approved(
            db, tmp_path, await board_job(db, external_id="4099999999", title="Data Engineer")
        )

        resp = await client.post(
            "/api/copilot/match",
            headers=auth(token),
            json={
                "url": "https://www.linkedin.com/feed/",
                "title": "Platform engineer",
                "company": "Lumen Freight, Inc.",
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["application_id"] == str(app.id)
        assert 0.85 <= body["confidence"] < 1.0

    async def test_a_page_with_another_job_id_never_falls_back_to_the_title(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
    ) -> None:
        await approved(db, tmp_path)

        resp = await client.post(
            "/api/copilot/match",
            headers=auth(token),
            json={
                "url": "https://www.linkedin.com/jobs/view/4000000456/",
                "title": "Platform Engineer",
                "company": "Lumen Freight",
            },
        )

        assert resp.status_code == 404

    @pytest.mark.parametrize(
        "body",
        [
            {"url": "https://www.linkedin.com/jobs/view/4000000001/"},
            {"url": "https://www.linkedin.com/feed/", "title": "Platform Engineer"},
            {
                "url": "https://www.linkedin.com/feed/",
                "title": "Senior Staff Platform Engineer II",
                "company": "Lumen Freight",
            },
            {
                "url": "https://www.linkedin.com/feed/",
                "title": "Platform Engineer",
                "company": "Acme",
            },
        ],
    )
    async def test_no_good_match_is_a_404(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        body: dict[str, str],
    ) -> None:
        await approved(db, tmp_path)

        resp = await client.post("/api/copilot/match", headers=auth(token), json=body)

        assert resp.status_code == 404

    async def test_an_application_still_in_review_is_never_matched(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        await make_application(
            db,
            await board_job(db),
            ApplicationStatus.PENDING_REVIEW,
            channel=ApplicationChannel.COPILOT,
        )

        resp = await client.post(
            "/api/copilot/match",
            headers=auth(token),
            json={"url": f"https://www.linkedin.com/jobs/view/{LINKEDIN_ID}/"},
        )

        assert resp.status_code == 404


FIELDS = [
    {"key": "#first", "label": "First name", "kind": "text", "required": True},
    {"key": "#resume", "label": "Resume", "kind": "file", "required": True},
    {"key": "#why", "label": "Why do you want to work here?", "kind": "textarea"},
    {"key": "#clearance", "label": "Do you hold a security clearance?", "kind": "text"},
]
# An older extension read a screening question's label as its selector.
MENU_KEY = "body > div >>> #question_32e5 >>> input"
MENU_LABEL = "Do you have experience with NAND flash firmware?"
SCREENING = {
    "key": MENU_KEY,
    "label": MENU_LABEL,
    "kind": "combobox",
    "options": ["Yes", "No"],
}


class StalledLLM(FakeLLM):
    """Holds every call until the test lets it go, like a slow smart model."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.go = asyncio.Event()

    async def structured[T: BaseModel](
        self,
        *,
        system: str,
        messages: Sequence[Message],
        schema: type[T],
        model: str,
        cache_system: bool = False,
    ) -> T:
        self.started.set()
        await self.go.wait()
        return await super().structured(
            system=system,
            messages=messages,
            schema=schema,
            model=model,
            cache_system=cache_system,
        )


class TestAnswers:
    async def test_nothing_waits_on_the_pairing_while_the_model_answers(
        self,
        committed: async_sessionmaker[AsyncSession],
        api_settings: Settings,
        tmp_path: Path,
    ) -> None:
        async with committed() as db, db.begin():
            app = await approved(db, tmp_path)
        llm = StalledLLM()
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        api = create_app(api_settings, queue=FakeQueue(), llm=llm)
        async with (
            LifespanManager(api) as manager,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://localhost"
            ) as client,
        ):
            created = await client.post("/api/copilot/pairings", json={"label": "laptop"})
            token = created.json()["token"]
            answering = asyncio.create_task(
                client.post(
                    f"/api/copilot/applications/{app.id}/answers",
                    headers=auth(token),
                    json={"fields": FIELDS},
                )
            )
            await asyncio.wait_for(llm.started.wait(), 10)
            try:
                async with committed() as other, other.begin():
                    # NOWAIT fails at once if the answering request still holds the row.
                    await other.execute(select(CopilotPairing).with_for_update(nowait=True))
                    idle = await other.scalar(
                        text(
                            "select count(*) from pg_stat_activity where datname ="
                            " current_database() and state like 'idle in transaction%'"
                        )
                    )
                assert idle == 0
                me = await asyncio.wait_for(client.get("/api/copilot/me", headers=auth(token)), 5)
                assert me.status_code == 200
            finally:
                llm.go.set()
                resp = await answering
        assert resp.status_code == 200

    async def test_a_new_form_is_saved_for_approval_before_anything_is_filled(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        llm: FakeLLM,
    ) -> None:
        app = await approved(db, tmp_path)
        llm.add(
            DraftAnswers,
            DraftAnswers(
                answers=[
                    DraftAnswer(
                        field_key="#why",
                        value="I like freight.",
                        confidence=0.9,
                        rationale="resume",
                    ),
                    DraftAnswer(
                        field_key="#clearance",
                        value="needs_human",
                        confidence=0.0,
                        rationale="not stated",
                    ),
                ]
            ),
        )

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": FIELDS, "page_url": "https://jobs.lever.co/lumen/1/apply"},
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "answers": [],
            "unanswered": [],
            "needs_review": True,
            "review_url": f"http://localhost:3000/applications/{app.id}",
        }
        await db.refresh(app)
        assert app.status is ApplicationStatus.PENDING_REVIEW
        assert await reviews_for(db, app.id, ReviewStatus.PENDING)
        form = await client.get(f"/api/applications/{app.id}/prepared")
        body = form.json()
        assert body["adapter"] == "extension"
        assert body["form_url"] == "https://jobs.lever.co/lumen/1/apply"
        assert [f["key"] for f in body["fields"]] == ["#first", "#resume", "#why", "#clearance"]
        by_key = {a["field_key"]: a for a in body["answers"]}
        assert by_key["#first"]["value"] == "Jordan"
        assert by_key["#first"]["source"] == "profile"
        assert by_key["#resume"]["value"] == {
            "kind": "resume",
            "path": str(tmp_path / f"{app.id}.pdf"),
            "text": None,
        }
        assert by_key["#why"]["source"] == "llm"
        assert by_key["#why"]["confidence"] == 0.6
        assert [u["field_key"] for u in body["unanswered"]] == ["#clearance"]
        [call] = llm.calls_for(DraftAnswers)
        assert "Lumen Freight" in call.messages[0]["content"]
        [event] = [e for e in await events_for(db, app.id) if e.kind == "copilot_answers"]
        assert event.payload["answered"] == 3
        assert event.payload["for_review"] is True

    async def test_once_approved_the_reviewed_answers_are_filled(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        llm: FakeLLM,
    ) -> None:
        app = await approved(db, tmp_path)
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": FIELDS},
        )
        edited = await client.patch(
            f"/api/applications/{app.id}/answers",
            json={"answers": [{"field_key": "#why", "value": "My own words."}]},
        )
        assert edited.status_code == 200
        [item] = await reviews_for(db, app.id, ReviewStatus.PENDING)
        await resolve_review(db, item, ReviewStatus.APPROVED)

        # The page made up new ids on reload; the questions are the same.
        reloaded = [{**f, "key": f"{f['key']}-2"} for f in FIELDS]
        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": reloaded},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["needs_review"] is False
        by_key = {a["field_key"]: a for a in body["answers"]}
        assert by_key["#why-2"]["value"] == "My own words."
        assert by_key["#first-2"]["value"] == "Jordan"
        assert {u["field_key"] for u in body["unanswered"]} == {"#clearance-2"}
        assert len(llm.calls_for(DraftAnswers)) == 1

    async def _approved_with_menu(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        llm: FakeLLM,
        *,
        tmp_path: Path,
        label: str,
    ) -> Application:
        """An approved form whose screening menu was read with `label`, and #why and the menu
        answered by hand."""
        app = await approved(db, tmp_path)
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [*FIELDS, {**SCREENING, "label": label}]},
        )
        await client.patch(
            f"/api/applications/{app.id}/answers",
            json={
                "answers": [
                    {"field_key": "#why", "value": "My own words."},
                    {"field_key": MENU_KEY, "value": "No"},
                ]
            },
        )
        [item] = await reviews_for(db, app.id, ReviewStatus.PENDING)
        await resolve_review(db, item, ReviewStatus.APPROVED)
        return app

    async def test_a_question_read_only_as_its_selector_is_read_again_once_it_has_a_label(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        llm: FakeLLM,
        tmp_path: Path,
    ) -> None:
        app = await self._approved_with_menu(
            client, db, token, llm, tmp_path=tmp_path, label=MENU_KEY
        )
        llm.add(
            DraftAnswers,
            DraftAnswers(
                answers=[
                    DraftAnswer(field_key=MENU_KEY, value="Yes", confidence=0.9, rationale="resume")
                ]
            ),
        )

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [*FIELDS, SCREENING]},
        )

        assert resp.json()["needs_review"] is True
        await db.refresh(app)
        assert app.status is ApplicationStatus.PENDING_REVIEW
        body = (await client.get(f"/api/applications/{app.id}/prepared")).json()
        assert [f["label"] for f in body["fields"] if f["key"] == MENU_KEY] == [MENU_LABEL]
        by_key = {a["field_key"]: a for a in body["answers"]}
        assert [a["field_key"] for a in body["answers"]].count(MENU_KEY) == 1
        assert by_key[MENU_KEY]["value"] == "Yes"
        assert by_key["#why"]["value"] == "My own words."
        assert {u["field_key"] for u in body["unanswered"]} == {"#clearance"}
        [_, call] = llm.calls_for(DraftAnswers)
        assert MENU_LABEL in call.messages[0]["content"]
        assert "Why do you want" not in call.messages[0]["content"]

        [item] = await reviews_for(db, app.id, ReviewStatus.PENDING)
        await resolve_review(db, item, ReviewStatus.APPROVED)
        again = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [*FIELDS, SCREENING]},
        )

        assert again.json()["needs_review"] is False
        assert {a["field_key"]: a["value"] for a in again.json()["answers"]}[MENU_KEY] == "Yes"
        assert len(llm.calls_for(DraftAnswers)) == 2

    async def test_two_unread_questions_never_match_by_their_selectors(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        llm: FakeLLM,
        tmp_path: Path,
    ) -> None:
        app = await self._approved_with_menu(
            client, db, token, llm, tmp_path=tmp_path, label=MENU_KEY
        )
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        other = "body > div > #question-32e5 > input"

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [*FIELDS, {**SCREENING, "key": other, "label": other}]},
        )

        assert resp.json()["needs_review"] is True

    @pytest.mark.parametrize(
        ("stored", "sent"),
        [
            # A label that changes wording isn't a new question.
            ("Any experience with NAND flash firmware?", MENU_LABEL),
            # Still unreadable: nothing new to answer from.
            (MENU_KEY, MENU_KEY),
            (MENU_KEY, " "),
        ],
    )
    async def test_a_known_menu_is_reused_unless_its_question_was_never_read(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        llm: FakeLLM,
        tmp_path: Path,
        stored: str,
        sent: str,
    ) -> None:
        app = await self._approved_with_menu(
            client, db, token, llm, tmp_path=tmp_path, label=stored
        )

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [*FIELDS, {**SCREENING, "label": sent}]},
        )

        assert resp.json()["needs_review"] is False
        await db.refresh(app)
        assert app.status is ApplicationStatus.APPROVED
        assert len(llm.calls_for(DraftAnswers)) == 1

    async def test_an_llm_outage_still_saves_the_profile_answers(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        llm: FakeLLM,
    ) -> None:
        app = await approved(db, tmp_path)
        llm.add(DraftAnswers, LLMUnavailable("overloaded"))

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": FIELDS},
        )

        assert resp.status_code == 200
        assert resp.json()["needs_review"] is True
        body = (await client.get(f"/api/applications/{app.id}/prepared")).json()
        assert {a["field_key"] for a in body["answers"]} == {"#first", "#resume"}
        assert {u["field_key"] for u in body["unanswered"]} == {"#why", "#clearance"}

    @pytest.mark.parametrize(
        ("status", "channel"),
        [
            (ApplicationStatus.PENDING_REVIEW, ApplicationChannel.COPILOT),
            (ApplicationStatus.SUBMITTED, ApplicationChannel.COPILOT),
            (ApplicationStatus.APPROVED, ApplicationChannel.ATS),
        ],
    )
    async def test_only_approved_copilot_applications_are_answered(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        llm: FakeLLM,
        status: ApplicationStatus,
        channel: ApplicationChannel,
    ) -> None:
        app = await make_application(db, status=status, channel=channel)

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": FIELDS},
        )

        assert resp.status_code == 409
        assert resp.json()["code"] == "not_queued"
        assert llm.calls == []


class TestTravelSetting:
    @pytest.fixture
    def api_settings(self, api_settings: Settings, tmp_path: Path) -> Settings:
        prefs = tmp_path / "preferences.yaml"
        prefs.write_text("titles: [Analyst]\ntravel_ok: true\n")
        return api_settings.model_copy(update={"preferences_path": prefs})

    async def test_travel_is_answered_from_the_preferences_file(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        llm: FakeLLM,
    ) -> None:
        app = await approved(db, tmp_path)
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        travel = {
            "key": "#travel",
            "label": "Are you open to travel?",
            "kind": "radio",
            "options": ["Yes", "No"],
        }

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [travel]},
        )

        assert resp.status_code == 200
        body = (await client.get(f"/api/applications/{app.id}/prepared")).json()
        [answer] = [a for a in body["answers"] if a["field_key"] == "#travel"]
        assert answer["value"] == "Yes"
        assert answer["source"] == "profile"


class TestTermsBoxSetting:
    @pytest.fixture
    def api_settings(self, api_settings: Settings, tmp_path: Path) -> Settings:
        prefs = tmp_path / "preferences.yaml"
        prefs.write_text("titles: [Analyst]\ntick_terms_boxes: true\n")
        return api_settings.model_copy(update={"preferences_path": prefs})

    async def test_copilot_leaves_terms_boxes_to_him(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        llm: FakeLLM,
    ) -> None:
        # The extension doesn't read the text above a terms box yet, so it can't judge one.
        app = await approved(db, tmp_path)
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        box = {
            "key": "#terms",
            "label": "I agree to the Terms and Conditions",
            "kind": "checkbox",
            "options": ["I agree to the Terms and Conditions"],
        }

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [box]},
        )

        assert resp.status_code == 200
        body = (await client.get(f"/api/applications/{app.id}/prepared")).json()
        assert [a for a in body["answers"] if a["field_key"] == "#terms"] == []


SMS_OPT_IN = (
    "Would you like to receive communications via SMS and/or WhatsApp to the number provided "
    "on your application?"
)


# The extension types an answer into a menu to pick it, which hides any row that isn't Yes or
# No, so a menu whose rows weren't read is left to him.
class TestLazyYesNoMenu:
    @pytest.fixture
    def api_settings(self, api_settings: Settings, tmp_path: Path) -> Settings:
        profile = yaml.safe_load((FIXTURES / "profile.yaml").read_text())
        profile["answer_bank"].append(
            {
                "patterns": [SMS_OPT_IN],
                "answer": "Yes",
                "kind": "choice",
                "question": "sms_opt_in",
            }
        )
        path = tmp_path / "profile.yaml"
        path.write_text(yaml.safe_dump(profile))
        return api_settings.model_copy(update={"profile_path": path})

    async def test_a_drafted_opt_in_on_an_unread_menu_is_left_to_him(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        llm: FakeLLM,
    ) -> None:
        app = await approved(db, tmp_path)
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        menu = {"key": "#sms", "label": SMS_OPT_IN, "kind": "combobox", "options": []}

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": [menu]},
        )

        assert resp.status_code == 200
        body = (await client.get(f"/api/applications/{app.id}/prepared")).json()
        assert [a for a in body["answers"] if a["field_key"] == "#sms"] == []
        [left] = [u for u in body["unanswered"] if u["field_key"] == "#sms"]
        assert "answer it here" in left["reason"]

    def test_an_approved_answer_that_needs_its_menu_checked_is_left_to_him(self) -> None:
        menu = FormField(key="#sms", label=SMS_OPT_IN, kind="combobox")
        answer = Answer(
            field_key="#sms",
            value="Yes",
            source="answer_bank",
            confidence=0.9,
            rationale="saved",
            exact_name=True,
            only_among=["Yes", "No"],
        )
        on_file = OnFile([menu], AnswerSheet(answers=[answer], unanswered=[]))

        sheet = _approved_sheet(on_file, [menu])

        assert sheet.answers == []
        [left] = sheet.unanswered
        assert left.field_key == "#sms"
        assert "answer it here" in left.reason

    def test_an_approved_acknowledgement_whose_one_row_is_unread_is_left_to_him(self) -> None:
        menu = FormField(key="#ack", label="I have read the notice", kind="combobox")
        answer = Answer(
            field_key="#ack",
            value="Acknowledge",
            source="default",
            confidence=0.9,
            only_among=["acknowledge", "i accept"],
            sole_row=True,
        )
        on_file = OnFile([menu], AnswerSheet(answers=[answer], unanswered=[]))

        sheet = _approved_sheet(on_file, [menu])

        assert sheet.answers == []
        [left] = sheet.unanswered
        assert left.field_key == "#ack"
        assert "just one row to accept" in left.reason


async def test_the_approved_resume_pdf_downloads_with_the_token(
    client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
) -> None:
    app = await approved(db, tmp_path)
    path = f"/api/copilot/applications/{app.id}/resume.pdf"

    resp = await client.get(path, headers=auth(token))

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.content == b"%PDF-1.7 tailored"
    assert resp.headers["content-disposition"].endswith("''Jordan%20Rivera%20Resume.pdf")
    assert (await client.get(path)).status_code == 401


async def test_an_approved_application_without_a_pdf_is_a_404(
    client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
) -> None:
    app = await approved(db, tmp_path, pdf=False)

    queue = (await client.get("/api/copilot/queue", headers=auth(token))).json()
    resp = await client.get(f"/api/copilot/applications/{app.id}/resume.pdf", headers=auth(token))

    assert queue[0]["resume_pdf_url"] is None
    assert resp.status_code == 404


async def test_a_fill_is_recorded_without_moving_the_application(
    client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
) -> None:
    app = await approved(db, tmp_path)

    resp = await client.post(
        f"/api/copilot/applications/{app.id}/filled",
        headers=auth(token),
        json={"filled": 7, "flagged": 2, "page_url": "https://www.linkedin.com/jobs/view/1/"},
    )

    assert resp.status_code == 204
    await db.refresh(app)
    assert app.status is ApplicationStatus.APPROVED
    [event] = [e for e in await events_for(db, app.id) if e.kind == "copilot_filled"]
    assert event.payload["filled"] == 7
    assert event.payload["flagged"] == 2


class TestSubmitted:
    async def test_confirming_a_submit_moves_it_to_submitted_once(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
    ) -> None:
        app = await approved(db, tmp_path)
        path = f"/api/copilot/applications/{app.id}/submitted"

        first = await client.post(path, headers=auth(token))
        again = await client.post(path, headers=auth(token))

        assert first.status_code == again.status_code == 200
        assert first.json()["status"] == "submitted"
        assert first.json()["submitted_at"] is not None
        assert first.json()["applied_at"] is not None
        assert again.json() == first.json()
        kinds = await event_kinds(db, app.id)
        assert kinds.count("copilot_submitted") == 1
        moves = [
            (e.payload["to"], e.payload["actor"])
            for e in await events_for(db, app.id)
            if e.kind == "status_changed"
        ][-2:]
        assert moves == [("submitting", "human"), ("submitted", "human")]
        listed = await client.get("/api/copilot/queue", headers=auth(token))
        assert listed.json() == []

    @pytest.mark.parametrize(
        ("status", "channel"),
        [
            (ApplicationStatus.PENDING_REVIEW, ApplicationChannel.COPILOT),
            (ApplicationStatus.APPROVED, ApplicationChannel.ATS),
            (ApplicationStatus.SUBMITTED, ApplicationChannel.ATS),
        ],
    )
    async def test_only_an_approved_copilot_application_can_be_confirmed(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        status: ApplicationStatus,
        channel: ApplicationChannel,
    ) -> None:
        app = await make_application(db, status=status, channel=channel)

        resp = await client.post(
            f"/api/copilot/applications/{app.id}/submitted", headers=auth(token)
        )

        assert resp.status_code == 409
        await db.refresh(app)
        assert app.status is status

    async def test_confirming_an_unknown_application_is_a_404(
        self, client: httpx.AsyncClient, token: str
    ) -> None:
        resp = await client.post(
            f"/api/copilot/applications/{uuid.uuid4()}/submitted", headers=auth(token)
        )
        assert resp.status_code == 404


class TestDashboard:
    async def test_the_dashboard_sees_the_queue_without_a_token(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        app = await approved(db, tmp_path)
        await make_application(db, status=ApplicationStatus.APPROVED)

        resp = await client.get("/api/copilot/waiting")

        assert resp.status_code == 200
        [item] = resp.json()
        assert item["application_id"] == str(app.id)
        assert item["job"]["url"] == f"https://www.linkedin.com/jobs/view/{LINKEDIN_ID}/"
        assert item["resume_pdf_url"] == f"/api/resume-versions/{app.resume_version_id}/pdf"
        pdf = await client.get(item["resume_pdf_url"])
        assert pdf.status_code == 200
        assert pdf.content == b"%PDF-1.7 tailored"

    async def test_marking_it_submitted_on_the_dashboard_matches_the_extension(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        app = await approved(db, tmp_path)
        path = f"/api/copilot/waiting/{app.id}/submitted"

        first = await client.post(path, json={})
        again = await client.post(path, json={})

        assert first.status_code == again.status_code == 200
        assert first.json()["status"] == "submitted"
        assert first.json()["applied_at"] is not None
        assert again.json() == first.json()
        [event] = [e for e in await events_for(db, app.id) if e.kind == "copilot_submitted"]
        assert event.payload == {"pairing_id": None}
        assert (await client.get("/api/copilot/waiting")).json() == []

    async def test_only_an_approved_copilot_application_can_be_marked(
        self, client: httpx.AsyncClient, db: AsyncSession
    ) -> None:
        app = await make_application(db, status=ApplicationStatus.APPROVED)

        resp = await client.post(f"/api/copilot/waiting/{app.id}/submitted", json={})

        assert resp.status_code == 409
        assert resp.json()["code"] == "not_queued"


async def test_approved_copilot_applications_never_reach_the_ats_submitter(
    client: httpx.AsyncClient, db: AsyncSession, settings: Settings, tmp_path: Path
) -> None:
    app = await approved(db, tmp_path)
    prefs = load_preferences(REPO_ROOT / "preferences.example.yaml")

    def no_browser(_: uuid.UUID) -> object:
        raise AssertionError("the ATS submitter opened a browser for a copilot application")

    assert app.id not in await due_for_submit(db, prefs=prefs)
    outcome = await submit_application(
        async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
        app.id,
        settings=settings,
        prefs=prefs,
        open_workspace=no_browser,  # type: ignore[arg-type]
        adapter_for=no_browser,  # type: ignore[arg-type]
    )
    assert outcome is SubmitOutcome.SKIPPED
    await db.refresh(app)
    assert app.status is ApplicationStatus.APPROVED
    assert app.applied_at is None


class TestOutreach:
    async def test_only_approved_linkedin_drafts_are_listed(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        short = await linkedin_draft(db)
        long = await linkedin_draft(db, body="x" * 301)
        await linkedin_draft(db, status=OutreachStatus.PENDING_REVIEW)
        await linkedin_draft(db, channel=OutreachChannel.EMAIL)

        resp = await client.get("/api/copilot/outreach/linkedin", headers=auth(token))

        assert resp.status_code == 200
        items = {item["draft_id"]: item for item in resp.json()}
        assert set(items) == {str(short.id), str(long.id)}
        assert items[str(short.id)] == {
            "draft_id": str(short.id),
            "contact": {
                "name": "Sam Ortiz",
                "title": "Engineering Manager",
                "company": "Lumen Freight",
                "profile_url": "https://www.linkedin.com/in/sam-ortiz-example",
            },
            "body": short.body,
            "note_fits": True,
        }
        assert items[str(long.id)]["note_fits"] is False

    async def test_inserting_is_recorded_and_sending_marks_it_sent_once(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str
    ) -> None:
        draft = await linkedin_draft(db)

        inserted = await client.post(
            f"/api/copilot/outreach/{draft.id}/inserted", headers=auth(token)
        )
        sent = await client.post(f"/api/copilot/outreach/{draft.id}/sent", headers=auth(token))
        again = await client.post(f"/api/copilot/outreach/{draft.id}/sent", headers=auth(token))

        assert inserted.status_code == 204
        assert sent.status_code == again.status_code == 200
        assert sent.json()["status"] == "sent"
        assert sent.json()["sent_at"] is not None
        assert again.json() == sent.json()
        kinds = await event_kinds(db, draft.id)
        assert kinds.count("copilot_inserted") == 1
        assert kinds.count("copilot_sent") == 1
        assert (
            await client.get("/api/copilot/outreach/linkedin", headers=auth(token))
        ).json() == []
        assert (
            await client.post(f"/api/copilot/outreach/{draft.id}/inserted", headers=auth(token))
        ).status_code == 409

    @pytest.mark.parametrize(
        ("status", "channel"),
        [
            (OutreachStatus.PENDING_REVIEW, OutreachChannel.LINKEDIN),
            (OutreachStatus.APPROVED, OutreachChannel.EMAIL),
        ],
    )
    async def test_only_approved_linkedin_drafts_can_be_sent(
        self,
        *,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        status: OutreachStatus,
        channel: OutreachChannel,
    ) -> None:
        draft = await linkedin_draft(db, status=status, channel=channel)

        resp = await client.post(f"/api/copilot/outreach/{draft.id}/sent", headers=auth(token))

        assert resp.status_code == 409
        await db.refresh(draft)
        assert draft.status is status
        assert draft.sent_at is None


def preflight(origin: str, method: str = "GET") -> dict[str, str]:
    return {
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": "authorization,content-type",
    }


class TestCORS:
    async def test_an_extension_may_call_the_copilot_api(self, client: httpx.AsyncClient) -> None:
        resp = await client.options("/api/copilot/queue", headers=preflight(EXTENSION))

        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == EXTENSION
        assert "authorization" in resp.headers["access-control-allow-headers"].lower()

    @pytest.mark.parametrize(
        "path",
        [
            "/api/copilot/pairings",
            "/api/copilot/waiting",
            "/api/applications",
            "/api/review-items",
        ],
    )
    async def test_an_extension_may_not_call_anything_else(
        self, client: httpx.AsyncClient, settings: Settings, path: str
    ) -> None:
        refused = await client.options(path, headers=preflight(EXTENSION, "POST"))
        dashboard = await client.options(path, headers=preflight(settings.web_origin, "POST"))

        assert refused.status_code == 400
        assert "access-control-allow-origin" not in refused.headers
        assert dashboard.status_code == 200
        assert dashboard.headers["access-control-allow-origin"] == settings.web_origin

    async def test_web_pages_may_not_call_the_copilot_api(self, client: httpx.AsyncClient) -> None:
        resp = await client.options(
            "/api/copilot/queue", headers=preflight("https://www.linkedin.com")
        )
        assert resp.status_code == 400

    async def test_the_extension_can_read_the_resume_file_name(
        self, client: httpx.AsyncClient, db: AsyncSession, token: str, tmp_path: Path
    ) -> None:
        app = await approved(db, tmp_path)

        resp = await client.get(
            f"/api/copilot/applications/{app.id}/resume.pdf",
            headers=auth(token) | {"Origin": EXTENSION},
        )

        assert resp.headers["access-control-expose-headers"] == "Content-Disposition"

    async def test_an_allowlist_limits_which_extensions(self, settings: Settings) -> None:
        allowed = "chrome-extension://" + "b" * 32
        configured = settings.model_copy(update={"copilot_extension_ids": ["b" * 32]})
        async with client_with(configured) as client:
            ok = await client.options("/api/copilot/me", headers=preflight(allowed))
            other = await client.options("/api/copilot/me", headers=preflight(EXTENSION))

        assert ok.status_code == 200
        assert other.status_code == 400


async def test_tokens_are_never_stored(client: httpx.AsyncClient, db: AsyncSession) -> None:
    resp = await client.post("/api/copilot/pairings", json={})
    token = resp.json()["token"]
    pairing = await db.get_one(CopilotPairing, uuid.UUID(resp.json()["id"]))
    assert pairing.token_hash != token
    assert len(pairing.token_hash) == 64
    assert pairing.label is None
    assert pairing.created_at <= datetime.now(UTC)


class TestDashboardOnly:
    @pytest.mark.parametrize("origin", [EXTENSION, "https://evil.example", "null"])
    async def test_other_origins_cannot_pair_or_mark_submitted(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path, origin: str
    ) -> None:
        app = await approved(db, tmp_path)
        headers = {"Origin": origin}

        pair = await client.post("/api/copilot/pairings", json={}, headers=headers)
        listed = await client.get("/api/copilot/pairings", headers=headers)
        marked = await client.post(
            f"/api/copilot/waiting/{app.id}/submitted", json={}, headers=headers
        )
        waiting = await client.get("/api/copilot/waiting", headers=headers)

        assert pair.status_code == listed.status_code == marked.status_code == 403
        assert waiting.status_code == 403
        assert await db.scalar(select(func.count()).select_from(CopilotPairing)) == 0
        await db.refresh(app)
        assert app.status is ApplicationStatus.APPROVED

    async def test_a_revoke_from_another_origin_is_refused(
        self, client: httpx.AsyncClient, token: str
    ) -> None:
        [pairing] = (await client.get("/api/copilot/pairings")).json()

        resp = await client.delete(
            f"/api/copilot/pairings/{pairing['id']}", headers={"Origin": EXTENSION}
        )

        assert resp.status_code == 403
        assert (await client.get("/api/copilot/me", headers=auth(token))).status_code == 200

    async def test_the_dashboard_origin_is_allowed(
        self, client: httpx.AsyncClient, settings: Settings
    ) -> None:
        resp = await client.post(
            "/api/copilot/pairings", json={}, headers={"Origin": settings.web_origin}
        )

        assert resp.status_code == 201

    @pytest.mark.parametrize(
        "content_type", [None, "text/plain", "application/x-www-form-urlencoded"]
    )
    async def test_writes_must_be_json_so_they_always_preflight(
        self, client: httpx.AsyncClient, content_type: str | None
    ) -> None:
        headers = {"Content-Type": content_type} if content_type else {}

        resp = await client.post("/api/copilot/pairings", content=b"", headers=headers)

        assert resp.status_code == 415
        assert (await client.get("/api/copilot/pairings")).json() == []


@pytest.mark.parametrize("host", ["evil.example", "localhost.evil.example", "10.0.0.5:8000"])
async def test_a_rebound_host_is_refused(client: httpx.AsyncClient, host: str) -> None:
    resp = await client.post("/api/copilot/pairings", json={}, headers={"Host": host})

    assert resp.status_code == 400


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000"])
async def test_loopback_hosts_are_served(client: httpx.AsyncClient, host: str) -> None:
    assert (await client.get("/health", headers={"Host": host})).status_code == 200


async def stuck_alerts(db: AsyncSession, app: Application) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(Notification)
        .where(
            Notification.kind == NotificationKind.NEEDS_HUMAN,
            Notification.payload["application_id"].astext == str(app.id),
        )
    )
    return count or 0


class TestFinishingInChrome:
    async def stuck(
        self, db: AsyncSession, tmp_path: Path, reason: str | None = None
    ) -> Application:
        """An ATS application whose form Teky prepared but a site's CAPTCHA keeps stopping."""
        app = await make_application(db, status=ApplicationStatus.TAILORED)
        await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason=reason)
        db.add(
            PreparedForm(
                application_id=app.id,
                resume_version_id=app.resume_version_id,
                adapter="generic",
                form_url="https://acme.recruitee.com/o/engineer",
                fields=FIELDS,
                answers=[
                    {
                        "field_key": "#why",
                        "value": "The reviewed answer.",
                        "source": "human",
                        "confidence": 1.0,
                    }
                ],
                unanswered=[],
                blockers=[],
                fill_report=[],
                screenshot_path=str(tmp_path / "prepared.png"),
                prepared_at=datetime.now(UTC),
            )
        )
        await db.flush()
        return app

    async def test_a_stuck_form_joins_the_extensions_queue(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        token: str,
        tmp_path: Path,
        llm: FakeLLM,
    ) -> None:
        app = await self.stuck(db, tmp_path)

        resp = await client.post(f"/api/applications/{app.id}/chrome")

        assert resp.status_code == 200
        assert (resp.json()["status"], resp.json()["channel"]) == ("approved", "copilot")
        queue = await client.get("/api/copilot/queue", headers=auth(token))
        assert [q["application_id"] for q in queue.json()] == [str(app.id)]
        # The page asks one question the dashboard never showed: only that one is worked out,
        # and the form goes back for approval with the reviewed answers kept.
        llm.add(DraftAnswers, DraftAnswers(answers=[]))
        page = [
            *FIELDS,
            {"key": "#proud", "label": "A project you are proud of?", "kind": "textarea"},
        ]
        answers = await client.post(
            f"/api/copilot/applications/{app.id}/answers",
            headers=auth(token),
            json={"fields": page},
        )
        assert answers.json()["needs_review"] is True
        [call] = llm.calls_for(DraftAnswers)
        assert "Why do you want to work here?" not in call.messages[0]["content"]
        body = (await client.get(f"/api/applications/{app.id}/prepared")).json()
        assert [f["key"] for f in body["fields"]][-1] == "#proud"
        by_key = {a["field_key"]: a for a in body["answers"]}
        assert by_key["#why"]["value"] == "The reviewed answer."

    async def test_only_a_stuck_ats_form_that_was_never_clicked_goes(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        in_review = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)
        clicked = await self.stuck(db, tmp_path)
        clicked.applied_at = datetime.now(UTC)
        await db.flush()

        assert (await client.post(f"/api/applications/{in_review.id}/chrome")).status_code == 409
        resp = await client.post(f"/api/applications/{clicked.id}/chrome")
        assert resp.status_code == 409
        assert "submit was already clicked" in resp.json()["detail"]
        await db.refresh(clicked)
        assert (clicked.status, clicked.channel) == (
            ApplicationStatus.NEEDS_HUMAN,
            ApplicationChannel.ATS,
        )

    @pytest.mark.parametrize(("form_held", "status"), [(True, 200), (False, 409)])
    async def test_a_held_captcha_form_goes_to_chrome(
        self,
        client: httpx.AsyncClient,
        db: AsyncSession,
        tmp_path: Path,
        form_held: bool,
        status: int,
    ) -> None:
        app = await self.stuck(db, tmp_path)
        app.applied_at = datetime.now(UTC)
        record_event(
            db,
            EntityType.APPLICATION,
            app.id,
            "submit_unconfirmed",
            {"blocker": CAPTCHA_AFTER_SUBMIT, "form_held": form_held},
        )
        await db.flush()

        resp = await client.post(f"/api/applications/{app.id}/chrome")

        assert resp.status_code == status
        if not form_held:
            assert "submit was already clicked" in resp.json()["detail"]

    async def test_a_held_captcha_form_comes_back_from_chrome_without_a_new_click(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        app = await self.stuck(db, tmp_path)
        app.applied_at = datetime.now(UTC)
        record_event(
            db,
            EntityType.APPLICATION,
            app.id,
            "submit_unconfirmed",
            {"blocker": CAPTCHA_AFTER_SUBMIT, "form_held": True},
        )
        await db.flush()
        sent = await client.post(f"/api/applications/{app.id}/chrome")
        assert (sent.json()["sent_to_chrome"], sent.json()["captcha_held"]) == (True, True)

        resp = await client.delete(f"/api/applications/{app.id}/chrome")

        assert resp.status_code == 200
        assert (resp.json()["status"], resp.json()["channel"]) == ("needs_human", "ats")
        await db.refresh(app)
        form = await get_prepared(db, app.id)
        assert form is not None
        refused = await submitting._not_ready(db, app, form)
        assert refused is not None
        assert "won't click it again" in refused

    async def test_a_form_sent_to_chrome_can_be_taken_back_for_teky_to_finish(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        app = await self.stuck(db, tmp_path, reason="a CAPTCHA came up after clicking submit")
        assert (await client.get(f"/api/applications/{app.id}")).json()["sent_to_chrome"] is False
        sent = await client.post(f"/api/applications/{app.id}/chrome")
        assert sent.json()["sent_to_chrome"] is True
        listed = (await client.get("/api/applications")).json()["items"]
        assert [i["sent_to_chrome"] for i in listed if i["id"] == str(app.id)] == [True]

        resp = await client.delete(f"/api/applications/{app.id}/chrome")

        assert resp.status_code == 200
        body = resp.json()
        assert (body["status"], body["channel"], body["sent_to_chrome"]) == (
            "needs_human",
            "ats",
            False,
        )
        # Still stuck on what stopped it before, and the user who just took it back isn't
        # emailed that it needs them.
        assert body["failure_reason"] == "a CAPTCHA came up after clicking submit"
        assert await stuck_alerts(db, app) == 1
        kinds = [e.kind for e in await events_for(db, app.id)]
        assert kinds.index("taken_back_from_chrome") > kinds.index("sent_to_chrome")
        # It can go to Chrome again, and come back again.
        assert (await client.post(f"/api/applications/{app.id}/chrome")).status_code == 200
        again = await client.delete(f"/api/applications/{app.id}/chrome")
        assert again.json()["failure_reason"] == "a CAPTCHA came up after clicking submit"
        assert await stuck_alerts(db, app) == 1

    async def test_a_form_never_sent_to_chrome_isnt_taken_back(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        stuck = await self.stuck(db, tmp_path)
        copilot = await make_application(
            db, status=ApplicationStatus.APPROVED, channel=ApplicationChannel.COPILOT
        )

        for app in (stuck, copilot):
            resp = await client.delete(f"/api/applications/{app.id}/chrome")
            assert resp.status_code == 409
        await db.refresh(copilot)
        assert (copilot.status, copilot.channel) == (
            ApplicationStatus.APPROVED,
            ApplicationChannel.COPILOT,
        )

    async def test_a_form_only_chrome_can_fill_isnt_taken_back(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        app = await self.stuck(db, tmp_path)
        job = await db.get_one(Job, app.job_id)
        job.apply_url = "https://jobs.smartrecruiters.com/Acme/1-engineer"
        await db.flush()
        assert (await client.post(f"/api/applications/{app.id}/chrome")).status_code == 200

        resp = await client.delete(f"/api/applications/{app.id}/chrome")

        assert resp.status_code == 409
        await db.refresh(app)
        assert (app.status, app.channel) == (
            ApplicationStatus.APPROVED,
            ApplicationChannel.COPILOT,
        )

    async def test_a_form_clicked_or_submitted_in_chrome_stays_there(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        clicked = await self.stuck(db, tmp_path)
        submitted = await self.stuck(db, tmp_path)
        for app in (clicked, submitted):
            assert (await client.post(f"/api/applications/{app.id}/chrome")).status_code == 200
        await db.refresh(clicked)
        clicked.applied_at = datetime.now(UTC)
        await db.flush()
        confirm = await client.post(f"/api/copilot/waiting/{submitted.id}/submitted", json={})
        assert confirm.status_code == 200

        for app in (clicked, submitted):
            resp = await client.delete(f"/api/applications/{app.id}/chrome")
            assert resp.status_code == 409
            await db.refresh(app)
            assert app.channel is ApplicationChannel.COPILOT

    async def test_a_form_the_extension_read_is_taken_back_to_prepare_again(
        self, client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
    ) -> None:
        app = await self.stuck(db, tmp_path)
        assert (await client.post(f"/api/applications/{app.id}/chrome")).status_code == 200
        form = await db.scalar(select(PreparedForm).where(PreparedForm.application_id == app.id))
        assert form is not None
        form.adapter = "extension"
        await db.flush()

        resp = await client.delete(f"/api/applications/{app.id}/chrome")

        assert resp.status_code == 200
        body = resp.json()
        assert (body["status"], body["channel"]) == ("needs_human", "ats")
        # Nothing said why it was stuck, so the reason says what's next.
        assert body["failure_reason"] == "taken back from Chrome to finish with Teky"
        # The extension's fields aren't a form Teky's window can fill, so it's prepared again.
        assert (await client.get(f"/api/applications/{app.id}/prepared")).status_code == 404
        assert (await client.post(f"/api/applications/{app.id}/prepare")).status_code == 202


def test_a_page_field_never_carries_an_earlier_menu_from_the_extension() -> None:
    field = PageField.model_validate(
        {"key": "#q", "label": "Source", "kind": "combobox", "menu_before": ["LinkedIn"]}
    )
    assert field.menu_before == []
