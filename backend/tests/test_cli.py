import asyncio
from pathlib import Path

import pytest
from google.oauth2.credentials import Credentials
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.cli import demo_database_url, main
from teky.config import REPO_ROOT, Settings
from teky.db.models import Application
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.ingest.gmail import SCOPES, load_credentials
from teky.ingest.tokens import TokenCipher, load_token, save_token
from teky.services.ats_accounts import get_or_create, reveal_password
from teky.services.descriptions import LEGACY_NO_DESCRIPTION
from teky.services.workflow import transition_application
from tests.factories import make_application, make_job


def test_render_resume_prints_latex(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    master = REPO_ROOT / "resume/example.yaml"
    template = REPO_ROOT / "resume/templates/default.tex.j2"
    argv = ["teky", "render-resume", "--master", str(master), "--template", str(template)]
    monkeypatch.setattr("sys.argv", argv)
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
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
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
            "demo": True,
        }
    )
    monkeypatch.setattr("teky.cli.get_settings", lambda: no_tex)
    monkeypatch.setattr("sys.argv", ["teky", "seed-demo"])

    await asyncio.to_thread(main)
    await asyncio.to_thread(main)

    assert capsys.readouterr().out == "Demo data seeded.\nDemo data is already there.\n"
    async with committed() as session:
        assert await session.scalar(select(func.count()).select_from(Application)) == 17


def test_seed_demo_refuses_prod(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    prod = settings.model_copy(update={"env": "prod"})
    monkeypatch.setattr("teky.cli.get_settings", lambda: prod)
    monkeypatch.setattr("sys.argv", ["teky", "seed-demo"])
    with pytest.raises(SystemExit, match="prod"):
        main()


def test_the_demo_gets_a_database_of_its_own(settings: Settings) -> None:
    real = settings.model_copy(update={"database_url": "postgresql+asyncpg://u:p@db:5432/teky"})
    assert demo_database_url(real) == "postgresql+asyncpg://u:p@db:5432/teky_demo"
    already = real.model_copy(update={"database_url": "postgresql+asyncpg://u:p@db/teky_demo"})
    assert demo_database_url(already).endswith("/teky_demo")


def test_rotate_needs_the_previous_key(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "secrets", "rotate"])
    with pytest.raises(SystemExit, match="TEKY_PREVIOUS_SECRET_KEY"):
        main()


@pytest.mark.db
async def test_rotate_reencrypts_stored_tokens(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = settings.model_copy(update={"secret_key": SecretStr("the key from last year")})
    async with committed() as session, session.begin():
        await save_token(session, TokenCipher(old), "gmail", "refresh", ["scope"])
        account = await get_or_create(session, TokenCipher(old), "acme", email="j@example.com")
        password = TokenCipher(old).decrypt(account.encrypted_password)
    new = settings.model_copy(
        update={
            "secret_key": SecretStr("the key for this year"),
            "previous_secret_key": SecretStr("the key from last year"),
        }
    )
    monkeypatch.setattr("teky.cli.get_settings", lambda: new)
    monkeypatch.setattr("sys.argv", ["teky", "secrets", "rotate"])

    await asyncio.to_thread(main)

    assert capsys.readouterr().out.startswith(
        "Re-encrypted 1 stored token, 1 ATS password and 0 kept sign-ins."
    )
    only_new = new.model_copy(update={"previous_secret_key": None})
    async with committed() as session:
        assert await load_token(session, TokenCipher(only_new), "gmail") == "refresh"
        assert await reveal_password(session, TokenCipher(only_new), account.id) == password


@pytest.mark.db
async def test_repair_withdraws_platform_applications_once(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        job = await make_job(session, fit_score=0.8)
        app = await make_application(
            session, job, ApplicationStatus.MATCHED, channel=ApplicationChannel.COPILOT
        )
        await transition_application(
            session, app, ApplicationStatus.NEEDS_HUMAN, reason=LEGACY_NO_DESCRIPTION
        )
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "repair", "platform-applications"])

    await asyncio.to_thread(main)
    await asyncio.to_thread(main)

    assert capsys.readouterr().out == (
        "Withdrew 1 application that had no job description; their jobs now wait for one on the "
        "Jobs page.\nNothing to repair.\n"
    )
    async with committed() as session:
        status = await session.scalar(select(Application.status).where(Application.id == app.id))
    assert status is ApplicationStatus.WITHDRAWN


@pytest.mark.db
async def test_sources_report_prints_a_table_and_the_overlap(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        await make_job(session, fit_score=0.9)
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "sources-report", "--weeks", "2"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["week", "source", "via", "new", "passed", "fit>=0.6"]
    assert any(line.split()[1:3] == ["greenhouse", "alert"] for line in out[1:-2])
    assert out[-1] == "0 of 1 alert jobs in this window were also found by a board poll."
