import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.ingest.tokens import TokenCipher
from teky.services.ats_accounts import get_or_create, mark_reset_failed, mark_used

pytestmark = pytest.mark.db

DASHBOARD = {"Origin": "http://localhost:3000", "Content-Type": "application/json"}


@pytest.fixture
def api_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})


async def test_accounts_are_listed_without_their_passwords(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    cipher = TokenCipher(api_settings)
    account = await get_or_create(db, cipher, "acme.wd5.myworkdayjobs.com", email="j@example.com")
    await mark_used(db, "acme.wd5.myworkdayjobs.com")
    password = cipher.decrypt(account.encrypted_password)

    listed = await client.get("/api/settings/ats-accounts")

    assert listed.status_code == 200
    [row] = listed.json()
    assert row["tenant"] == "acme.wd5.myworkdayjobs.com"
    assert row["provider"] == "workday"
    assert row["email"] == "j@example.com"
    assert row["verified_at"] is not None
    assert password not in listed.text
    assert "password" not in row

    shown = await client.post(
        f"/api/settings/ats-accounts/{account.id}/password", headers=DASHBOARD
    )
    assert shown.status_code == 200
    assert shown.json() == {"password": password}
    assert shown.headers["cache-control"] == "no-store"


async def test_only_the_dashboard_sees_a_password(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    account = await get_or_create(
        db, TokenCipher(api_settings), "acme.wd5.myworkdayjobs.com", email="j@example.com"
    )
    path = f"/api/settings/ats-accounts/{account.id}/password"

    elsewhere = await client.post(
        path, headers={"Origin": "https://evil.example", "Content-Type": "application/json"}
    )
    assert elsewhere.status_code == 403
    extension = await client.post(
        path,
        headers={"Origin": "chrome-extension://" + "a" * 32, "Content-Type": "application/json"},
    )
    assert extension.status_code == 403
    # A plain form post can't carry JSON, so it's turned away too.
    form = await client.post(path, headers={"Origin": "http://localhost:3000"})
    assert form.status_code == 415


async def test_an_unknown_account_has_no_password(client: httpx.AsyncClient) -> None:
    missing = await client.post(
        "/api/settings/ats-accounts/00000000-0000-4000-8000-000000000000/password",
        headers=DASHBOARD,
    )
    assert missing.status_code == 404


async def test_a_password_under_an_old_key_points_at_rotate_not_gmail(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    old = api_settings.model_copy(update={"secret_key": SecretStr("the key from last year")})
    account = await get_or_create(db, TokenCipher(old), "acme", email="j@example.com")

    shown = await client.post(
        f"/api/settings/ats-accounts/{account.id}/password", headers=DASHBOARD
    )

    assert shown.status_code == 409
    assert "teky secrets rotate" in shown.text
    assert "auth gmail" not in shown.text


async def test_an_account_a_reset_didnt_fix_can_be_marked_fixed(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    tenant = "initech.wd5.myworkdayjobs.com"
    account = await get_or_create(db, TokenCipher(api_settings), tenant, email="j@example.com")
    await mark_reset_failed(db, tenant)

    [row] = (await client.get("/api/settings/ats-accounts")).json()
    assert row["reset_failed_at"] is not None

    fixed = await client.post(f"/api/settings/ats-accounts/{account.id}/fixed", headers=DASHBOARD)
    assert fixed.status_code == 200
    assert fixed.json()["reset_failed_at"] is None
    [row] = (await client.get("/api/settings/ats-accounts")).json()
    assert row["reset_failed_at"] is None
