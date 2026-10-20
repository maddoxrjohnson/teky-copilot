import argparse
import sys
from pathlib import Path

import uvicorn

from teky.config import get_settings
from teky.resume.models import load_master
from teky.resume.render import render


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
