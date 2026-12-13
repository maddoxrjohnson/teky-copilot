import argparse
import asyncio
import html
import json
import os
import subprocess
import sys
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import yaml
from alembic import command
from alembic.config import Config
from arq.connections import ArqRedis, RedisSettings, create_pool
from arq.constants import in_progress_key_prefix, job_key_prefix
from playwright.async_api import async_playwright
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from teky.apply.browser import has_display
from teky.apply.profile import ProfileError
from teky.apply.sign_in import SIGN_IN_WAIT_S, google_sign_in, sign_in_window
from teky.config import REPO_ROOT, Settings, get_settings
from teky.db.models import Application
from teky.db.session import create_engine, create_sessionmaker
from teky.domain.applications import ApplicationStatus
from teky.http import create_http_client
from teky.ingest.gmail import GmailAuthError, run_consent_flow, save_credentials
from teky.ingest.tokens import TokenCipher, TokenStoreError, rotate_tokens
from teky.llm.factory import create_llm
from teky.network.brave import brave_budget
from teky.preferences import PreferencesError, load_preferences
from teky.resume.importer import original_pdf
from teky.resume.models import load_master
from teky.resume.render import render
from teky.services import (
    carry_over,
    harness_sync,
    practice,
    practice_capture,
    practice_ingest,
    practice_report,
)
from teky.services.busy import busy_reason, web_active_at
from teky.services.demo import DemoRefused, seed_demo
from teky.services.descriptions import repair_platform_applications
from teky.services.ingestion import reprefilter
from teky.services.notifications import LogNotifier, Message, open_notifier
from teky.services.ratings import RatingExample, rating_eval
from teky.services.scoring import rejection_kind
from teky.services.sign_ins import SignInStore
from teky.services.source_report import (
    FILLABLE_ATS_NAMES,
    SourceWeek,
    alert_overlap,
    description_metric,
    fillable_metric,
    source_report,
    window_start,
)
from teky.services.tailoring import attach_original
from teky.storage.yaml_files import SaveFailed, UnsavableText
from teky.worker.applications import prepare_application, tailor

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


def main() -> None:  # noqa: PLR0912, PLR0915
    settings = get_settings()
    parser = argparse.ArgumentParser(prog="teky")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the API server")
    # Loopback only: the API has no login, so it must not be reachable from the network.
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true")
    render_resume = sub.add_parser("render-resume", help="print the untailored resume as LaTeX")
    render_resume.add_argument("--master", type=Path, default=settings.resume_path)
    render_resume.add_argument("--template", type=Path, default=settings.resume_template)
    auth = sub.add_parser("auth", help="connect the Gmail account teky reads and sends from")
    auth.add_argument("provider", choices=["gmail"])
    sign_in = sub.add_parser(
        "sign-in", help="sign in once in a window, for sites Teky reaches through that login"
    )
    sign_in.add_argument("provider", choices=["google"])
    sub.add_parser("seed-demo", help="fill the database with fictional demo data")
    demo = sub.add_parser("demo", help="serve the API on fictional data, in a database of its own")
    demo.add_argument("--port", type=int, default=8000)
    secrets = sub.add_parser("secrets", help="manage the key that encrypts stored tokens")
    secrets.add_argument(
        "action",
        choices=["rotate"],
        help="re-encrypt stored tokens and ATS passwords with TEKY_SECRET_KEY; the old key goes "
        "in TEKY_PREVIOUS_SECRET_KEY",
    )
    repair = sub.add_parser("repair", help="fix data left behind by older versions of teky")
    repair.add_argument(
        "what",
        choices=["platform-applications"],
        help="withdraw copilot applications that failed only for want of a job description, "
        "so their jobs wait for one and can be applied to again",
    )
    sources = sub.add_parser(
        "sources-report", help="count the new jobs each source brought in, per week"
    )
    sources.add_argument("--weeks", type=int, default=8)
    metric = sub.add_parser(
        "sources-metric",
        help="count the good-fit jobs a week that link to an ATS Teky can fill",
    )
    metric.add_argument(
        "--since",
        type=datetime.fromisoformat,
        help="start date; a value with no offset is read as UTC (default: 7 days ago)",
    )
    sub.add_parser(
        "descriptions-metric",
        help="count the share of open good-fit jobs that have a real description",
    )
    reprefilter_cmd = sub.add_parser(
        "reprefilter",
        help="zero the scored jobs the prefilter now rejects (a dry run unless --apply)",
    )
    reprefilter_cmd.add_argument("--apply", action="store_true", help="save the change")
    ratings_eval = sub.add_parser(
        "ratings-eval",
        help="compare the stored fit scores with your job ratings and print one agreement number",
    )
    ratings_eval.add_argument(
        "--examples",
        type=int,
        default=0,
        help="also list up to N jobs you rated yes but scored low, and rated no but scored high",
    )
    sub.add_parser(
        "busy",
        help="exit 3 and say why when a restart now would cut off an application or a send",
    )
    send_note = sub.add_parser(
        "send-note",
        help="email the body on stdin to this Teky's own user through its connected Gmail",
    )
    send_note.add_argument("--subject", required=True)
    _add_practice(sub)
    harness = sub.add_parser(
        "harness",
        help="on a practice harness: keep ATS accounts and answers in step with a hosted Teky",
    )
    harness_steps = harness.add_subparsers(dest="step", required=True)
    harness_sync_cmd = harness_steps.add_parser(
        "sync",
        help="pull its ATS accounts and Your answers, then push accounts made or verified here "
        "since the last push",
    )
    only = harness_sync_cmd.add_mutually_exclusive_group()
    only.add_argument("--pull", action="store_true", help="only pull, as before a run")
    only.add_argument("--push", action="store_true", help="only push, as after a run")
    _add_carry_over(sub)

    args = parser.parse_args()
    if args.command == "serve":
        _serve(args.host, args.port, reload=args.reload)
    elif args.command == "render-resume":
        sys.stdout.write(render(load_master(args.master), None, args.template))
    elif args.command == "auth":
        asyncio.run(_auth_gmail(settings))
    elif args.command == "sign-in":
        asyncio.run(_sign_in_google(settings))
    elif args.command == "seed-demo":
        asyncio.run(_seed_demo(settings))
    elif args.command == "demo":
        _demo(settings, args.port)
    elif args.command == "secrets":
        asyncio.run(_rotate_secrets(settings))
    elif args.command == "repair":
        asyncio.run(_repair_platform_applications(settings))
    elif args.command == "sources-report":
        asyncio.run(_sources_report(settings, args.weeks))
    elif args.command == "sources-metric":
        asyncio.run(_sources_metric(settings, args.since))
    elif args.command == "descriptions-metric":
        asyncio.run(_descriptions_metric(settings))
    elif args.command == "reprefilter":
        asyncio.run(_reprefilter(settings, args.apply))
    elif args.command == "ratings-eval":
        asyncio.run(_ratings_eval(settings, args.examples))
    elif args.command == "practice":
        steps = {
            "capture": lambda: _capture(settings, args.id),
            "ingest": lambda: _practice_ingest(settings),
            "seed": lambda: _practice_seed(settings),
        }
        if args.step == "report" and (args.real or args.json):
            if not (args.real and args.json):
                sys.exit("teky: use practice report --real --json together")
            steps["report"] = lambda: _real_stops(settings)
        asyncio.run(steps.get(args.step, lambda: _practice(settings, args))())
    elif args.command == "harness":
        asyncio.run(_harness_sync(settings, pulling=not args.push, pushing=not args.pull))
    elif args.command == "carry-over":
        asyncio.run(_carry_over(settings, args))
    elif args.command == "busy":
        reason = asyncio.run(_busy(settings))
        if reason:
            sys.stdout.write(f"{reason}\n")
            sys.exit(3)
    elif args.command == "send-note":
        problem = asyncio.run(_send_note(settings, args.subject, sys.stdin.read()))
        if problem:
            sys.exit(f"send-note: {problem}")


def _add_practice(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    practise = sub.add_parser(
        "practice", help="fill real job forms as dry-run practice, to find where filling breaks"
    )
    steps = practise.add_subparsers(dest="step", required=True)
    pick = steps.add_parser(
        "pick",
        help="only create practice applications on a spread of open jobs; `run` fills them",
    )
    pick.add_argument("--n", type=int, default=5)
    run = steps.add_parser(
        "run", help="take practice runs left waiting, pick more, then fill each one in turn"
    )
    run.add_argument("--n", type=int, default=5)
    again = steps.add_parser("prepare", help="prepare practice applications again")
    again.add_argument(
        "--after-fix",
        action="store_true",
        help="recheck each once per HEAD commit, past the day limits, after a fix shipped",
    )
    again.add_argument("ids", nargs="+", type=uuid.UUID)
    report = steps.add_parser(
        "report", help="write the practice scoreboard and backlog under var/practice"
    )
    report.add_argument(
        "--real",
        action="store_true",
        help="with --json: where real applications got stuck, printed and not written",
    )
    report.add_argument("--json", action="store_true", help="with --real")
    steps.add_parser(
        "ingest",
        help="read the job lists and Adzuna once, plus Quinn-type Adzuna queries, and link the "
        "new jobs to their ATS; for a harness with no worker",
    )
    steps.add_parser(
        "seed",
        help="on a persona harness: add the jobs (JSON on stdin) where that person's hosted "
        "applications got stuck",
    )
    capture = steps.add_parser(
        "capture", help="save a practice run's pages, scrubbed of personal details, as a fixture"
    )
    capture.add_argument("id", type=uuid.UUID)


def _add_carry_over(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    carry = sub.add_parser(
        "carry-over", help="move sent applications, accounts and answers into a fresh database"
    )
    steps = carry.add_subparsers(dest="step", required=True)
    export = steps.add_parser("export", help="write this database's keepers to a bundle")
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--label", required=True, help="names this bundle in reports")
    load = steps.add_parser(
        "import",
        help="merge bundles (first wins ties) and write them into this database; run again, it "
        "skips what's there but sets watched companies back to the bundles' choice",
    )
    load.add_argument("bundles", type=Path, nargs="+")
    load.add_argument(
        "--source-key-file",
        type=Path,
        help="the TEKY_SECRET_KEY a bundle from another install was made under",
    )
    load.add_argument("--dry-run", action="store_true", help="report the merge, write nothing")
    answers = steps.add_parser(
        "answers", help="after onboarding: merge the bundles' answers and feeds into the files"
    )
    answers.add_argument("bundles", type=Path, nargs="+")
    steps.add_parser("verify", help="check every stored ATS password decrypts")


def _serve(host: str, port: int, *, reload: bool = False) -> None:
    uvicorn.run("teky.api.app:create_app", factory=True, host=host, port=port, reload=reload)


async def _auth_gmail(settings: Settings) -> None:
    if settings.demo:
        sys.exit("teky: demo mode never connects to Gmail")
    try:
        # Checked before the browser round trip so a missing key doesn't waste the consent.
        cipher = TokenCipher(settings)
        credentials = await asyncio.to_thread(run_consent_flow, settings)
    except (TokenStoreError, GmailAuthError) as exc:
        sys.exit(f"teky: {exc}")
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            await save_credentials(session, cipher, credentials)
    finally:
        await engine.dispose()
    sys.stdout.write("Gmail connected.\n")


async def _sign_in_google(settings: Settings) -> None:
    if settings.demo:
        sys.exit("teky: demo mode never signs in anywhere")
    if not has_display():
        sys.exit("teky: this needs a window on the screen to sign in with")
    try:
        store = SignInStore(settings.sign_ins_dir, TokenCipher(settings))
    except TokenStoreError as exc:
        sys.exit(f"teky: {exc}")
    sys.stdout.write("Sign in to Google in the window that opens. It closes by itself after.\n")
    async with async_playwright() as playwright:
        browser = await sign_in_window(playwright)
        try:
            cookies = await google_sign_in(await browser.new_context(), timeout_s=SIGN_IN_WAIT_S)
        finally:
            await browser.close()
    if not cookies:
        sys.exit("teky: the sign-in didn't finish; nothing was saved")
    store.save("google", cookies)
    sys.stdout.write("Google sign-in saved.\n")


async def _seed_demo(settings: Settings) -> None:
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            seeded = await seed_demo(session, settings)
    except DemoRefused as exc:
        sys.exit(f"teky: {exc}")
    finally:
        await engine.dispose()
    sys.stdout.write("Demo data seeded.\n" if seeded else "Demo data is already there.\n")


def demo_database_url(settings: Settings) -> str:
    url = make_url(str(settings.database_url))
    name = url.database or "teky"
    # A database of its own, so fictional jobs never end up next to a real search.
    demo = url.set(database=name if name.endswith("_demo") else f"{name}_demo")
    return demo.render_as_string(hide_password=False)


def _demo(settings: Settings, port: int) -> None:
    database_url = demo_database_url(settings)
    # uvicorn builds the app from get_settings(), which reads the environment.
    os.environ["TEKY_DEMO"] = "1"
    os.environ["TEKY_DATABASE_URL"] = database_url
    get_settings.cache_clear()
    asyncio.run(_create_database(database_url))
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    asyncio.run(_seed_demo(get_settings()))
    sys.stdout.write(f"Demo API on http://127.0.0.1:{port}; start the dashboard from web/.\n")
    _serve("127.0.0.1", port)


async def _create_database(database_url: str) -> None:
    url = make_url(database_url)
    admin = create_engine(url.set(database="postgres").render_as_string(hide_password=False))
    try:
        async with admin.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
            exists = await conn.scalar(
                text("select 1 from pg_database where datname = :name"), {"name": url.database}
            )
            if not exists:
                # A name can't be a bound parameter; this one comes from settings, not a request.
                quoted = (url.database or "").replace('"', '""')
                await conn.execute(text(f'create database "{quoted}"'))
    finally:
        await admin.dispose()


async def _rotate_secrets(settings: Settings) -> None:
    if settings.previous_secret_key is None:
        sys.exit(
            "teky: set TEKY_PREVIOUS_SECRET_KEY to the old key and TEKY_SECRET_KEY to the new "
            "one, then run this again"
        )
    try:
        cipher = TokenCipher(settings)
    except TokenStoreError as exc:
        sys.exit(f"teky: {exc}")
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            rotated = await rotate_tokens(session, cipher)
    except TokenStoreError as exc:
        sys.exit(f"teky: {exc}; nothing was changed")
    finally:
        await engine.dispose()
    try:
        sign_ins = SignInStore(settings.sign_ins_dir, cipher).rotate()
    except TokenStoreError as exc:
        sys.exit(f"teky: kept sign-ins: {exc}; run `teky sign-in google` again")
    tokens = "" if rotated.tokens == 1 else "s"
    passwords = "" if rotated.passwords == 1 else "s"
    logins = "" if sign_ins == 1 else "s"
    sys.stdout.write(
        f"Re-encrypted {rotated.tokens} stored token{tokens}, {rotated.passwords} ATS "
        f"password{passwords} and {sign_ins} kept sign-in{logins}. TEKY_PREVIOUS_SECRET_KEY "
        "can go now.\n"
    )


async def _repair_platform_applications(settings: Settings) -> None:
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            shelved = await repair_platform_applications(session)
    finally:
        await engine.dispose()
    if not shelved:
        sys.stdout.write("Nothing to repair.\n")
        return
    plural = "" if len(shelved) == 1 else "s"
    sys.stdout.write(
        f"Withdrew {len(shelved)} application{plural} that had no job description; their jobs "
        "now wait for one on the Jobs page.\n"
    )


async def _sources_report(settings: Settings, weeks: int) -> None:
    min_fit = load_preferences(settings.preferences_path).min_fit_score
    now = datetime.now(UTC)
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            report = await source_report(session, weeks=weeks, now=now, min_fit=min_fit)
            alerts, polled = await alert_overlap(session, since=window_start(now, weeks))
    finally:
        await engine.dispose()
    header = ("week", "source", "via", "new", "passed", f"fit>={min_fit:g}")
    lines = [header] + [
        (str(r.week_start), r.source.value, r.via, *map(str, _counts(r))) for r in report
    ]
    widths = [max(len(line[i]) for line in lines) for i in range(len(header))]
    for line in lines:
        sys.stdout.write(
            "  ".join(cell.ljust(w) for cell, w in zip(line, widths, strict=True)).rstrip()
        )
        sys.stdout.write("\n")
    sys.stdout.write(
        f"\n{polled} of {alerts} alert jobs in this window were also found by a board poll.\n"
    )


async def _sources_metric(settings: Settings, since: datetime | None) -> None:
    min_fit = load_preferences(settings.preferences_path).min_fit_score
    now = datetime.now(UTC)
    if since is None:
        since = now - timedelta(days=7)
    elif since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    else:
        since = since.astimezone(UTC)
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            result = await fillable_metric(session, since=since, now=now, min_fit=min_fit)
    finally:
        await engine.dispose()
    header = ("pool", "source", "via", "jobs", "company_page", "fillable_ats")
    lines = [header] + [
        (r.pool, r.source.value, r.via, str(r.jobs), str(r.company_page), str(r.fillable_ats))
        for r in result.rows
    ]
    widths = [max(len(line[i]) for line in lines) for i in range(len(header))]
    for line in lines:
        sys.stdout.write("  ".join(c.ljust(w) for c, w in zip(line, widths, strict=True)).rstrip())
        sys.stdout.write("\n")
    sys.stdout.write(
        "\nColumns are counts in the window. Among the jobs in a row, fillable_ats counts those "
        f"whose apply link is on a {', '.join(FILLABLE_ATS_NAMES)} host (or is a Greenhouse job "
        "embedded on a company page, gh_jid matching the Greenhouse id) and company_page those "
        "on any company page. "
        "jobs counts good-fit jobs in user rows and every new practice-pool job in quinn rows "
        "(unscored: no prefilter or fit check). The metric line is the user pool's fillable_ats "
        "per 7 days (a window under 7 days gives the raw count).\n"
    )
    new, page, fillable = result.quinn_per_week
    sys.stdout.write(
        f"quinn pool per 7 days: new {new:.1f}, company_page {page:.1f}, "
        f"fillable_ats {fillable:.1f}\n"
    )
    seen = ", ".join(
        f"{pool} {stamp:%Y-%m-%d %H:%M}" + (" (no ingest in window)" if stamp < since else "")
        if (stamp := result.newest_seen[pool])
        else f"{pool} none (no ingest in window)"
        for pool in ("user", "quinn")
    )
    sys.stdout.write(f"newest seen_at: {seen} UTC\n")
    sys.stdout.write(
        f"note: fit_score is the stored score (provisional scores left out); min_fit={min_fit:g}; "
        f"window {since:%Y-%m-%d %H:%M}..{now:%Y-%m-%d %H:%M} UTC\n"
    )
    sys.stdout.write(f"metric: {result.per_week:.1f}\n")


async def _descriptions_metric(settings: Settings) -> None:
    min_fit = load_preferences(settings.preferences_path).min_fit_score
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            result = await description_metric(session, min_fit=min_fit)
    finally:
        await engine.dispose()
    sys.stdout.write(
        f"good-fit jobs: {result.good_fit}, with a real description: {result.described} "
        f"(min_fit={min_fit:g})\n"
    )
    sys.stdout.write(f"metric: {result.share:.3f}\n")


async def _reprefilter(settings: Settings, apply: bool) -> None:
    prefs = load_preferences(settings.preferences_path)
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            rejected = await reprefilter(session, prefs, apply=apply)
            reasons = dict(rejected)
            open_apps = (
                await session.execute(
                    select(Application.id, Application.status, Application.job_id).where(
                        Application.job_id.in_(reasons),
                        Application.practice.is_(False),
                        Application.status.not_in(
                            [
                                ApplicationStatus.SUBMITTED,
                                ApplicationStatus.REJECTED,
                                ApplicationStatus.WITHDRAWN,
                            ]
                        ),
                    )
                )
            ).all()
            # Nothing is saved on a dry run; the session just closes.
            if apply:
                await session.commit()
    finally:
        await engine.dispose()
    by_kind = Counter(rejection_kind(reason) for reason in reasons.values())
    verb = "zeroed" if apply else "would zero"
    sys.stdout.write(f"{verb} {len(rejected)} job{'' if len(rejected) == 1 else 's'}\n")
    for key, n in by_kind.most_common():
        sys.stdout.write(f"  {n}  {key}\n")
    if open_apps:
        sys.stdout.write("applications still open on those jobs, to withdraw by hand if wanted:\n")
        for app_id, status, job_id in open_apps:
            sys.stdout.write(f"  {app_id}  {status.value}  job {job_id}  {reasons[job_id]}\n")
    if not apply:
        sys.stdout.write("dry run: nothing saved; pass --apply to save\n")


async def _ratings_eval(settings: Settings, examples: int) -> None:
    min_fit = load_preferences(settings.preferences_path).min_fit_score
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            result = await rating_eval(session, min_fit=min_fit, examples=examples)
    finally:
        await engine.dispose()
    lines: list[tuple[str, ...]] = [("band", "n", "yes", "maybe", "no", "agree")]
    for row in result.bands:
        agree = "-" if row.agree is None else f"{row.agree:.0%}"
        lines.append((row.band, *map(str, (row.n, row.yes, row.maybe, row.no)), agree))
    widths = [max(len(line[i]) for line in lines) for i in range(6)]
    for line in lines:
        sys.stdout.write("  ".join(c.ljust(w) for c, w in zip(line, widths, strict=True)).rstrip())
        sys.stdout.write("\n")
    if result.left_out:
        left_out = ", ".join(f"{n} {reason}" for reason, n in result.left_out.items())
        sys.stdout.write(f"left out: {left_out}\n")
    by_source = ", ".join(f"{src.value} {n}" for src, n in result.sources.items())
    sys.stdout.write(f"by source: {by_source}\n")
    metric = (
        f"{result.metric:.3f}"
        if result.metric is not None
        else "n/a (need ratings with two different verdicts)"
    )
    sys.stdout.write(f"metric: {metric}\n")
    for title, found in (
        ("rated yes, scored low", result.rated_yes_low),
        ("rated no, scored high", result.rated_no_high),
        ("rated yes, scored middle", result.rated_yes_middle),
        ("rated no, scored middle", result.rated_no_middle),
    ):
        if examples > 0:
            sys.stdout.write(f"\n{title}\n")
            sys.stdout.writelines(_rating_example_lines(example) for example in found)
            if not found:
                sys.stdout.write("  (none)\n")


def _one_line(items: list[str]) -> str:
    return "; ".join(" ".join(item.split()) for item in items)[:160]


def _rating_example_lines(example: RatingExample) -> str:
    job = example.job
    flags = [
        f"fit {job.fit_score or 0:.2f} ({example.band})",
        "provisional" if job.fit_provisional else "final",
    ]
    if example.uncapped is not None:
        flags.insert(1, f"uncapped {example.uncapped:.2f}")
    head = f"{job.id}  {'  '.join(flags)}  {job.title} | {job.company.name} | {job.location or '-'}"
    notes = []
    if example.reason:
        notes.append(f"reason: {' '.join(example.reason.split())}")
    if example.score_reasons:
        notes.append(f"scored: {_one_line(example.score_reasons)}")
    if example.red_flags:
        notes.append(f"flags: {_one_line(example.red_flags)}")
    return head + "".join(f"\n    {note}" for note in notes) + "\n"


async def running_job_ids(redis: ArqRedis) -> list[str]:
    ids = []
    async for key in redis.scan_iter(match=f"{in_progress_key_prefix}*"):
        job_id = key.decode().removeprefix(in_progress_key_prefix)
        # A job's own key goes when it finishes, but a cron's in-progress key stays a minute
        # longer to stop it running twice.
        if await redis.exists(f"{job_key_prefix}{job_id}"):
            ids.append(job_id)
    return ids


async def _in_progress_job_ids(settings: Settings) -> list[str]:
    redis = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))
    try:
        return await running_job_ids(redis)
    finally:
        await redis.aclose()


async def _web_active_at(settings: Settings) -> datetime | None:
    redis = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))
    try:
        return await web_active_at(redis)
    finally:
        await redis.aclose()


async def _busy(settings: Settings) -> str | None:
    job_ids = await _in_progress_job_ids(settings)
    web_active = await _web_active_at(settings)
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            return await busy_reason(session, job_ids, datetime.now(UTC), web_active)
    finally:
        await engine.dispose()


async def _send_note(settings: Settings, subject: str, body: str) -> str | None:
    if not body.strip():
        return "nothing to send: the body on stdin is empty"
    engine = create_engine(str(settings.database_url))
    try:
        async with open_notifier(create_sessionmaker(engine), settings) as notifier:
            # The log stand-in would drop the note silently.
            if notifier is None or isinstance(notifier, LogNotifier):
                return (
                    "no Gmail to send from: connect it with `teky auth gmail` and set a recipient"
                )
            await notifier.send(
                Message(subject=subject, text=body, html=f"<pre>{html.escape(body)}</pre>")
            )
    finally:
        await engine.dispose()
    return None


def head_sha() -> str:
    """The commit checked out, which the restarted services run."""
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


async def _real_stops(settings: Settings) -> None:
    """Where real applications stopped, as JSON on stdout. Run against a hosted Teky's
    database, so it reads only and writes no file."""
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            await session.execute(text("SET TRANSACTION READ ONLY"))
            apps, _, _ = await practice_report.collect(session, real=True)
            report = practice_report.build_report(apps, open_jobs=0, copilot_only=0)
            jobs = await practice_report.jobs_for(session, report)
    finally:
        await engine.dispose()
    out = practice_report.real_json(
        report, jobs, profile=settings.profile_path.exists(), apps=len(apps)
    )
    sys.stdout.write(json.dumps(out) + "\n")


async def _practice(settings: Settings, args: argparse.Namespace) -> None:
    if args.step not in ("pick", "report") and not settings.apply_dry_run:
        sys.exit("teky: practice only runs with TEKY_APPLY_DRY_RUN=true")
    engine = create_engine(str(settings.database_url))
    sessionmaker = create_sessionmaker(engine)
    try:
        if args.step == "report":
            async with sessionmaker() as session:
                apps, open_jobs, copilot_only = await practice_report.collect(session)
            now = datetime.now(UTC)
            report = practice_report.build_report(
                apps, open_jobs=open_jobs, copilot_only=copilot_only, when=now
            )
            sys.stdout.write(
                practice_report.write(report, settings.practice_dir, settings.artifacts_dir, now)
            )
            return
        if args.step == "prepare":
            ids = list(args.ids)
        else:
            async with sessionmaker() as session, session.begin():
                picked = await practice.pick(
                    session,
                    args.n,
                    now=datetime.now(UTC),
                    resume=args.step == "run",
                    uploaded_pdf=original_pdf(settings).exists(),
                )
            for p in picked.picks:
                taken = "resumed" if p.resumed else "picked"
                sys.stdout.write(
                    f"{taken} {p.application_id}  {p.company}  {p.ats}  {p.host}  {p.pool}\n"
                )
            sys.stdout.write(
                f"Picked {len(picked.picks)}; {picked.link_misses} open jobs have no company "
                f"or ATS link (link misses), {picked.unfillable} are on a system Teky never "
                f"fills, {picked.undescribed} have no description and no uploaded resume PDF "
                "to send.\n"
            )
            if args.step == "pick":
                return
            ids = [p.application_id for p in picked.picks]
        # The worker's own tasks, without a queue: each step is awaited here, in order.
        ctx = {
            "settings": settings,
            "sessionmaker": sessionmaker,
            "llm": create_llm(settings),
            "redis": None,
        }

        async def tailor_step(app_id: uuid.UUID) -> None:
            await tailor(ctx, str(app_id))

        async def attach_step(app_id: uuid.UUID) -> None:
            await attach_original(sessionmaker, app_id, settings=settings)

        async def prepare_step(app_id: uuid.UUID) -> None:
            await prepare_application(ctx, str(app_id))

        if args.step == "prepare":
            ran, over = await practice.prepare_again(
                sessionmaker,
                ids,
                prepare=prepare_step,
                now=datetime.now(UTC),
                after_fix=head_sha() if args.after_fix else None,
            )
            for app_id in over:
                sys.stdout.write(f"{app_id}  over limit, try later\n")
        else:
            ran = await practice.run(
                sessionmaker, ids, tailor=tailor_step, attach=attach_step, prepare=prepare_step
            )
    except practice.NotPractice as exc:
        sys.exit(f"teky: {exc}; practice only re-prepares practice runs")
    finally:
        await engine.dispose()
    for r in ran:
        status = r.status.value if r.status else "missing"
        reason = f"  {r.reason}" if r.reason else ""
        sys.stdout.write(f"{r.application_id}  {r.ats}  {status}{reason}\n")


async def _practice_seed(settings: Settings) -> None:
    # Someone else's stuck jobs must never land in a hosted Teky's own list.
    missing = [
        name
        for name, ok in (
            ("TEKY_GMAIL_READONLY=true", settings.gmail_readonly),
            ("TEKY_APPLY_DRY_RUN=true", settings.apply_dry_run),
            ("TEKY_PRACTICE_PERSONA", settings.practice_persona),
            ("no demo mode", not settings.demo),
        )
        if not ok
    ]
    if missing:
        sys.exit(f"teky: practice seed runs only on a persona harness; needs {', '.join(missing)}")
    try:
        entries = TypeAdapter(list[practice.SeedEntry]).validate_json(sys.stdin.read())
    except ValidationError as exc:
        sys.exit(f"teky: bad seed input, nothing written: {exc}")
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            got = await practice.seed(session, entries, persona=settings.practice_persona)
    finally:
        await engine.dispose()
    hosts = f" ({', '.join(got.unfillable)})" if got.unfillable else ""
    sys.stdout.write(
        f"Seeded {got.seeded} for {settings.practice_persona}.\n"
        f"already there: {got.existing}\n"
        f"merged into an existing job: {got.merged}\n"
        f"skipped closed: {got.closed}\n"
        f"skipped unfillable: {len(got.unfillable)}{hosts}\n"
    )
    if not original_pdf(settings).exists():
        sys.stdout.write(
            "Warning: no uploaded resume PDF, so practice pick skips these jobs (they have no "
            "description to tailor from).\n"
        )


async def _practice_ingest(settings: Settings) -> None:
    # Its Quinn-type jobs would land among Maddox's own; only a harness's database takes them.
    if not settings.gmail_readonly:
        sys.exit("teky: practice ingest runs only on a practice harness (TEKY_GMAIL_READONLY=true)")
    if settings.practice_persona:
        sys.exit(
            "teky: a persona harness (TEKY_PRACTICE_PERSONA) takes jobs only from practice seed"
        )
    try:
        prefs = load_preferences(settings.preferences_path)
    except PreferencesError as exc:
        sys.exit(f"teky: {exc}")
    redis = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))
    engine = create_engine(str(settings.database_url))
    try:
        async with create_http_client(settings) as http:
            got = await practice_ingest.ingest(
                create_sessionmaker(engine),
                http,
                create_llm(settings),
                settings,
                prefs,
                now=datetime.now(UTC),
                budget=brave_budget(redis, settings),
            )
    finally:
        await redis.aclose()
        await engine.dispose()
    for feed in got.feeds:
        error = f"  error: {feed.error}" if feed.error else ""
        sys.stdout.write(f"feed {feed.name}: {feed.new} new of {feed.fetched}{error}\n")
    for name, counts in (("adzuna", got.adzuna), ("adzuna quinn-type", got.quinn)):
        if counts:
            sys.stdout.write(
                f"{name}: {counts['postings']} postings from {counts['queries']} queries, "
                f"{counts['failed']} failed\n"
            )
    if got.boards["boards"] or got.boards["workday_skipped"]:
        skipped = ", Workday firms left out" if got.boards["workday_skipped"] else ""
        sys.stdout.write(
            f"partner boards: {got.boards['new']} new Quinn-type jobs from "
            f"{got.boards['boards']} boards{skipped}\n"
        )
    sys.stdout.write(
        f"Linked {got.linked} of {got.candidates} recent jobs still needing an ATS lookup.\n"
    )
    if got.skipped:
        sys.stdout.write(f"{got.skipped} left unlooked-up (practice_link_lookups_per_run).\n")


async def _harness_sync(settings: Settings, *, pulling: bool, pushing: bool) -> None:
    engine = create_engine(str(settings.database_url))
    try:
        report = await harness_sync.sync(
            create_sessionmaker(engine), settings, pulling=pulling, pushing=pushing
        )
    except (harness_sync.HarnessSyncError, TokenStoreError, httpx.HTTPError) as exc:
        sys.exit(f"teky: harness sync failed: {exc}")
    finally:
        await engine.dispose()
    for line in report.lines():
        sys.stdout.write(f"{line}\n")
    if report.conflicts:
        sys.exit(4)


async def _carry_over(settings: Settings, args: argparse.Namespace) -> None:
    try:
        if args.step == "answers":
            bundles = [carry_over.read_bundle(p) for p in args.bundles]
            lines = carry_over.merge_answers_into_files(settings, bundles).lines()
        elif args.step == "export":
            lines = await _carry_export(settings, args.out, args.label)
        elif args.step == "import":
            lines = await _carry_import(settings, args)
        else:
            good, bad = await _carry_verify(settings)
            sys.stdout.write(f"{good} passwords decrypt, {bad} don't\n")
            if bad:
                sys.exit(1)
            return
    except (
        carry_over.CarryOverError,
        TokenStoreError,
        ProfileError,
        PreferencesError,
        SaveFailed,
        UnsavableText,
    ) as exc:
        sys.exit(f"teky: {exc}")
    for line in lines:
        sys.stdout.write(f"{line}\n")


async def _carry_export(settings: Settings, out: Path, label: str) -> list[str]:
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            bundle, notes = await carry_over.export_bundle(session, settings, label)
    finally:
        await engine.dispose()
    for note in notes:
        sys.stderr.write(f"teky: {note}\n")
    carry_over.write_bundle(out, bundle)
    return [f"Wrote {out}: {len(bundle['applications'])} applications"]


async def _carry_import(settings: Settings, args: argparse.Namespace) -> list[str]:
    key = carry_over.read_key_file(args.source_key_file) if args.source_key_file else None
    bundles = [carry_over.read_bundle(p) for p in args.bundles]
    accounts = [carry_over.unlock(b, settings, key) for b in bundles]
    plan, report = carry_over.merge(bundles, accounts)
    lines = report.lines()
    head = carry_over.alembic_head()
    carry_over.check_bundle_revisions(plan, head)
    if args.dry_run:
        return [*lines, "Dry run: nothing was written."]
    cipher = TokenCipher(settings)
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            done = await carry_over.apply_plan(session, plan, cipher, head=head)
    finally:
        await engine.dispose()
    return lines + done.lines()


async def _carry_verify(settings: Settings) -> tuple[int, int]:
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            return await carry_over.verify_passwords(session, settings)
    finally:
        await engine.dispose()


async def _capture(settings: Settings, app_id: uuid.UUID) -> None:
    def load(path: Path) -> dict[str, Any]:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    # The persona the tests use, from the same examples their fixtures are frozen from.
    scrub = practice_capture.Scrubber.from_docs(
        load(settings.profile_path),
        load(settings.resume_path),
        load(REPO_ROOT / "profile.example.yaml"),
        load(REPO_ROOT / "resume/example.yaml"),
    )
    engine = create_engine(str(settings.database_url))
    try:
        async with create_sessionmaker(engine)() as session:
            got = await practice_capture.capture(
                session,
                app_id,
                artifacts_dir=settings.artifacts_dir,
                out_root=settings.practice_dir / "captures",
                scrub=scrub,
            )
    except (practice.NotPractice, practice_capture.NoTrace, practice_capture.Leaked) as exc:
        sys.exit(f"teky: {exc}")
    finally:
        await engine.dispose()
    sys.stdout.write(f"Captured {got.pages} pages and {got.frames} frames to {got.out_dir}\n")


def _counts(week: SourceWeek) -> tuple[int, int, int]:
    return week.new_jobs, week.passed_prefilter, week.fit_at_least_min
