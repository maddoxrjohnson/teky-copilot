import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import REPO_ROOT, Settings
from teky.db.models import CopilotPairing
from teky.ingest.gmail import PROVIDER
from teky.ingest.tokens import mark_expired
from teky.resume.importer import store_upload
from tests.api.test_settings import connect
from tests.resume.canned import MASTER
from tests.resume.samples import text_pdf

pytestmark = pytest.mark.db
NOW = datetime(2026, 1, 5, tzinfo=UTC)


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path) -> Settings:
    return settings.model_copy(
        update={
            "resume_path": tmp_path / "master.yaml",
            "profile_path": tmp_path / "profile.yaml",
            "preferences_path": tmp_path / "preferences.yaml",
        }
    )


async def set_up(db: AsyncSession, settings: Settings, *, revoked: bool = False) -> None:
    shutil.copy(MASTER, settings.resume_path)
    shutil.copy(REPO_ROOT / "profile.example.yaml", settings.profile_path)
    shutil.copy(REPO_ROOT / "preferences.example.yaml", settings.preferences_path)
    await connect(db, settings, datetime.now(UTC) - timedelta(hours=1))
    revoked_at = datetime.now(UTC) if revoked else None
    db.add(CopilotPairing(token_hash="a" * 64, revoked_at=revoked_at))
    await db.flush()


async def test_nothing_is_done_at_first(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/onboarding")
    assert resp.status_code == 200
    assert resp.json() == {
        "resume": False,
        "profile": False,
        "preferences": False,
        "gmail": False,
        "extension": False,
        "resume_pdf": False,
    }


async def test_everything_is_done(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await set_up(db, api_settings)
    resp = await client.get("/api/onboarding")
    assert resp.json() == {
        "resume": True,
        "profile": True,
        "preferences": True,
        "gmail": True,
        "extension": True,
        "resume_pdf": False,
    }


async def test_an_invalid_file_is_not_done(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await set_up(db, api_settings)
    api_settings.preferences_path.write_text("titles: []\n")
    api_settings.profile_path.write_text("legal_name: [\n")
    body = (await client.get("/api/onboarding")).json()
    assert body["preferences"] is False
    assert body["profile"] is False
    assert body["resume"] is True


async def test_a_revoked_pairing_does_not_count(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await set_up(db, api_settings, revoked=True)
    assert (await client.get("/api/onboarding")).json()["extension"] is False


async def test_an_expired_gmail_token_does_not_count(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await set_up(db, api_settings)
    await mark_expired(db, PROVIDER)
    assert (await client.get("/api/onboarding")).json()["gmail"] is False


async def test_a_file_that_is_not_utf8_is_not_done(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await set_up(db, api_settings)
    api_settings.preferences_path.write_bytes("titles: [Café]\n".encode("latin-1"))
    api_settings.profile_path.write_bytes("legal_name: André\n".encode("latin-1"))
    resp = await client.get("/api/onboarding")
    assert resp.status_code == 200
    assert resp.json()["preferences"] is False
    assert resp.json()["profile"] is False


async def test_an_uploaded_resume_counts_before_it_is_confirmed(
    client: httpx.AsyncClient, api_settings: Settings
) -> None:
    store_upload(api_settings, text_pdf(["Morgan Ellis", "Built the billing service " * 4]), NOW)
    body = (await client.get("/api/onboarding")).json()
    assert body["resume"] is True
    assert body["resume_pdf"] is True
    assert not api_settings.resume_path.exists()
