import re
import string
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import AtsAccount, AtsProvider, Notification
from teky.domain.enums import NotificationKind
from teky.ingest.tokens import TokenCipher
from teky.services import ats_accounts
from teky.services.ats_accounts import (
    AccountStore,
    generate_password,
    get_or_create,
    list_accounts,
    mark_fixed,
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


def test_generated_password_redraws_three_identical_characters_in_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draws = iter(["aaaB1!" + "xY2@" * 4, "aaBb1!" + "xY2@" * 4])
    monkeypatch.setattr(ats_accounts, "_draw", lambda length: next(draws))

    password = generate_password()

    assert password == "aaBb1!" + "xY2@" * 4
    assert not re.search(r"(.)\1\1", password)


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
    # rows made in one transaction share now(), so the test spaces them out
    await db.execute(
        update(AtsAccount)
        .where(AtsAccount.id == first.id)
        .values(created_at=func.now() - timedelta(minutes=1))
    )
    await db.refresh(first)
    other = await get_or_create(db, cipher, "initech.wd1.myworkdayjobs.com", email="a@example.com")
    assert first.created_at < other.created_at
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
async def test_a_taleo_login_is_kept_as_a_taleo_account(
    db: AsyncSession, cipher: TokenCipher
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")

    await store.login("textron.taleo.net", provider=AtsProvider.TALEO)

    account = await db.scalar(select(AtsAccount))
    assert account is not None
    assert account.provider == AtsProvider.TALEO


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


@pytest.mark.db
async def test_a_reset_keeps_the_new_password_and_says_so(
    db: AsyncSession, cipher: TokenCipher
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")
    tenant = "initech.wd5.myworkdayjobs.com"
    old = await store.login(tenant)
    assert await store.reset_asked(tenant)
    new = await store.new_password(tenant)
    await store.reset_done(tenant)

    login = await store.login(tenant)
    assert login.password == new != old.password
    assert login.password_reset_at is not None
    assert login.reset_failed_at is None
    [note] = await db.scalars(select(Notification))
    assert (note.kind, note.payload) == (NotificationKind.ATS_PASSWORD_RESET, {"tenant": tenant})
    assert new not in str(note.payload)

    await store.reset_failed(tenant)
    stopped = await store.login(tenant)
    assert stopped.reset_failed_at is not None
    account = await db.scalar(select(AtsAccount))
    assert account is not None
    fixed = await mark_fixed(db, account.id)
    assert fixed is not None
    assert fixed.reset_failed_at is None
    assert (await store.login(tenant)).reset_failed_at is None


@pytest.mark.db
@pytest.mark.parametrize(("signed_in_after", "expected"), [(True, "updated"), (False, "conflict")])
async def test_sync_takes_a_password_a_newer_reset_set_once_it_signed_in(
    db: AsyncSession, cipher: TokenCipher, signed_in_after: bool, expected: str
) -> None:
    tenant = "initech.wd5.myworkdayjobs.com"
    held = await get_or_create(db, cipher, tenant, email="jordan@example.com")
    held.verified_at = held.last_used_at = datetime.now(UTC) - timedelta(days=3)
    await db.flush()
    reset = datetime.now(UTC) - timedelta(hours=2)
    used = reset + timedelta(minutes=5) if signed_in_after else reset - timedelta(days=2)

    result, account = await sync_account(
        db,
        cipher,
        tenant=tenant,
        provider=AtsProvider.WORKDAY,
        email="jordan@example.com",
        password="Reset-by-the-other-1",
        verified_at=held.verified_at,
        last_used_at=used,
        password_reset_at=reset,
    )

    assert result == expected
    took = cipher.decrypt(account.encrypted_password) == "Reset-by-the-other-1"
    assert took is signed_in_after
    # Either way the other install's ask counts toward the day's one reset.
    assert account.password_reset_at == reset


@pytest.mark.db
async def test_only_one_reset_a_day_is_claimed_however_many_runs_ask(
    db: AsyncSession, cipher: TokenCipher
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")
    tenant = "initech.wd5.myworkdayjobs.com"
    await store.login(tenant)
    assert await store.reset_asked(tenant)
    assert not await store.reset_asked(tenant)
    account = await db.scalar(select(AtsAccount))
    assert account is not None
    account.password_reset_at = datetime.now(UTC) - timedelta(hours=25)
    await db.flush()
    assert await store.reset_asked(tenant)


@pytest.mark.db
async def test_claim_resend_once_a_day(db: AsyncSession, cipher: TokenCipher) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")
    tenant = "initech.wd5.myworkdayjobs.com"
    await store.login(tenant)
    assert (await store.login(tenant)).verify_resent_at is None
    assert await store.resend_asked(tenant)
    assert not await store.resend_asked(tenant)
    assert (await store.login(tenant)).verify_resent_at is not None
    account = await db.scalar(select(AtsAccount))
    assert account is not None
    account.verify_resent_at = datetime.now(UTC) - timedelta(hours=25)
    await db.flush()
    assert await store.resend_asked(tenant)
    # A reset's day is its own.
    assert (await store.login(tenant)).password_reset_at is None


@pytest.mark.db
@pytest.mark.parametrize("same_password", [True, False])
async def test_sync_keeps_the_later_verify_resent_at(
    db: AsyncSession, cipher: TokenCipher, same_password: bool
) -> None:
    tenant = "initech.wd5.myworkdayjobs.com"
    held = await get_or_create(db, cipher, tenant, email="jordan@example.com")
    mine = datetime.now(UTC) - timedelta(hours=5)
    held.verify_resent_at = mine
    await db.flush()
    password = cipher.decrypt(held.encrypted_password) if same_password else "Other-install-1"

    async def sync(resent: datetime | None) -> AtsAccount:
        _, account = await sync_account(
            db,
            cipher,
            tenant=tenant,
            provider=AtsProvider.WORKDAY,
            email="jordan@example.com",
            password=password,
            verified_at=None,
            last_used_at=None,
            verify_resent_at=resent,
        )
        return account

    # Older, or nothing: the held one stands. Newer: it counts toward the day's one click,
    # whether or not the other install's password is the one kept.
    assert (await sync(mine - timedelta(hours=3))).verify_resent_at == mine
    assert (await sync(None)).verify_resent_at == mine
    later = mine + timedelta(hours=2)
    assert (await sync(later)).verify_resent_at == later


@pytest.mark.db
async def test_a_rejected_new_password_puts_the_old_one_back(
    db: AsyncSession, cipher: TokenCipher
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")
    tenant = "initech.wd5.myworkdayjobs.com"
    old = (await store.login(tenant)).password
    await store.new_password(tenant)
    await store.reset_failed(tenant, restore=old)

    login = await store.login(tenant)
    assert login.password == old
    assert login.reset_failed_at is not None


@pytest.mark.db
async def test_a_taleo_register_is_claimed_once_a_day(
    db: AsyncSession, cipher: TokenCipher
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    store = AccountStore(sessions, cipher, "jordan@example.com")
    tenant = "textron.taleo.net"

    assert await store.held(tenant) is None
    assert await db.scalar(select(func.count()).select_from(AtsAccount)) == 0

    claimed = await store.register_claimed(tenant, provider=AtsProvider.TALEO)

    assert claimed is not None
    assert claimed.register_tried_at is not None
    assert not claimed.known
    account = await db.scalar(select(AtsAccount))
    assert account is not None
    assert account.provider == AtsProvider.TALEO
    assert account.register_tried_at is not None
    held = await store.held(tenant)
    assert held is not None
    assert held.password == claimed.password
    assert held.register_tried_at == account.register_tried_at
    assert await store.register_claimed(tenant, provider=AtsProvider.TALEO) is None
    account.register_tried_at = datetime.now(UTC) - timedelta(hours=25)
    await db.flush()
    again = await store.register_claimed(tenant, provider=AtsProvider.TALEO)
    assert again is not None
    # The stored password is kept for the next try.
    assert again.password == claimed.password


@pytest.mark.db
@pytest.mark.parametrize("same_password", [True, False])
async def test_sync_keeps_the_later_register_tried_at(
    db: AsyncSession, cipher: TokenCipher, same_password: bool
) -> None:
    tenant = "textron.taleo.net"
    held = await get_or_create(
        db, cipher, tenant, email="jordan@example.com", provider=AtsProvider.TALEO
    )
    mine = datetime.now(UTC) - timedelta(hours=5)
    held.register_tried_at = mine
    await db.flush()
    password = cipher.decrypt(held.encrypted_password) if same_password else "Other-install-1"

    async def sync(tried: datetime | None) -> AtsAccount:
        _, account = await sync_account(
            db,
            cipher,
            tenant=tenant,
            provider=AtsProvider.TALEO,
            email="jordan@example.com",
            password=password,
            verified_at=None,
            last_used_at=None,
            register_tried_at=tried,
        )
        return account

    assert (await sync(mine - timedelta(hours=3))).register_tried_at == mine
    assert (await sync(None)).register_tried_at == mine
    later = mine + timedelta(hours=2)
    assert (await sync(later)).register_tried_at == later
