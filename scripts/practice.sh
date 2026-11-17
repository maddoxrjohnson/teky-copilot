#!/usr/bin/env bash
# Practice fills of real job forms. Dry run is forced here, whatever .env says, so nothing
# started from this script can submit.
set -euo pipefail

case "${1:-}" in
  pick | run | prepare | report | capture) ;;
  *)
    echo "usage: scripts/practice.sh pick|run [--n N] | prepare [--after-fix] <app-id>... | report | capture <app-id>" >&2
    exit 2
    ;;
esac

cd "$(dirname "$0")/../backend"
export TEKY_APPLY_DRY_RUN=true
# The browser's system libraries, where the worker finds them too.
export LD_LIBRARY_PATH="$HOME/.cache/teky-libs/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
exec uv run teky practice "$@"
