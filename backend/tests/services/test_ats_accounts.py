import string
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import AtsAccount, AtsProvider
from teky.ingest.tokens import TokenCipher
from teky.services.ats_accounts import (
    AccountStore,
    generate_password,
    get_or_create,
    list_accounts,
    reveal_password,
    sync_account,
)


@pytest.mark.parametrize("_", range(20))
def test_generated_passwords_meet_workdays_rules(_: int) -> None:
    password = generate_password()
    assert len(password) >= 16
    assert any(c in string.ascii_uppercase for c in password)
    assert any(c in string.ascii_lowercase for c in password)
    assert any(c in string.digits for c in password)
    assert any(not c.isalnum() for c in password)
    assert generate_password() != password


@pytest.fixture
def cipher(settings: Settings) -> TokenCipher:
    return TokenCipher(settings.model_copy(update={"secret_key": SecretStr("x" * 32)}))


@pytest.mark.db
async def test_an_account_is_made_once_per_tenant(db: AsyncSession, cipher: TokenCipher) -> None:
    first = await get_or_create(db, cipher, "acme.wd5.myworkdayjobs.com", email="a@example.com")
    again = await get_or_create(db, cipher, "acme.wd5.myworkdayjobs.com", email="b@example.com")
    assert first.id == again.id
    assert again.email == "a@example.com"
    password = await reveal_password(db, cipher, first.id)
    assert password is not None
    assert password.encode() not in first.encrypted_password
    other = await get_or_create(db, cipher, "initech.wd1.myworkdayjobs.com", email="a@example.com")
    assert await reveal_password(db, cipher, other.id) != password
    assert [a.tenant for a in await list_accounts(db)] == [
        "acme.wd5.myworkdayjobs.com",
        "initech.wd1.myworkdayjobs.com",
    ]


@pytest.mark.db
async def test_the_store_signs_in_once_the_account_has_been_used(
    db: AsyncSession, cipher: TokenCipher
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")
    first = await store.login("acme.wd5.myworkdayjobs.com")
    assert not first.known
    assert first.password not in repr(first)
    await store.used("acme.wd5.myworkdayjobs.com")
    second = await store.login("acme.wd5.myworkdayjobs.com")
    assert second.known
    assert second.password == first.password
    account = await db.scalar(select(AtsAccount))
    assert account is not None
    await db.refresh(account)
    assert account.verified_at is not None
    assert account.last_used_at is not None


@pytest.mark.db
async def test_an_opened_link_makes_the_account_known_but_not_verified(
    db: AsyncSession, cipher: TokenCipher
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")
    assert not (await store.login("acme.wd5.myworkdayjobs.com")).known
    await store.link_opened("acme.wd5.myworkdayjobs.com")
    login = await store.login("acme.wd5.myworkdayjobs.com")
    assert login.known
    assert login.link_opened_at is not None
    account = await db.scalar(select(AtsAccount))
    assert account is not None
    await db.refresh(account)
    assert account.verified_at is None
    assert account.link_opened_at == login.link_opened_at


@pytest.mark.db
@pytest.mark.parametrize("incoming_opened", [True, False])
async def test_sync_replacing_an_unverified_row_takes_the_incoming_link_opened_at(
    db: AsyncSession, cipher: TokenCipher, incoming_opened: bool
) -> None:
    tenant = "acme.wd5.myworkdayjobs.com"
    held = await get_or_create(db, cipher, tenant, email="jordan@example.com")
    held.link_opened_at = datetime.now(UTC) - timedelta(days=2)
    await db.flush()
    verified = datetime.now(UTC) - timedelta(days=1)
    opened = verified - timedelta(hours=1) if incoming_opened else None

    result, account = await sync_account(
        db,
        cipher,
        tenant=tenant,
        provider=AtsProvider.WORKDAY,
        email="other@example.com",
        password="incoming-pw",
        verified_at=verified,
        last_used_at=None,
        link_opened_at=opened,
    )

    assert result == "updated"
    assert (account.email, account.verified_at) == ("other@example.com", verified)
    assert account.link_opened_at == opened


@pytest.mark.db
@pytest.mark.parametrize(("held_opened", "expected"), [(False, "updated"), (True, "conflict")])
async def test_sync_replaces_a_never_used_row_with_one_whose_link_was_opened(
    db: AsyncSession, cipher: TokenCipher, held_opened: bool, expected: str
) -> None:
    tenant = "acme.wd5.myworkdayjobs.com"
    held = await get_or_create(db, cipher, tenant, email="jordan@example.com")
    if held_opened:
        held.link_opened_at = datetime.now(UTC) - timedelta(days=2)
    await db.flush()
    opened = datetime.now(UTC) - timedelta(days=1)

    result, account = await sync_account(
        db,
        cipher,
        tenant=tenant,
        provider=AtsProvider.WORKDAY,
        email="other@example.com",
        password="incoming-pw",
        verified_at=None,
        last_used_at=None,
        link_opened_at=opened,
    )

    assert result == expected
    assert (account.email == "other@example.com") is (expected == "updated")
