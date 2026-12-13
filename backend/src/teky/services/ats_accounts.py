"""Candidate accounts Teky makes on ATS tenants (Workday wants one per company).

The password is generated here the first time a tenant needs an account and is stored only
encrypted, with the key that encrypts the Gmail token. It never goes into logs or events.
"""

import re
import secrets
import string
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters.workday import Login
from teky.apply.adapters.workday_sign_in import REGISTER_EVERY, RESEND_EVERY, RESET_EVERY
from teky.db.models import AtsAccount
from teky.domain.enums import AtsProvider, NotificationKind
from teky.ingest.tokens import TokenCipher
from teky.services.notifications.outbox import notify

log = structlog.get_logger()

PASSWORD_LENGTH = 24
# Workday's own rules want an upper, a lower, a digit and a special character; these specials
# are the ones every tenant seen so far accepts.
_SPECIALS = "!@#$%^&*-_=+?"
_TRIPLE = re.compile(r"(.)\1\1")
_POOLS = (string.ascii_uppercase, string.ascii_lowercase, string.digits, _SPECIALS)


def generate_password(length: int = PASSWORD_LENGTH) -> str:
    # Taleo refuses three identical characters in a row, about 1 draw in 250.
    while _TRIPLE.search(password := _draw(length)):
        pass
    return password


def _draw(length: int) -> str:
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


async def claim_reset(session: AsyncSession, tenant: str, now: datetime | None = None) -> bool:
    """Takes the tenant's one reset of the day; False when another run already took it, so
    two runs at once never both ask."""
    moment = now or datetime.now(UTC)
    claimed = await session.scalar(
        update(AtsAccount)
        .where(
            AtsAccount.tenant == tenant,
            or_(
                AtsAccount.password_reset_at.is_(None),
                AtsAccount.password_reset_at <= moment - RESET_EVERY,
            ),
        )
        .values(password_reset_at=moment)
        .returning(AtsAccount.id)
    )
    return claimed is not None


async def claim_resend(session: AsyncSession, tenant: str, now: datetime | None = None) -> bool:
    """Takes the tenant's one Resend Account Verification click of the day; False when another
    run already took it."""
    moment = now or datetime.now(UTC)
    claimed = await session.scalar(
        update(AtsAccount)
        .where(
            AtsAccount.tenant == tenant,
            or_(
                AtsAccount.verify_resent_at.is_(None),
                AtsAccount.verify_resent_at <= moment - RESEND_EVERY,
            ),
        )
        .values(verify_resent_at=moment)
        .returning(AtsAccount.id)
    )
    return claimed is not None


async def claim_register(session: AsyncSession, tenant: str, now: datetime | None = None) -> bool:
    """Takes the tenant's one Taleo Register press of the day; False when another run already
    took it."""
    moment = now or datetime.now(UTC)
    claimed = await session.scalar(
        update(AtsAccount)
        .where(
            AtsAccount.tenant == tenant,
            or_(
                AtsAccount.register_tried_at.is_(None),
                AtsAccount.register_tried_at <= moment - REGISTER_EVERY,
            ),
        )
        .values(register_tried_at=moment)
        .returning(AtsAccount.id)
    )
    return claimed is not None


async def replace_password(session: AsyncSession, cipher: TokenCipher, tenant: str) -> str:
    """A new password for the tenant's account, kept in place of the old one before the ATS
    is sent it: once sent, it may be the only one that works."""
    password = generate_password()
    await session.execute(
        update(AtsAccount)
        .where(AtsAccount.tenant == tenant)
        .values(encrypted_password=cipher.encrypt(password))
    )
    return password


async def mark_reset_failed(
    session: AsyncSession,
    tenant: str,
    now: datetime | None = None,
    *,
    restore: bytes | None = None,
) -> None:
    values: dict[str, object] = {"reset_failed_at": now or datetime.now(UTC)}
    if restore is not None:
        values["encrypted_password"] = restore
    await session.execute(update(AtsAccount).where(AtsAccount.tenant == tenant).values(**values))


async def mark_fixed(session: AsyncSession, account_id: uuid.UUID) -> AtsAccount | None:
    """A person sorted out the account a reset didn't, so Teky may sign in there again."""
    account = await session.get(AtsAccount, account_id)
    if account is not None:
        account.reset_failed_at = None
        await session.flush()
    return account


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
    password_reset_at: datetime | None = None,
    verify_resent_at: datetime | None = None,
    register_tried_at: datetime | None = None,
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
            password_reset_at=password_reset_at,
            verify_resent_at=verify_resent_at,
            register_tried_at=register_tried_at,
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
        reset = _later(account.password_reset_at, password_reset_at)
        resent = _later(account.verify_resent_at, verify_resent_at)
        tried = _later(account.register_tried_at, register_tried_at)
        if (verified, used, opened, reset, resent, tried) == (
            account.verified_at,
            account.last_used_at,
            account.link_opened_at,
            account.password_reset_at,
            account.verify_resent_at,
            account.register_tried_at,
        ):
            return "kept", account
        account.verified_at, account.last_used_at = verified, used
        account.link_opened_at, account.password_reset_at = opened, reset
        account.verify_resent_at, account.register_tried_at = resent, tried
        await session.flush()
        return "updated", account
    # get_or_create writes a row before the ATS account exists, so an unverified row may be an
    # account that was never made; a verified one is the only kind known to sign in. An opened
    # link, even a spent one, still shows the account exists with that password.
    incoming_made = verified_at is not None or link_opened_at is not None
    held_made = account.verified_at is not None or account.link_opened_at is not None
    # A reset replaced the password the ATS has; signing in after it proves the new one.
    reset_newer = (
        password_reset_at is not None
        and last_used_at is not None
        and last_used_at >= password_reset_at
        and (account.password_reset_at is None or password_reset_at > account.password_reset_at)
    )
    if (
        (verified_at is not None and account.verified_at is None)
        or (incoming_made and not held_made)
        or reset_newer
    ):
        account.email = email
        account.encrypted_password = cipher.encrypt(password)
        account.verified_at, account.last_used_at = verified_at, last_used_at
        # Its link was for the password being replaced, so the other install's value stands,
        # empty or not.
        account.link_opened_at = link_opened_at
        account.password_reset_at = _later(account.password_reset_at, password_reset_at)
        account.verify_resent_at = _later(account.verify_resent_at, verify_resent_at)
        account.register_tried_at = _later(account.register_tried_at, register_tried_at)
        account.created_at = made
        await session.flush()
        log.info("harness.account_replaced", tenant=tenant)
        return "updated", account
    # Either side's ask counts toward the once-a-day limit, whichever password is kept.
    reset = _later(account.password_reset_at, password_reset_at)
    resent = _later(account.verify_resent_at, verify_resent_at)
    tried = _later(account.register_tried_at, register_tried_at)
    if (reset, resent, tried) != (
        account.password_reset_at,
        account.verify_resent_at,
        account.register_tried_at,
    ):
        account.password_reset_at, account.verify_resent_at = reset, resent
        account.register_tried_at = tried
        await session.flush()
    return "conflict", account


@dataclass(frozen=True, slots=True)
class AccountStore:
    """What the Workday adapter signs in with: one short transaction per call, so nothing is
    held open while the browser works."""

    sessionmaker: async_sessionmaker[AsyncSession]
    cipher: TokenCipher
    # The email new accounts are made with: TEKY_ATS_ACCOUNT_EMAIL, else the profile's.
    email: str

    def _login(self, account: AtsAccount) -> Login:
        return Login(
            tenant=account.tenant,
            email=account.email,
            password=self.cipher.decrypt(account.encrypted_password),
            known=(
                account.verified_at is not None
                or account.last_used_at is not None
                or account.link_opened_at is not None
            ),
            created_at=account.created_at,
            link_opened_at=account.link_opened_at,
            password_reset_at=account.password_reset_at,
            verify_resent_at=account.verify_resent_at,
            reset_failed_at=account.reset_failed_at,
            register_tried_at=account.register_tried_at,
        )

    async def login(self, tenant: str, *, provider: AtsProvider = AtsProvider.WORKDAY) -> Login:
        async with self.sessionmaker() as session, session.begin():
            account = await get_or_create(
                session, self.cipher, tenant, email=self.email, provider=provider
            )
            return self._login(account)

    async def held(self, tenant: str) -> Login | None:
        async with self.sessionmaker() as session, session.begin():
            account = await session.scalar(select(AtsAccount).where(AtsAccount.tenant == tenant))
            return None if account is None else self._login(account)

    async def register_claimed(
        self, tenant: str, *, provider: AtsProvider = AtsProvider.WORKDAY
    ) -> Login | None:
        # One transaction, so the row and its password are kept before the claim is.
        async with self.sessionmaker() as session, session.begin():
            await get_or_create(session, self.cipher, tenant, email=self.email, provider=provider)
            if not await claim_register(session, tenant):
                return None
            account = await session.scalar(
                select(AtsAccount)
                .where(AtsAccount.tenant == tenant)
                .execution_options(populate_existing=True)
            )
            assert account is not None
            return self._login(account)

    async def link_opened(self, tenant: str) -> None:
        async with self.sessionmaker() as session, session.begin():
            await mark_link_opened(session, tenant)

    async def used(self, tenant: str) -> None:
        async with self.sessionmaker() as session, session.begin():
            await mark_used(session, tenant)

    async def reset_asked(self, tenant: str) -> bool:
        async with self.sessionmaker() as session, session.begin():
            return await claim_reset(session, tenant)

    async def resend_asked(self, tenant: str) -> bool:
        async with self.sessionmaker() as session, session.begin():
            return await claim_resend(session, tenant)

    async def new_password(self, tenant: str) -> str:
        async with self.sessionmaker() as session, session.begin():
            return await replace_password(session, self.cipher, tenant)

    async def reset_done(self, tenant: str) -> None:
        async with self.sessionmaker() as session, session.begin():
            # The new password replaced the person's own on that site, so they hear of it.
            await notify(session, NotificationKind.ATS_PASSWORD_RESET, {"tenant": tenant})

    async def reset_failed(self, tenant: str, *, restore: str | None = None) -> None:
        async with self.sessionmaker() as session, session.begin():
            blob = None if restore is None else self.cipher.encrypt(restore)
            await mark_reset_failed(session, tenant, restore=blob)
