import base64
import hashlib
from collections.abc import Sequence

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import OAuthCredential


class TokenStoreError(Exception):
    pass


class TokenCipher:
    def __init__(self, settings: Settings) -> None:
        if settings.secret_key is None or not settings.secret_key.get_secret_value():
            raise TokenStoreError(
                "TEKY_SECRET_KEY is not set; it encrypts OAuth tokens at rest. Generate one with "
                "`python -c 'import secrets; print(secrets.token_urlsafe(32))'` and put it in .env"
            )
        # Hashing lets any passphrase work, where Fernet itself wants exactly 32 base64 bytes.
        digest = hashlib.sha256(settings.secret_key.get_secret_value().encode()).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt(self, token: str) -> bytes:
        return self._fernet.encrypt(token.encode())

    def decrypt(self, blob: bytes) -> str:
        try:
            return self._fernet.decrypt(blob).decode()
        except InvalidToken as exc:
            raise TokenStoreError(
                "stored token can't be decrypted; TEKY_SECRET_KEY changed? rerun `teky auth gmail`"
            ) from exc


async def save_token(
    session: AsyncSession, cipher: TokenCipher, provider: str, token: str, scopes: Sequence[str]
) -> None:
    stmt = insert(OAuthCredential).values(
        provider=provider, encrypted_token=cipher.encrypt(token), scopes=list(scopes)
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[OAuthCredential.provider],
            set_={
                "encrypted_token": stmt.excluded.encrypted_token,
                "scopes": stmt.excluded.scopes,
                "updated_at": func.now(),
            },
        )
    )


async def load_token(session: AsyncSession, cipher: TokenCipher, provider: str) -> str | None:
    blob = await session.scalar(
        select(OAuthCredential.encrypted_token).where(OAuthCredential.provider == provider)
    )
    return None if blob is None else cipher.decrypt(blob)


async def has_token(session: AsyncSession, provider: str) -> bool:
    stored = await session.scalar(
        select(OAuthCredential.provider).where(OAuthCredential.provider == provider)
    )
    return stored is not None
