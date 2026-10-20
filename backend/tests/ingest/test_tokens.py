import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import OAuthCredential
from teky.ingest.tokens import TokenCipher, TokenStoreError, load_token, save_token


def keyed(settings: Settings, key: str = "correct horse battery staple") -> Settings:
    return settings.model_copy(update={"secret_key": SecretStr(key)})


def test_cipher_needs_a_secret_key(settings: Settings) -> None:
    with pytest.raises(TokenStoreError, match="TEKY_SECRET_KEY"):
        TokenCipher(settings.model_copy(update={"secret_key": None}))
    with pytest.raises(TokenStoreError, match="TEKY_SECRET_KEY"):
        TokenCipher(keyed(settings, ""))


def test_cipher_round_trips_and_rejects_another_key(settings: Settings) -> None:
    blob = TokenCipher(keyed(settings)).encrypt('{"token": "abc"}')
    assert b"abc" not in blob
    assert TokenCipher(keyed(settings)).decrypt(blob) == '{"token": "abc"}'
    with pytest.raises(TokenStoreError, match="rerun `teky auth gmail`"):
        TokenCipher(keyed(settings, "other")).decrypt(blob)


@pytest.mark.db
async def test_saving_again_replaces_the_stored_token(db: AsyncSession, settings: Settings) -> None:
    cipher = TokenCipher(keyed(settings))
    assert await load_token(db, cipher, "gmail") is None

    await save_token(db, cipher, "gmail", "first", ["a"])
    await save_token(db, cipher, "gmail", "second", ["a", "b"])

    assert await load_token(db, cipher, "gmail") == "second"
    row = (await db.scalars(select(OAuthCredential))).one()
    assert row.scopes == ["a", "b"]
    assert b"second" not in row.encrypted_token
