import argparse
import asyncio
import sys
from pathlib import Path

import uvicorn

from teky.config import Settings, get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.ingest.gmail import GmailAuthError, run_consent_flow, save_credentials
from teky.ingest.tokens import TokenCipher, TokenStoreError
from teky.resume.models import load_master
from teky.resume.render import render
from teky.services.demo import DemoRefused, seed_demo


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(prog="teky")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the API server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true")
    render_resume = sub.add_parser("render-resume", help="print the untailored resume as LaTeX")
    render_resume.add_argument("--master", type=Path, default=settings.resume_path)
    render_resume.add_argument("--template", type=Path, default=settings.resume_template)
    auth = sub.add_parser("auth", help="connect the Gmail account teky reads and sends from")
    auth.add_argument("provider", choices=["gmail"])
    sub.add_parser("seed-demo", help="fill the database with fictional demo data")

    args = parser.parse_args()
    if args.command == "serve":
        uvicorn.run(
            "teky.api.app:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            reload=args.reload,
        )
    elif args.command == "render-resume":
        sys.stdout.write(render(load_master(args.master), None, args.template))
    elif args.command == "auth":
        asyncio.run(_auth_gmail(settings))
    elif args.command == "seed-demo":
        asyncio.run(_seed_demo(settings))


async def _auth_gmail(settings: Settings) -> None:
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
