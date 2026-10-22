import string

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import AtsAccount
from teky.ingest.tokens import TokenCipher
from teky.services.ats_accounts import (
    AccountStore,
    generate_password,
    get_or_create,
    list_accounts,
    reveal_password,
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
