import base64
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import AtsAccount, OAuthCredential


class TokenStoreError(Exception):
    pass


MIN_KEY_CHARS = 16
_GENERATE = "Generate one with `python -c 'import secrets; print(secrets.token_urlsafe(32))'`"


def _fernet(name: str, key: SecretStr | None) -> Fernet:
    passphrase = key.get_secret_value() if key else ""
    if not passphrase.strip():
        raise TokenStoreError(
            f"{name} is not set; it encrypts OAuth tokens and ATS passwords at rest. "
            f"{_GENERATE} and put it in .env"
        )
    if len(passphrase.strip()) < MIN_KEY_CHARS:
        # Short passphrases fall to a brute force against a copy of the database.
        raise TokenStoreError(f"{name} must be at least {MIN_KEY_CHARS} characters. {_GENERATE}")
    # Hashing lets any passphrase work, where Fernet itself wants exactly 32 base64 bytes.
    digest = hashlib.sha256(passphrase.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class TokenCipher:
    def __init__(self, settings: Settings) -> None:
        keys = [_fernet("TEKY_SECRET_KEY", settings.secret_key)]
        if settings.previous_secret_key is not None:
            keys.append(_fernet("TEKY_PREVIOUS_SECRET_KEY", settings.previous_secret_key))
        # Encrypts with the first key; decrypts with any, so tokens survive until rotated.
        self._fernet = MultiFernet(keys)

    def encrypt(self, token: str) -> bytes:
        return self._fernet.encrypt(token.encode())

    def decrypt(self, blob: bytes, *, ttl: int | None = None) -> str:
        try:
            return self._fernet.decrypt(blob, ttl).decode()
        except InvalidToken as exc:
            raise TokenStoreError(
                "stored token can't be decrypted; TEKY_SECRET_KEY changed? set the old one as "
                "TEKY_PREVIOUS_SECRET_KEY and run `teky secrets rotate`, or connect Gmail again in "
                "Settings (or rerun `teky auth gmail`)"
            ) from exc

    def rotate(self, blob: bytes) -> bytes:
        try:
            return self._fernet.rotate(blob)
        except InvalidToken as exc:
            raise TokenStoreError("stored token matches neither key") from exc


@dataclass(frozen=True, slots=True)
class Rotated:
    tokens: int
    passwords: int


async def rotate_tokens(session: AsyncSession, cipher: TokenCipher) -> Rotated:
    """Re-encrypt everything the key protects: OAuth tokens and the ATS account passwords."""
    tokens = (await session.scalars(select(OAuthCredential).with_for_update())).all()
    for token in tokens:
        token.encrypted_token = cipher.rotate(token.encrypted_token)
    accounts = (await session.scalars(select(AtsAccount).with_for_update())).all()
    for account in accounts:
        account.encrypted_password = cipher.rotate(account.encrypted_password)
    return Rotated(tokens=len(tokens), passwords=len(accounts))


async def save_token(
    session: AsyncSession,
    cipher: TokenCipher,
    provider: str,
    token: str,
    scopes: Sequence[str],
    *,
    consented: bool = True,
) -> None:
    stmt = insert(OAuthCredential).values(
        provider=provider, encrypted_token=cipher.encrypt(token), scopes=list(scopes)
    )
    updates: dict[str, Any] = {
        "encrypted_token": stmt.excluded.encrypted_token,
        "scopes": stmt.excluded.scopes,
        "updated_at": func.now(),
    }
    if consented:
        updates |= {"connected_at": func.now(), "expired_at": None}
    await session.execute(
        stmt.on_conflict_do_update(index_elements=[OAuthCredential.provider], set_=updates)
    )


async def mark_expired(session: AsyncSession, provider: str) -> bool:
    """Record that the provider refused the token; False if that was already known."""
    marked = await session.scalar(
        update(OAuthCredential)
        .where(OAuthCredential.provider == provider, OAuthCredential.expired_at.is_(None))
        .values(expired_at=func.now())
        .returning(OAuthCredential.id)
    )
    return marked is not None


async def load_token(session: AsyncSession, cipher: TokenCipher, provider: str) -> str | None:
    blob = await session.scalar(
        select(OAuthCredential.encrypted_token).where(OAuthCredential.provider == provider)
    )
    return None if blob is None else cipher.decrypt(blob)


async def stored_scopes(session: AsyncSession, provider: str) -> list[str] | None:
    """What the stored token was granted, or None when there is no token."""
    stored: list[str] | None = await session.scalar(
        select(OAuthCredential.scopes).where(OAuthCredential.provider == provider)
    )
    return stored
