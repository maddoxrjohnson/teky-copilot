import asyncio
import io
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from google.oauth2.credentials import Credentials
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.cli import demo_database_url, main, running_job_ids
from teky.config import REPO_ROOT, Settings
from teky.db.models import Application, Job, JobSourceRecord
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    DescriptionSource,
    EntityType,
    RatingSource,
    RatingVerdict,
)
from teky.ingest.gmail import SCOPES, load_credentials
from teky.ingest.tokens import TokenCipher, load_token, save_token
from teky.services import practice_report
from teky.services.ats_accounts import get_or_create, reveal_password
from teky.services.descriptions import LEGACY_NO_DESCRIPTION
from teky.services.events import record_event
from teky.services.notifications import LogNotifier, Message, Notifier
from teky.services.ratings import save_rating
from teky.services.source_report import FILLABLE_ATS_NAMES
from teky.services.workflow import transition_application
from tests.factories import DESCRIPTION, make_application, make_job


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


@pytest.mark.db
async def test_sources_metric_prints_rows_and_one_metric_line(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        await make_job(session, fit_score=0.9)
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "sources-metric"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["pool", "source", "via", "jobs", "company_page", "fillable_ats"]
    assert "stored score" in out[-2]
    assert out[-1] == "metric: 1.0"


@pytest.mark.db
async def test_descriptions_metric_prints_one_metric_line(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        await make_job(session, fit_score=0.9, description=DESCRIPTION)
        await make_job(session, fit_score=0.9)
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "descriptions-metric"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("good-fit jobs: 2, with a real description: 1 (min_fit=")
    assert out[-1] == "metric: 0.500"


@pytest.mark.db
async def test_sources_metric_prints_the_quinn_pool_line(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        job = await make_job(session, fit_score=0.0)
        await session.execute(
            update(JobSourceRecord)
            .where(JobSourceRecord.job_id == job.id)
            .values(raw={"practice_pool": "quinn"})
        )
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "sources-metric"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    assert out[0].split()[3] == "jobs"
    footer = " ".join(out)
    assert "Among the jobs in a row, fillable_ats counts those whose apply link is on a" in footer
    assert "company_page those on any company page" in footer
    assert "quinn pool per 7 days: new 1.0, company_page 1.0, fillable_ats 1.0" in out
    assert out[-1] == "metric: 0.0"


@pytest.mark.db
async def test_sources_metric_flags_a_pool_with_no_ingest_in_the_window(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stale = datetime.now(UTC) - timedelta(days=10)
    fresh = datetime.now(UTC) - timedelta(hours=1)
    async with committed() as session, session.begin():
        user_job = await make_job(session, fit_score=0.9)
        await session.execute(
            update(JobSourceRecord)
            .where(JobSourceRecord.job_id == user_job.id)
            .values(seen_at=fresh)
        )
        quinn_job = await make_job(session, fit_score=0.0)
        await session.execute(
            update(JobSourceRecord)
            .where(JobSourceRecord.job_id == quinn_job.id)
            .values(raw={"practice_pool": "quinn"}, seen_at=stale)
        )
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "sources-metric"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    (line,) = [x for x in out if x.startswith("newest seen_at:")]
    assert f"user {fresh:%Y-%m-%d %H:%M}," in line
    assert "no ingest in window" not in line.split("quinn")[0]
    assert f"quinn {stale:%Y-%m-%d %H:%M} (no ingest in window)" in line
    assert out[-1].startswith("metric:")


@pytest.mark.db
async def test_sources_metric_says_none_for_a_pool_with_no_rows(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        await make_job(session, fit_score=0.9)
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "sources-metric"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    (line,) = [x for x in out if x.startswith("newest seen_at:")]
    assert "quinn none (no ingest in window)" in line
    assert "user none" not in line


@pytest.mark.db
async def test_sources_metric_since_with_offset_is_shown_in_utc(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        await make_job(session, fit_score=0.9)
    since = (datetime.now(UTC) - timedelta(days=2)).astimezone(timezone(timedelta(hours=-5)))
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr(
        "sys.argv", ["teky", "sources-metric", "--since", since.isoformat(timespec="minutes")]
    )

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    assert f"window {since.astimezone(UTC):%Y-%m-%d %H:%M}.." in out[-2]
    assert all(name in " ".join(out) for name in FILLABLE_ATS_NAMES)
    assert out[-1] == "metric: 1.0"


@pytest.mark.db
@pytest.mark.parametrize(
    "case",
    [
        ([], None, 0, ""),
        (["rescore:x", "prepare:abc"], None, 3, "preparing application abc\n"),
        ([], timedelta(minutes=5), 3, "the dashboard was used in the last 15 minutes\n"),
    ],
)
async def test_busy_exits_3_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
    case: tuple[list[str], timedelta | None, int, str],
) -> None:
    job_ids, web_ago, status, out = case

    async def in_progress(_: Settings) -> list[str]:
        return job_ids

    async def web_active(_: Settings) -> datetime | None:
        return None if web_ago is None else datetime.now(UTC) - web_ago

    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("teky.cli._in_progress_job_ids", in_progress)
    monkeypatch.setattr("teky.cli._web_active_at", web_active)
    monkeypatch.setattr("sys.argv", ["teky", "busy"])

    try:
        await asyncio.to_thread(main)
        exited = 0
    except SystemExit as exc:
        exited = int(exc.code or 0)

    assert (exited, capsys.readouterr().out) == (status, out)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[Message] = []

    async def send(self, message: Message) -> None:
        self.sent.append(message)


def use_notifier(monkeypatch: pytest.MonkeyPatch, notifier: Notifier | None) -> None:
    @asynccontextmanager
    async def open_notifier(*_: object) -> AsyncIterator[Notifier | None]:
        yield notifier

    monkeypatch.setattr("teky.cli.open_notifier", open_notifier)


def test_send_note_mails_stdin_as_text_and_escaped_html(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    notifier = FakeNotifier()
    use_notifier(monkeypatch, notifier)
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "send-note", "--subject", "Lanes: 2 landed"])
    monkeypatch.setattr("sys.stdin", io.StringIO("# Lanes\n**a** <b> & c\n"))

    main()

    assert notifier.sent == [
        Message(
            subject="Lanes: 2 landed",
            text="# Lanes\n**a** <b> & c\n",
            html="<pre># Lanes\n**a** &lt;b&gt; &amp; c\n</pre>",
        )
    ]


@pytest.mark.parametrize("notifier", [None, LogNotifier()])
def test_send_note_fails_without_a_gmail_to_send_from(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, notifier: Notifier | None
) -> None:
    use_notifier(monkeypatch, notifier)
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "send-note", "--subject", "x"])
    monkeypatch.setattr("sys.stdin", io.StringIO("body\n"))

    with pytest.raises(SystemExit, match="send-note: no Gmail to send from"):
        main()


def test_send_note_refuses_an_empty_body(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    notifier = FakeNotifier()
    use_notifier(monkeypatch, notifier)
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "send-note", "--subject", "x"])
    monkeypatch.setattr("sys.stdin", io.StringIO("  \n"))

    with pytest.raises(SystemExit, match="nothing to send"):
        main()
    assert notifier.sent == []


class FakeRedis:
    def __init__(self, *keys: str) -> None:
        self.keys = {key.encode() for key in keys}

    async def scan_iter(self, match: str) -> AsyncIterator[bytes]:
        for key in self.keys:
            if key.decode().startswith(match.removesuffix("*")):
                yield key

    async def exists(self, key: str) -> int:
        return int(key.encode() in self.keys)


async def test_a_finished_cron_jobs_lingering_in_progress_key_isnt_running() -> None:
    redis = FakeRedis(
        "arq:in-progress:cron:send_outreach:1",
        "arq:in-progress:prepare:abc",
        "arq:job:prepare:abc",
        "arq:job:submit:queued-not-started",
    )
    assert await running_job_ids(redis) == ["prepare:abc"]  # type: ignore[arg-type]


@pytest.mark.parametrize("step", [["run"], ["prepare", "00000000-0000-0000-0000-000000000001"]])
def test_practice_refuses_to_prepare_unless_dry_run_is_on(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, step: list[str]
) -> None:
    live = settings.model_copy(update={"apply_dry_run": False})

    async def never(*_: object, **__: object) -> None:
        raise AssertionError("nothing may be prepared with dry run off")

    monkeypatch.setattr("teky.cli.get_settings", lambda: live)
    monkeypatch.setattr("teky.cli.prepare_application", never)
    monkeypatch.setattr("teky.cli.tailor", never)
    monkeypatch.setattr("sys.argv", ["teky", "practice", *step])
    with pytest.raises(SystemExit, match="TEKY_APPLY_DRY_RUN"):
        main()


@pytest.mark.parametrize("flags", [["--real"], ["--json"]])
def test_practice_report_refuses_real_or_json_alone(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, flags: list[str]
) -> None:
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "report", *flags])
    with pytest.raises(SystemExit, match="--real --json"):
        main()


@pytest.mark.db
async def test_practice_report_real_json_prints_stuck_real_apps_read_only(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    async with committed() as session, session.begin():
        stuck = await make_application(session, status=ApplicationStatus.FAILED)
        stuck.failure_reason = "submitting failed: TimeoutError"
        await make_application(session, status=ApplicationStatus.SUBMITTED)
    hosted = settings.model_copy(
        update={"practice_dir": tmp_path / "practice", "apply_dry_run": False}
    )
    read_only: list[str] = []
    collect = practice_report.collect

    async def watched(session: AsyncSession, **kw: bool) -> Any:
        read_only.append(str(await session.scalar(text("show transaction_read_only"))))
        return await collect(session, **kw)

    monkeypatch.setattr("teky.cli.get_settings", lambda: hosted)
    monkeypatch.setattr("teky.cli.practice_report.collect", watched)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "report", "--real", "--json"])

    await asyncio.to_thread(main)

    out = json.loads(capsys.readouterr().out)
    assert (out["profile"], out["apps"]) == (True, 1)
    [cluster] = out["clusters"]
    assert cluster["app_ids"] == [str(stuck.id)]
    assert cluster["jobs"][0]["company"] == "Acme"
    assert read_only == ["on"]
    assert not (tmp_path / "practice").exists()


@pytest.mark.db
async def test_practice_report_real_json_says_when_there_is_no_profile(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    fresh = settings.model_copy(update={"profile_path": tmp_path / "profile.yaml"})
    monkeypatch.setattr("teky.cli.get_settings", lambda: fresh)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "report", "--real", "--json"])

    await asyncio.to_thread(main)

    assert json.loads(capsys.readouterr().out) == {"profile": False, "apps": 0, "clusters": []}


@pytest.mark.db
async def test_practice_report_without_flags_still_writes_the_scoreboard(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    practising = settings.model_copy(update={"practice_dir": tmp_path / "practice"})
    monkeypatch.setattr("teky.cli.get_settings", lambda: practising)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "report"])

    await asyncio.to_thread(main)

    assert (tmp_path / "practice" / "scoreboard.json").exists()


@pytest.mark.db
async def test_practice_prepare_refuses_a_real_application(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
) -> None:
    async with committed() as session, session.begin():
        real = await make_application(session, status=ApplicationStatus.NEEDS_HUMAN)

    async def never(*_: object, **__: object) -> None:
        raise AssertionError("a real application must not be prepared as practice")

    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("teky.cli.create_llm", lambda _: None)
    monkeypatch.setattr("teky.cli.prepare_application", never)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "prepare", str(real.id)])
    with pytest.raises(SystemExit, match=str(real.id)):
        await asyncio.to_thread(main)


@pytest.mark.db
async def test_practice_run_picks_then_tailors_and_prepares_through_the_worker(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        job = await make_job(session, description=DESCRIPTION)
    calls: list[tuple[str, str]] = []

    # The worker's tasks run on main's own event loop, so they use the sessions it made.
    async def tailored(ctx: dict[str, Any], app_id: str) -> None:
        assert ctx["redis"] is None
        calls.append(("tailor", app_id))
        async with ctx["sessionmaker"]() as session, session.begin():
            app = await session.get_one(Application, uuid.UUID(app_id))
            await transition_application(session, app, ApplicationStatus.TAILORED)

    async def prepared(ctx: dict[str, Any], app_id: str) -> None:
        calls.append(("prepare", app_id))
        async with ctx["sessionmaker"]() as session, session.begin():
            app = await session.get_one(Application, uuid.UUID(app_id))
            await transition_application(
                session, app, ApplicationStatus.NEEDS_HUMAN, reason="unknown question"
            )

    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("teky.cli.create_llm", lambda _: None)
    monkeypatch.setattr("teky.cli.tailor", tailored)
    monkeypatch.setattr("teky.cli.prepare_application", prepared)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "run", "--n", "3"])

    await asyncio.to_thread(main)

    async with committed() as session:
        app = await session.scalar(select(Application).where(Application.job_id == job.id))
    assert app is not None
    assert app.practice
    assert calls == [("tailor", str(app.id)), ("prepare", str(app.id))]
    out = capsys.readouterr().out
    assert f"picked {app.id}  Acme  unknown  boards.greenhouse.io" in out
    assert f"{app.id}  unknown  needs_human  unknown question" in out


@pytest.mark.db
async def test_practice_prepare_after_fix_passes_the_head_commit(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    app_id = uuid.uuid4()
    seen: list[tuple[list[uuid.UUID], str | None]] = []

    async def prepare_again(
        _: object, ids: list[uuid.UUID], *, after_fix: str | None = None, **__: object
    ) -> tuple[list[object], list[uuid.UUID]]:
        seen.append((ids, after_fix))
        return [], []

    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("teky.cli.create_llm", lambda _: None)
    monkeypatch.setattr("teky.cli.head_sha", lambda: "abc123")
    monkeypatch.setattr("teky.cli.practice.prepare_again", prepare_again)
    for argv, sha in (([], None), (["--after-fix"], "abc123")):
        monkeypatch.setattr("sys.argv", ["teky", "practice", "prepare", *argv, str(app_id)])
        await asyncio.to_thread(main)
        assert seen.pop() == ([app_id], sha)


@pytest.mark.db
async def test_ratings_eval_prints_bands_and_one_metric(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        for score, verdict in ((0.9, RatingVerdict.YES), (0.2, RatingVerdict.NO)):
            job = await make_job(session, fit_score=score)
            await save_rating(
                session,
                job.id,
                verdict=verdict,
                reason=None,
                source=RatingSource.MANUAL,
                now=datetime.now(UTC),
            )
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "ratings-eval"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["band", "n", "yes", "maybe", "no", "agree"]
    assert [line.split()[0] for line in out[1:4]] == ["high", "middle", "low"]
    assert out[-2] == "by source: manual 2, applied 0, dismissed 0"
    assert out[-1] == "metric: 1.000"


@pytest.mark.db
async def test_ratings_eval_prints_why_rated_jobs_are_left_out(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        for score, verdict in ((0.9, RatingVerdict.YES), (0.2, RatingVerdict.NO)):
            job = await make_job(session, fit_score=score)
            await save_rating(
                session,
                job.id,
                verdict=verdict,
                reason=None,
                source=RatingSource.MANUAL,
                now=datetime.now(UTC),
            )
        snippet = await make_job(session, fit_score=0.7, description="x" * 499 + "\u2026")
        snippet.fit_provisional = True
        snippet.description_source = DescriptionSource.SNIPPET
        await save_rating(
            session,
            snippet.id,
            verdict=RatingVerdict.YES,
            reason=None,
            source=RatingSource.MANUAL,
            now=datetime.now(UTC),
        )
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "ratings-eval"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out.splitlines()
    assert out.count("left out: 1 waiting for a description (only a snippet)") == 1
    assert out[-2].startswith("by source:")


@pytest.mark.db
async def test_reprefilter_is_a_dry_run_until_applied(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        job = await make_job(session, fit_score=0.8)
        job.location = "Berlin"
        app = await make_application(session, job, ApplicationStatus.NEEDS_HUMAN)
        for city in ("Denver, CO", "Seattle, WA"):
            other = await make_job(session, f"Engineer {city}", fit_score=0.7)
            other.location = city
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)

    async def stored() -> float | None:
        async with committed() as session:
            return (await session.get_one(Job, job.id)).fit_score

    monkeypatch.setattr("sys.argv", ["teky", "reprefilter"])
    await asyncio.to_thread(main)
    out = capsys.readouterr().out
    assert "would zero 3 jobs" in out
    assert "  2  not in the preferred locations" in out
    assert "  1  outside the US" in out
    assert str(app.id) in out
    assert await stored() == 0.8

    monkeypatch.setattr("sys.argv", ["teky", "reprefilter", "--apply"])
    await asyncio.to_thread(main)
    assert await stored() == 0.0


@pytest.mark.db
async def test_ratings_eval_examples_prints_the_disagreements(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        low = await make_job(session, "Low Yes Role", fit_score=0.1)
        record_event(
            session,
            EntityType.JOB,
            low.id,
            "fit_scored",
            {"score": 0.1, "reasons": ["Wrong stack"]},
        )
        high = await make_job(session, "High No Role", fit_score=0.9)
        for job, verdict, reason in (
            (low, RatingVerdict.YES, "Loved it"),
            (high, RatingVerdict.NO, None),
        ):
            await save_rating(
                session,
                job.id,
                verdict=verdict,
                reason=reason,
                source=RatingSource.MANUAL,
                now=datetime.now(UTC),
            )
        low_id = low.id
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "ratings-eval", "--examples", "3"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out
    yes_title, no_title = "rated yes, scored low", "rated no, scored high"
    assert out.index("metric:") < out.index(yes_title) < out.index(no_title)
    yes_part, no_part = out.split(no_title)
    assert str(low_id) in yes_part
    for expected in ("0.10", "Low Yes Role", "Acme", "reason: Loved it", "scored: Wrong stack"):
        assert expected in yes_part
    assert "High No Role" in no_part
    assert "Low Yes Role" not in no_part


@pytest.mark.db
async def test_ratings_eval_examples_print_red_flags_uncapped_and_none(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        low = await make_job(session, "Low Yes Role", fit_score=0.1)
        record_event(
            session,
            EntityType.JOB,
            low.id,
            "fit_scored",
            {
                "score": 0.1,
                "reasons": ["Right stack"],
                "red_flags": ["part-time role"],
                "uncapped": 0.8,
            },
        )
        await save_rating(
            session,
            low.id,
            verdict=RatingVerdict.YES,
            reason=None,
            source=RatingSource.MANUAL,
            now=datetime.now(UTC),
        )
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "ratings-eval", "--examples", "3"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out
    yes_part, no_part = out.split("rated no, scored high")
    no_part = no_part.split("rated yes, scored middle")[0]
    assert "uncapped 0.80" in yes_part
    assert "flags: part-time role" in yes_part
    assert "(none)" in no_part


@pytest.mark.db
async def test_ratings_eval_examples_print_middle_band_and_one_line_flags(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with committed() as session, session.begin():
        middle = await make_job(session, "Middle Yes Role", fit_score=0.45)
        record_event(
            session,
            EntityType.JOB,
            middle.id,
            "fit_scored",
            {"score": 0.45, "reasons": ["Right\nstack"], "red_flags": ["part-time\nrole"]},
        )
        await save_rating(
            session,
            middle.id,
            verdict=RatingVerdict.YES,
            reason=None,
            source=RatingSource.MANUAL,
            now=datetime.now(UTC),
        )
    monkeypatch.setattr("teky.cli.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["teky", "ratings-eval", "--examples", "3"])

    await asyncio.to_thread(main)

    out = capsys.readouterr().out
    yes_title, no_title = "rated yes, scored middle", "rated no, scored middle"
    assert out.index("rated no, scored high") < out.index(yes_title) < out.index(no_title)
    yes_part, no_part = out.split(no_title)
    head = next(line for line in yes_part.splitlines() if "Middle Yes Role" in line)
    assert "(middle)" in head
    assert "flags: part-time role" in yes_part
    assert "scored: Right stack" in yes_part
    assert not any(line.startswith("role") for line in out.splitlines())
    assert "(none)" in no_part


def _harness(settings: Settings, **changes: object) -> Settings:
    update = {"gmail_readonly": True, "apply_dry_run": True, "practice_persona": "sam", **changes}
    return settings.model_copy(update=update)


SEED_JSON = json.dumps(
    [
        {
            "apply_url": "https://boards.greenhouse.io/seedco/jobs/7",
            "company": "Seedco",
            "title": "Analyst",
            "hosted_app_id": "00000000-0000-0000-0000-000000000007",
            "closed": False,
            "extra": "ignored",
        },
        {
            "apply_url": "https://jobs.lever.co/gone/1",
            "company": "Gone",
            "title": "Analyst",
            "closed": True,
        },
        {"apply_url": "https://www.linkedin.com/jobs/view/1", "company": "Linked", "title": "X"},
    ]
)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"gmail_readonly": False}, "TEKY_GMAIL_READONLY"),
        ({"apply_dry_run": False}, "TEKY_APPLY_DRY_RUN"),
        ({"practice_persona": None}, "TEKY_PRACTICE_PERSONA"),
        ({"demo": True}, "demo"),
    ],
)
def test_practice_seed_refuses_off_a_practice_harness(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, change: dict[str, object], says: str
) -> None:
    async def never(*_: object, **__: object) -> None:
        raise AssertionError("nothing may be seeded off a practice harness")

    monkeypatch.setattr("teky.cli.get_settings", lambda: _harness(settings, **change))
    monkeypatch.setattr("teky.cli.practice.seed", never)
    monkeypatch.setattr("sys.stdin", io.StringIO(SEED_JSON))
    monkeypatch.setattr("sys.argv", ["teky", "practice", "seed"])
    with pytest.raises(SystemExit, match=says):
        main()


@pytest.mark.parametrize(
    "stdin", ["not json", '{"apply_url": "https://x.example.com"}', '[{"company": "Seedco"}]']
)
def test_practice_seed_rejects_bad_input_before_writing(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, stdin: str
) -> None:
    async def never(*_: object, **__: object) -> None:
        raise AssertionError("bad input must not be seeded")

    monkeypatch.setattr("teky.cli.get_settings", lambda: _harness(settings))
    monkeypatch.setattr("teky.cli.practice.seed", never)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    monkeypatch.setattr("sys.argv", ["teky", "practice", "seed"])
    with pytest.raises(SystemExit, match="seed input"):
        main()


@pytest.mark.db
async def test_practice_seed_writes_jobs_and_reports_each_outcome(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("teky.cli.get_settings", lambda: _harness(settings))
    monkeypatch.setattr("teky.cli.original_pdf", lambda _: settings.profile_path)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "seed"])
    for _ in range(2):
        monkeypatch.setattr("sys.stdin", io.StringIO(SEED_JSON))
        await asyncio.to_thread(main)

    out = capsys.readouterr().out
    assert "resume PDF" not in out
    first, second = out.split("Seeded")[1:]
    assert " 1 " in first.splitlines()[0]
    assert "skipped closed: 1" in first
    assert "skipped unfillable: 1 (www.linkedin.com)" in first
    assert "already there: 1" in second
    async with committed() as session:
        urls = list(await session.scalars(select(Job.apply_url)))
    assert urls == ["https://boards.greenhouse.io/seedco/jobs/7"]


@pytest.mark.db
async def test_practice_seed_warns_without_an_uploaded_resume_pdf(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    committed: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("teky.cli.get_settings", lambda: _harness(settings))
    monkeypatch.setattr("teky.cli.original_pdf", lambda _: tmp_path / "missing.pdf")
    monkeypatch.setattr("sys.stdin", io.StringIO(SEED_JSON))
    monkeypatch.setattr("sys.argv", ["teky", "practice", "seed"])

    await asyncio.to_thread(main)

    assert "no uploaded resume PDF" in capsys.readouterr().out


def test_practice_ingest_refuses_on_a_persona_harness(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    async def never(*_: object, **__: object) -> None:
        raise AssertionError("a persona harness takes jobs only from practice seed")

    monkeypatch.setattr("teky.cli.get_settings", lambda: _harness(settings))
    monkeypatch.setattr("teky.cli.practice_ingest.ingest", never)
    monkeypatch.setattr("sys.argv", ["teky", "practice", "ingest"])
    with pytest.raises(SystemExit, match="TEKY_PRACTICE_PERSONA"):
        main()
