#!/usr/bin/env bash
# Moves the live branch, which the first hosted Teky follows, to a commit the second one (the
# one that follows main) is already running. deploy/README.md section 12.
# usage: scripts/promote-live.sh <sha>
set -euo pipefail

die() {
  echo "promote: $*" >&2
  exit 1
}

[[ $# == 1 && -n $1 && $1 != -* ]] || die "usage: scripts/promote-live.sh <sha>"
cd "$(dirname "$0")/.."
config=${TEKY_PROMOTE_CONFIG:-deploy/.env.promote}
if [[ -f "$config" ]]; then
  # shellcheck disable=SC1090
  source "$config"
fi
PROMOTE_SSH=${PROMOTE_SSH:-}
PROMOTE_PROJECT=${PROMOTE_PROJECT:-}
[[ -n $PROMOTE_SSH && -n $PROMOTE_PROJECT ]] || die "set PROMOTE_SSH and PROMOTE_PROJECT in $config (see deploy/promote.env.example)"
[[ $PROMOTE_PROJECT =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "PROMOTE_PROJECT isn't a compose project name: '$PROMOTE_PROJECT'"

git fetch -q origin main live || die "couldn't fetch main and live from origin (does live exist yet?)"
sha=$(git rev-parse -q --verify "$1^{commit}") || die "no commit $1 here (fetch it first?)"
short=$(git rev-parse --short "$sha")
live=$(git rev-parse origin/live)

[[ $sha != "$live" ]] || {
  echo "promote: $short is already live"
  exit 0
}
git merge-base --is-ancestor "$sha" origin/main || die "$short isn't on main"
git merge-base --is-ancestor "$live" "$sha" ||
  die "$short doesn't come after live ($(git rev-parse --short "$live")), so it would move live backwards or sideways"

# The updater writes this only after the commit came up healthy.
running=$(ssh -o BatchMode=yes "$PROMOTE_SSH" cat ".local/state/teky-update/$PROMOTE_PROJECT/deployed") ||
  die "couldn't read what $PROMOTE_PROJECT runs over ssh"
[[ $running == "$sha" ]] ||
  die "$PROMOTE_PROJECT runs ${running:0:7}, not $short; promote only what you've tried there"

# No hook: the commit is already on main, so the pre-push checks passed for it there.
git push -q --no-verify origin "$sha:refs/heads/live"
echo "promote: live is now $short; the first Teky picks it up within 5 minutes"
