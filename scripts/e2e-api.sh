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

# Fresh copies of the example files, under the example names for the demo seed and the real
# names for the server, so the suite never reads or changes the repo's own files. The extension's
# suite sets no data dir and reads the examples in place.
if [[ -n "${E2E_DATA_DIR:-}" ]]; then
  data="$E2E_DATA_DIR"
  case "$data" in
    */var/e2e/data) ;;
    *) echo "refusing to reset $data: it must end in var/e2e/data" >&2; exit 1 ;;
  esac
  rm -rf "$data"
  mkdir -p "$data/resume"
  for name in profile preferences; do
    cp "../$name.example.yaml" "$data/$name.example.yaml"
    cp "../$name.example.yaml" "$data/$name.yaml"
  done
  cp ../resume/example.yaml "$data/resume/example.yaml"
  cp ../resume/example.yaml "$data/resume/master.yaml"
fi

uv run --frozen alembic upgrade head
# Seeding needs demo mode, which also swaps in the example profile and resume for it.
TEKY_DEMO=1 uv run --frozen teky seed-demo
exec uv run --frozen teky serve --port "${E2E_API_PORT:-8100}"
