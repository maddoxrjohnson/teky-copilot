import time

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import OAuthCredential
from teky.ingest.tokens import (
    Rotated,
    TokenCipher,
    TokenStoreError,
    load_token,
    rotate_tokens,
    save_token,
)
from teky.services.ats_accounts import get_or_create, reveal_password


def keyed(settings: Settings, key: str = "correct horse battery staple") -> Settings:
    return settings.model_copy(update={"secret_key": SecretStr(key)})


def test_cipher_needs_a_secret_key(settings: Settings) -> None:
    with pytest.raises(TokenStoreError, match="TEKY_SECRET_KEY"):
        TokenCipher(settings.model_copy(update={"secret_key": None}))
    with pytest.raises(TokenStoreError, match="TEKY_SECRET_KEY"):
        TokenCipher(keyed(settings, ""))
    with pytest.raises(TokenStoreError, match="at least 16 characters"):
        TokenCipher(keyed(settings, "hunter2"))


def test_cipher_round_trips_and_rejects_another_key(settings: Settings) -> None:
    blob = TokenCipher(keyed(settings)).encrypt('{"token": "abc"}')
    assert b"abc" not in blob
    assert TokenCipher(keyed(settings)).decrypt(blob) == '{"token": "abc"}'
    with pytest.raises(TokenStoreError, match="rerun `teky auth gmail`"):
        TokenCipher(keyed(settings, "some other long passphrase")).decrypt(blob)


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


def test_the_previous_key_still_decrypts_until_rotated(settings: Settings) -> None:
    old = TokenCipher(keyed(settings, "the key we started out with"))
    blob = old.encrypt("refresh-me")
    both = TokenCipher(
        keyed(settings, "a brand new secret key").model_copy(
            update={"previous_secret_key": SecretStr("the key we started out with")}
        )
    )
    assert both.decrypt(blob) == "refresh-me"

    rotated = both.rotate(blob)
    assert TokenCipher(keyed(settings, "a brand new secret key")).decrypt(rotated) == "refresh-me"
    with pytest.raises(TokenStoreError):
        old.decrypt(rotated)


def test_a_bad_previous_key_is_reported_by_name(settings: Settings) -> None:
    short = keyed(settings).model_copy(update={"previous_secret_key": SecretStr("old")})
    with pytest.raises(TokenStoreError, match="TEKY_PREVIOUS_SECRET_KEY"):
        TokenCipher(short)


@pytest.mark.db
async def test_rotating_reencrypts_every_stored_token(db: AsyncSession, settings: Settings) -> None:
    await save_token(db, TokenCipher(keyed(settings)), "gmail", "secret", ["a"])
    new = keyed(settings, "the replacement passphrase").model_copy(
        update={"previous_secret_key": SecretStr("correct horse battery staple")}
    )

    account = await get_or_create(db, TokenCipher(keyed(settings)), "acme", email="j@example.com")
    password = TokenCipher(keyed(settings)).decrypt(account.encrypted_password)

    assert await rotate_tokens(db, TokenCipher(new)) == Rotated(tokens=1, passwords=1)

    only_new = TokenCipher(keyed(settings, "the replacement passphrase"))
    assert await load_token(db, only_new, "gmail") == "secret"
    assert await reveal_password(db, only_new, account.id) == password
    with pytest.raises(TokenStoreError):
        await load_token(db, TokenCipher(keyed(settings)), "gmail")
    with pytest.raises(TokenStoreError):
        await reveal_password(db, TokenCipher(keyed(settings)), account.id)


def test_cipher_refuses_a_blob_older_than_the_ttl(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cipher = TokenCipher(keyed(settings))
    blob = cipher.encrypt("state")
    assert cipher.decrypt(blob, ttl=600) == "state"

    later = time.time() + 601
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: later)
    with pytest.raises(TokenStoreError):
        cipher.decrypt(blob, ttl=600)
    assert cipher.decrypt(blob) == "state"
