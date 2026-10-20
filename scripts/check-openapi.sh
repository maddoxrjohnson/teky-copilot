#!/usr/bin/env bash
# Fails when web/openapi.json has drifted from the API. With --write, regenerates it instead
# (then run `pnpm gen:api` in web/ to refresh the client types).
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
snapshot="$root/web/openapi.json"

cd "$root/backend"
uv run --frozen python - "$snapshot" "${1:-}" <<'PY'
import json
import sys
from pathlib import Path

from teky.api.app import create_app
from teky.config import Settings

snapshot, mode = Path(sys.argv[1]), sys.argv[2]
# No .env, so local settings can't leak into the schema.
schema = create_app(Settings(_env_file=None)).openapi()

if mode == "--write":
    snapshot.write_text(json.dumps(schema, indent=2) + "\n")
elif json.loads(snapshot.read_text()) != schema:
    sys.exit(f"{snapshot} is out of date; run scripts/check-openapi.sh --write")
PY

if [[ "${1:-}" == "--write" ]] && command -v pnpm >/dev/null; then
  (cd "$root/web" && pnpm exec prettier --write openapi.json >/dev/null)
fi
