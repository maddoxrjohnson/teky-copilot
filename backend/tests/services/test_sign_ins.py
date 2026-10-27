from pathlib import Path

import pytest
from playwright.async_api import Cookie
from pydantic import SecretStr

from teky.config import Settings
from teky.ingest.tokens import TokenCipher, TokenStoreError
from teky.services.sign_ins import SignInStore


@pytest.fixture
def cipher(settings: Settings) -> TokenCipher:
    return TokenCipher(
        settings.model_copy(update={"secret_key": SecretStr("a key only these tests use")})
    )


def cookie(name: str, expires: float) -> Cookie:
    return Cookie(
        name=name,
        value=f"{name}-value",
        domain=".google.com",
        path="/",
        expires=expires,
        httpOnly=True,
        secure=True,
        sameSite="None",
    )


def test_kept_cookies_come_back_encrypted_at_rest(cipher: TokenCipher, tmp_path: Path) -> None:
    store = SignInStore(tmp_path, cipher)
    store.save("google", [cookie("SID", 4_000_000_000), cookie("NID", -1)])

    path = tmp_path / "google.enc"
    assert b"SID-value" not in path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    # A cookie that dies with the browser is no use to the next one.
    assert [c["name"] for c in store.load("google")] == ["SID"]


def test_nothing_kept_loads_as_no_cookies(cipher: TokenCipher, tmp_path: Path) -> None:
    assert SignInStore(tmp_path / "missing", cipher).load("google") == []


def test_rotate_moves_kept_sign_ins_to_the_new_key(settings: Settings, tmp_path: Path) -> None:
    old = settings.model_copy(update={"secret_key": SecretStr("the key from last year")})
    SignInStore(tmp_path, TokenCipher(old)).save("google", [cookie("SID", 4_000_000_000)])
    both = settings.model_copy(
        update={
            "secret_key": SecretStr("the key for this year"),
            "previous_secret_key": SecretStr("the key from last year"),
        }
    )
    assert SignInStore(tmp_path, TokenCipher(both)).rotate() == 1

    new_only = both.model_copy(update={"previous_secret_key": None})
    assert [c["name"] for c in SignInStore(tmp_path, TokenCipher(new_only)).load("google")] == [
        "SID"
    ]
    with pytest.raises(TokenStoreError):
        SignInStore(tmp_path, TokenCipher(old)).load("google")
