#!/usr/bin/env bash
# Serves the API for the Playwright suite (web/playwright.config.ts starts it) on a database that
# is dropped, migrated and seeded with demo data on every run, since the suite approves things.
set -euo pipefail

cd "$(dirname "$0")/../backend"

uv run --frozen python - <<'PY'
import asyncio
import sys

import asyncpg
from sqlalchemy.engine import make_url

from teky.config import Settings

url = make_url(str(Settings().database_url))
if not url.database or not url.database.endswith("_e2e"):
    sys.exit(f"refusing to reset {url.database!r}: the e2e database name must end in _e2e")


async def reset() -> None:
    conn = await asyncpg.connect(
        user=url.username, password=url.password, host=url.host, port=url.port, database="postgres"
    )
    try:
        await conn.execute(f'drop database if exists "{url.database}" with (force)')
        await conn.execute(f'create database "{url.database}"')
    finally:
        await conn.close()


asyncio.run(reset())
PY

uv run --frozen alembic upgrade head
# Seeding needs demo mode, which also swaps in the example profile and resume for it.
TEKY_DEMO=1 uv run --frozen teky seed-demo
exec uv run --frozen teky serve --port "${E2E_API_PORT:-8100}"
