#!/usr/bin/env bash
# The merge queue: lands the current branch on main only after CI passed on the exact sha main
# will point at. Rebase on origin/main, push that sha to queue/<branch> for the runner, wait for
# the run, then fast-forward main. One landing at a time on this machine, so main can't move
# between the CI run and the push.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: scripts/land.sh

Run from a lane worktree (or the main checkout) with a clean tree. Exits nonzero, leaving main
alone, on a rebase conflict, a failed or missing CI run, or main moving outside the queue.

  TEKY_PUSH_LOCK     lock file (default ~/.cache/teky/push.lock)
  TEKY_LAND_POLL_S   seconds between CI status checks (default 30)
  TEKY_LAND_TIMEOUT_MIN / TEKY_LAND_QUEUED_MIN
                     give up after this long in all (150) or queued without a runner (30)
EOF
}
case "${1:-}" in
  -h | --help) usage; exit 0 ;;
  "") ;;
  *) usage >&2; exit 2 ;;
esac

poll=${TEKY_LAND_POLL_S:-30}
lock=${TEKY_PUSH_LOCK:-$HOME/.cache/teky/push.lock}

cd "$(git rev-parse --show-toplevel)"
branch=$(git symbolic-ref --short -q HEAD) || { echo "land: not on a branch" >&2; exit 2; }
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "land: commit or drop the changes in the working tree first" >&2
  exit 2
fi
queue=queue/${branch//[^A-Za-z0-9._-]/-}

mkdir -p "${lock%/*}"
exec 8<>"$lock"
if ! flock -n 8; then
  echo "land: waiting for the push lock ($lock), held by $(cat "$lock" 2>/dev/null || echo unknown)"
  flock 8
fi
echo "pid $$ landing $branch from $PWD since $(date +%H:%M:%S)" >"$lock"

git fetch -q origin main
if ! git rebase -q origin/main; then
  git rebase --abort 2>/dev/null || true
  echo "land: $branch doesn't rebase cleanly on origin/main; rebase it by hand, then land again" >&2
  exit 1
fi
sha=$(git rev-parse HEAD)
if git merge-base --is-ancestor "$sha" origin/main; then
  echo "land: nothing to land, origin/main already has $branch"
  exit 0
fi

# Hooks skipped: the runner checks this sha; the push to main below runs them.
git push -q --no-verify --force origin "$sha:refs/heads/$queue"
echo "land: $(git rev-list --count origin/main.."$sha") commit(s) at ${sha:0:12} pushed to $queue; waiting for CI"

run_id=""
for _ in $(seq 1 24); do
  run_id=$(gh run list --workflow ci.yml --branch "$queue" --commit "$sha" --event push \
    --json databaseId --jq '.[0].databaseId // empty' 2>/dev/null || true)
  [[ -n $run_id ]] && break
  sleep "$((poll < 5 ? poll : 5))"
done
if [[ -z $run_id ]]; then
  echo "land: GitHub made no CI run for ${sha:0:12} on $queue within 2 minutes (check gh auth and ci.yml's push branches)" >&2
  exit 1
fi

# The push lock is held while waiting, so give up rather than block every lane forever.
deadline=$((SECONDS + ${TEKY_LAND_TIMEOUT_MIN:-150} * 60))
queued_deadline=$((SECONDS + ${TEKY_LAND_QUEUED_MIN:-30} * 60))
last="" misses=0 status="" conclusion="" url=""
while :; do
  if state=$(gh run view "$run_id" --json status,conclusion,url \
    --jq '"\(.status)|\(.conclusion // "")|\(.url)"' 2>/dev/null) && [[ -n $state ]]; then
    IFS="|" read -r status conclusion url <<<"$state"
    misses=0
  elif ((++misses >= 10)); then
    echo "land: gh can't read run $run_id (auth or network); main left alone" >&2
    exit 1
  fi
  [[ -n $status && $status != "$last" ]] && echo "land: CI $status $url" && last=$status
  [[ $status == completed ]] && break
  if ((SECONDS > deadline)) || { [[ $status == queued ]] && ((SECONDS > queued_deadline)); }; then
    echo "land: gave up waiting on CI ($status) $url; is the runner up? main left alone" >&2
    exit 1
  fi
  sleep "$poll"
done
if [[ $conclusion != success ]]; then
  echo "land: CI $conclusion on ${sha:0:12}: $url" >&2
  gh run view "$run_id" --log-failed 2>/dev/null | tail -n 30 >&2 || true
  echo "land: if that was a flake, run 'gh run rerun $run_id --failed' and land again (it waits on the rerun)" >&2
  exit 1
fi

git fetch -q origin main
if ! git merge-base --is-ancestor origin/main "$sha"; then
  echo "land: main moved outside the queue while CI ran; land again" >&2
  exit 1
fi
# The pre-push hook sees CI passed on this sha and skips its tests.
git push -q origin "$sha:refs/heads/main"
git push -q --no-verify origin --delete "$queue" || echo "land: couldn't delete $queue (harmless)" >&2
echo "land: main is now ${sha:0:12}"
