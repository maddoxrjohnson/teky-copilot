#!/usr/bin/env bash
# Prints, as JSON, where a hosted Teky's real applications got stuck (teky practice report
# --real --json, which only reads). Its remote command is fixed: nothing typed here reaches
# the server's shell.
# usage: scripts/hosted-stops.sh quinn|maddox
# Exits 3 with {"error":"not_on_live"} when that Teky runs a commit from before --real.
set -euo pipefail

case "${1:-}:$#" in
  quinn:1) dir=teky project=teky-prod ;;
  maddox:1) dir=teky-maddox project=teky-maddox ;;
  *)
    echo "usage: scripts/hosted-stops.sh quinn|maddox" >&2
    exit 2
    ;;
esac

cd "$(dirname "$0")/.."
# The same server promote-live.sh reaches; both Tekys run there.
config=${TEKY_PROMOTE_CONFIG:-deploy/.env.promote}
host=${TEKY_DEPLOY_SSH:-}
if [[ -z $host && -f "$config" ]]; then
  # Read, never sourced: a line in the file must not run.
  while IFS= read -r line || [[ -n $line ]]; do
    if [[ $line =~ ^[[:space:]]*(export[[:space:]]+)?PROMOTE_SSH=(.*)$ ]]; then
      host=${BASH_REMATCH[2]}
      host=${host%"${host##*[![:space:]]}"}
      host=${host//[\'\"]/}
    fi
  done <"$config"
fi
if [[ -z $host ]]; then
  echo "hosted-stops: set PROMOTE_SSH in $config (see deploy/promote.env.example) or TEKY_DEPLOY_SSH" >&2
  exit 2
fi
if ! [[ $host =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$ || $host =~ ^[A-Za-z0-9._-]+$ ]] || [[ $host == -* ]]; then
  echo "hosted-stops: '$host' isn't an ssh host (user@host or an alias)" >&2
  exit 2
fi
remote="cd ~/$dir && timeout 60 docker compose -p $project --env-file deploy/.env -f compose.prod.yaml exec -T api teky practice report --real --json"

err=$(mktemp)
trap 'rm -f "$err"' EXIT
status=0
ssh -o BatchMode=yes -o ConnectTimeout=15 -- "$host" "$remote" 2>"$err" || status=$?
if [[ $status == 2 ]] && grep -q "unrecognized arguments: --real" "$err"; then
  echo '{"error":"not_on_live"}'
  exit 3
fi
cat "$err" >&2
exit "$status"
