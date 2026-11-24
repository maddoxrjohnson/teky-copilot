"""Candidate accounts Teky makes on ATS tenants (Workday wants one per company).

The password is generated here the first time a tenant needs an account and is stored only
encrypted, with the key that encrypts the Gmail token. It never goes into logs or events.
"""

import secrets
import string
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import structlog
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters.workday import Login
from teky.db.models import AtsAccount
from teky.domain.enums import AtsProvider
from teky.ingest.tokens import TokenCipher

log = structlog.get_logger()

PASSWORD_LENGTH = 24
# Workday's own rules want an upper, a lower, a digit and a special character; these specials
# are the ones every tenant seen so far accepts.
_SPECIALS = "!@#$%^&*-_=+?"
_POOLS = (string.ascii_uppercase, string.ascii_lowercase, string.digits, _SPECIALS)


def generate_password(length: int = PASSWORD_LENGTH) -> str:
    chars = [secrets.choice(pool) for pool in _POOLS]
    everything = "".join(_POOLS)
    chars += [secrets.choice(everything) for _ in range(length - len(chars))]
    # The required kinds would otherwise always lead.
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


async def get_or_create(
    session: AsyncSession,
    cipher: TokenCipher,
    tenant: str,
    *,
    email: str,
    provider: AtsProvider = AtsProvider.WORKDAY,
) -> AtsAccount:
    """The tenant's account, made (with a new password) the first time it's asked for."""
    await session.execute(
        insert(AtsAccount)
        .values(
            tenant=tenant,
            provider=provider,
            email=email,
            encrypted_password=cipher.encrypt(generate_password()),
        )
        .on_conflict_do_nothing(index_elements=[AtsAccount.tenant])
    )
    found = await session.execute(
        select(AtsAccount)
        .where(AtsAccount.tenant == tenant)
        .execution_options(populate_existing=True)
    )
    return found.scalar_one()


async def mark_verified(session: AsyncSession, tenant: str, now: datetime | None = None) -> None:
    await session.execute(
        update(AtsAccount)
        .where(AtsAccount.tenant == tenant, AtsAccount.verified_at.is_(None))
        .values(verified_at=now or datetime.now(UTC))
    )


async def mark_link_opened(session: AsyncSession, tenant: str, now: datetime | None = None) -> None:
    await session.execute(
        update(AtsAccount)
        .where(AtsAccount.tenant == tenant)
        .values(link_opened_at=now or datetime.now(UTC))
    )


async def mark_used(session: AsyncSession, tenant: str, now: datetime | None = None) -> None:
    # Signing in at all means Workday took the email, so it counts as verified too.
    moment = now or datetime.now(UTC)
    await mark_verified(session, tenant, moment)
    await session.execute(
        update(AtsAccount).where(AtsAccount.tenant == tenant).values(last_used_at=moment)
    )


async def list_accounts(session: AsyncSession) -> list[AtsAccount]:
    rows = await session.scalars(select(AtsAccount).order_by(AtsAccount.created_at))
    return list(rows)


async def reveal_password(
    session: AsyncSession, cipher: TokenCipher, account_id: uuid.UUID
) -> str | None:
    blob = await session.scalar(
        select(AtsAccount.encrypted_password).where(AtsAccount.id == account_id)
    )
    return None if blob is None else cipher.decrypt(blob)


SyncResult = Literal["created", "updated", "kept", "conflict"]


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    return max(a, b) if a and b else a or b


def _earlier(a: datetime | None, b: datetime | None) -> datetime | None:
    return min(a, b) if a and b else a or b


async def sync_account(
    session: AsyncSession,
    cipher: TokenCipher,
    *,
    tenant: str,
    provider: AtsProvider,
    email: str,
    password: str,
    verified_at: datetime | None,
    last_used_at: datetime | None,
    link_opened_at: datetime | None = None,
    created_at: datetime | None = None,
) -> tuple[SyncResult, AtsAccount]:
    """Merges an account another Teky install holds for the tenant. Rows are never deleted."""
    # The confirmation email is looked for from created_at on, so it keeps the harness's
    # earlier time, but never a future one.
    now = datetime.now(UTC)
    made = min(created_at, now) if created_at else now
    created = await session.scalar(
        insert(AtsAccount)
        .values(
            tenant=tenant,
            provider=provider,
            email=email,
            encrypted_password=cipher.encrypt(password),
            verified_at=verified_at,
            last_used_at=last_used_at,
            link_opened_at=link_opened_at,
            created_at=made,
        )
        .on_conflict_do_nothing(index_elements=[AtsAccount.tenant])
        .returning(AtsAccount.id)
    )
    account = (
        await session.execute(
            select(AtsAccount)
            .where(AtsAccount.tenant == tenant)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if created is not None:
        return "created", account
    if account.email == email and cipher.decrypt(account.encrypted_password) == password:
        # Verified is set once, and shown as the day it happened.
        verified = _earlier(account.verified_at, verified_at)
        used = _later(account.last_used_at, last_used_at)
        opened = _later(account.link_opened_at, link_opened_at)
        if (verified, used, opened) == (
            account.verified_at,
            account.last_used_at,
            account.link_opened_at,
        ):
            return "kept", account
        account.verified_at, account.last_used_at = verified, used
        account.link_opened_at = opened
        await session.flush()
        return "updated", account
    # get_or_create writes a row before the ATS account exists, so an unverified row may be an
    # account that was never made; a verified one is the only kind known to sign in. An opened
    # link, even a spent one, still shows the account exists with that password.
    incoming_made = verified_at is not None or link_opened_at is not None
    held_made = account.verified_at is not None or account.link_opened_at is not None
    if (verified_at is not None and account.verified_at is None) or (
        incoming_made and not held_made
    ):
        account.email = email
        account.encrypted_password = cipher.encrypt(password)
        account.verified_at, account.last_used_at = verified_at, last_used_at
        # Its link was for the password being replaced, so the other install's value stands,
        # empty or not.
        account.link_opened_at = link_opened_at
        account.created_at = made
        await session.flush()
        log.info("harness.account_replaced", tenant=tenant)
        return "updated", account
    return "conflict", account


@dataclass(frozen=True, slots=True)
class AccountStore:
    """What the Workday adapter signs in with: one short transaction per call, so nothing is
    held open while the browser works."""

    sessionmaker: async_sessionmaker[AsyncSession]
    cipher: TokenCipher
    # The profile's email, which new accounts are made with.
    email: str

    async def login(self, tenant: str) -> Login:
        async with self.sessionmaker() as session, session.begin():
            account = await get_or_create(session, self.cipher, tenant, email=self.email)
            return Login(
                tenant=tenant,
                email=account.email,
                password=self.cipher.decrypt(account.encrypted_password),
                known=(
                    account.verified_at is not None
                    or account.last_used_at is not None
                    or account.link_opened_at is not None
                ),
                created_at=account.created_at,
                link_opened_at=account.link_opened_at,
            )

    async def link_opened(self, tenant: str) -> None:
        async with self.sessionmaker() as session, session.begin():
            await mark_link_opened(session, tenant)

    async def used(self, tenant: str) -> None:
        async with self.sessionmaker() as session, session.begin():
            await mark_used(session, tenant)
