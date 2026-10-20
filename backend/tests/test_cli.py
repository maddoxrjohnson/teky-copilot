import asyncio
from pathlib import Path

import pytest
from google.oauth2.credentials import Credentials
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.cli import main
from teky.config import REPO_ROOT, Settings
from teky.db.models import Application
from teky.ingest.gmail import SCOPES, load_credentials
from teky.ingest.tokens import TokenCipher


def test_render_resume_prints_latex(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    master = REPO_ROOT / "resume/example.yaml"
    monkeypatch.setattr("sys.argv", ["teky", "render-resume", "--master", str(master)])
    main()
    tex = capsys.readouterr().out
    assert tex.startswith(r"\documentclass")
    assert tex.rstrip().endswith(r"\end{document}")


def test_auth_gmail_explains_a_missing_secret_key(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    def consent(_: Settings) -> None:
        raise AssertionError("consent must not start without a key to store its result")

    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("teky.cli.run_consent_flow", consent)
    monkeypatch.setattr("sys.argv", ["teky", "auth", "gmail"])
    with pytest.raises(SystemExit, match="TEKY_SECRET_KEY"):
        main()


@pytest.mark.db
async def test_auth_gmail_stores_the_token_encrypted(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("k")})
    granted = Credentials(  # type: ignore[no-untyped-call]
        token="access", refresh_token="refresh", client_id="c", client_secret="s", scopes=SCOPES
    )
    monkeypatch.setattr("teky.cli.get_settings", lambda: keyed)
    monkeypatch.setattr("teky.cli.run_consent_flow", lambda _: granted)
    monkeypatch.setattr("sys.argv", ["teky", "auth", "gmail"])

    # main() runs its own event loop, which can't nest inside the test's.
    await asyncio.to_thread(main)

    assert capsys.readouterr().out == "Gmail connected.\n"
    async with committed() as session:
        loaded = await load_credentials(session, TokenCipher(keyed))
    assert (loaded.token, loaded.refresh_token) == ("access", "refresh")


@pytest.mark.db
async def test_seed_demo_seeds_once(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    no_tex = settings.model_copy(
        update={
            "artifacts_dir": tmp_path,
            "tectonic_bin": str(tmp_path / "no-tectonic"),
            "resume_path": REPO_ROOT / "resume/example.yaml",
        }
    )
    monkeypatch.setattr("teky.cli.get_settings", lambda: no_tex)
    monkeypatch.setattr("sys.argv", ["teky", "seed-demo"])

    await asyncio.to_thread(main)
    await asyncio.to_thread(main)

    assert capsys.readouterr().out == "Demo data seeded.\nDemo data is already there.\n"
    async with committed() as session:
        assert await session.scalar(select(func.count()).select_from(Application)) == 5


def test_seed_demo_refuses_prod(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    prod = settings.model_copy(update={"env": "prod"})
    monkeypatch.setattr("teky.cli.get_settings", lambda: prod)
    monkeypatch.setattr("sys.argv", ["teky", "seed-demo"])
    with pytest.raises(SystemExit, match="prod"):
        main()
