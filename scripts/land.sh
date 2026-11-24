#!/usr/bin/env bash
# The merge queue: lands the current branch on main only after CI passed on the exact sha main
# will point at. Rebase on origin/main, push that sha to queue/<branch> for the runner, wait for
# the run, then fast-forward main. One landing at a time on this machine, so main can't move
# between the CI run and the push.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: scripts/land.sh [--fix "WHY"]

Run from a lane worktree (or the main checkout) with a clean tree. Exits nonzero, leaving main
alone, on red main, a rebase conflict, a failed or missing CI run, or main moving outside the
queue. A failed CI run gets its failed jobs rerun once; passing then lands it and logs a flake.
A run that failed only because a runner went away (scripts/ci-lost-jobs.py) is rerun up to twice
more first, without counting as that one rerun.

  --fix "WHY"        land even though main's last full CI run is red, because this commit fixes
                     it; once landed, starts a full run on main so its health can clear

  TEKY_PUSH_LOCK     lock file (default ~/.cache/teky/push.lock)
  TEKY_LAND_DIR      ledger of each branch's last land, events and flakes (default ~/.cache/teky/land)
  TEKY_LAND_POLL_S   seconds between CI status checks (default 30)
  TEKY_LAND_TIMEOUT_MIN / TEKY_LAND_QUEUED_MIN
                     give up on a CI attempt after this long in all (150) or queued without a
                     runner (30); the one automatic rerun gets the same again
EOF
}
fix=""
case "${1:-}" in
  -h | --help) usage; exit 0 ;;
  --fix)
    [[ $# == 2 && -n $2 ]] || { usage >&2; exit 2; }
    fix=$2
    ;;
  "") ;;
  *) usage >&2; exit 2 ;;
esac

poll=${TEKY_LAND_POLL_S:-30}
lock=${TEKY_PUSH_LOCK:-$HOME/.cache/teky/push.lock}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)

cd "$(git rev-parse --show-toplevel)"
branch=$(git symbolic-ref --short -q HEAD) || { echo "land: not on a branch" >&2; exit 2; }
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "land: commit or drop the changes in the working tree first" >&2
  exit 2
fi
queue=queue/${branch//[^A-Za-z0-9._-]/-}
export LAND_DIR=${TEKY_LAND_DIR:-$HOME/.cache/teky/land} LAND_BRANCH=$branch
# A broken ledger mustn't stop a land.
ledger() { python3 -I "$here/land-ledger.py" "$@" || echo "land: couldn't update the ledger ($1)" >&2; }

mkdir -p "${lock%/*}"
exec 8<>"$lock"
if ! flock -n 8; then
  echo "land: waiting for the push lock ($lock), held by $(cat "$lock" 2>/dev/null || echo unknown)"
  flock 8
fi
echo "pid $$ landing $branch from $PWD since $(date +%H:%M:%S)" >"$lock"

# Once the ledger has this land's entry, every exit records how it ended; the ledger is only
# written under the lock.
reason="" work=$(mktemp -d) started="" nap=""
finish() {
  local rc=$?
  rm -rf "$work"
  [[ -z $nap ]] || kill "$nap" 2>/dev/null || true
  if [[ -z $started ]]; then
    :
  elif [[ $reason == interrupted ]]; then
    ledger state interrupted interrupted || true
  elif ((rc == 0)); then
    ledger state landed || true
  else
    ledger state failed "${reason:-}" || true
  fi
}
trap finish EXIT
trap 'reason=interrupted; exit 130' INT TERM HUP
fail() {
  reason=$1
  echo "land: $2" >&2
  exit 1
}
# In the background, so a signal is handled at once rather than when the sleep ends.
pause() {
  sleep "$1" &
  nap=$!
  wait "$nap"
  nap=""
}

git fetch -q origin main || fail fetch "couldn't fetch origin main"
out_log=""
[[ -f /proc/$$/fd/1 ]] && out_log=$(readlink /proc/$$/fd/1)
ledger start "pid=$$" "log=$out_log"
started=1
[[ -z $fix ]] || ledger set "fix=$fix"
# Landing on a red main buries the break under more changes, so only its fix goes in. A GitHub
# outage or a broken checker mustn't stop every land, though.
health_rc=0 main_red=""
health=$(python3 -I "$here/land-status.py" main-health --fresh) || health_rc=$?
if ((health_rc == 10)); then
  if [[ -z $fix ]]; then
    echo "land: $health" >&2
    echo "land: if that red looks like a flake or a runner problem, run 'gh workflow run ci.yml --ref main' and land again once it passes" >&2
    fail main-red "main is red, so nothing else lands; land again with --fix \"<why>\" if this commit fixes main"
  fi
  main_red=1
  echo "land: $health; landing anyway as a fix: $fix"
elif ((health_rc == 3)); then
  echo "land: couldn't check main's health (gh unreachable?); landing anyway" >&2
elif ((health_rc != 0)); then
  echo "land: main's health check failed (exit $health_rc): $health; landing anyway" >&2
fi
if ! git rebase -q origin/main; then
  git rebase --abort 2>/dev/null || true
  fail rebase "$branch doesn't rebase cleanly on origin/main; rebase it by hand, then land again"
fi
ledger refresh
sha=$(git rev-parse HEAD)
if git merge-base --is-ancestor "$sha" origin/main; then
  echo "land: nothing to land, origin/main already has $branch"
  exit 0
fi

# Hooks skipped: the runner checks this sha; the push to main below runs them.
git push -q --no-verify --force origin "$sha:refs/heads/$queue" || fail push "couldn't push ${sha:0:12} to $queue"
echo "land: $(git rev-list --count origin/main.."$sha") commit(s) at ${sha:0:12} pushed to $queue; waiting for CI"

run_id=""
for _ in $(seq 1 24); do
  run_id=$(gh run list --workflow ci.yml --branch "$queue" --commit "$sha" --event push \
    --json databaseId --jq '.[0].databaseId // empty' 2>/dev/null || true)
  [[ -n $run_id ]] && break
  pause "$((poll < 5 ? poll : 5))"
done
if [[ -z $run_id ]]; then
  fail no-run "GitHub made no CI run for ${sha:0:12} on $queue within 2 minutes (check gh auth and ci.yml's push branches)"
fi

status="" conclusion="" url="" attempt=0
# Waits for an attempt after $1 to complete. Right after a rerun gh still shows the old attempt's
# result for a while, so until the new attempt shows up a read counts as a miss. gh 2.45 (WSL's)
# has no attempt field in `gh run view --json`, hence the API.
wait_run() {
  local after=$1 last="" misses=0 got st co u at
  # The push lock is held while waiting, so give up rather than block every lane forever.
  local deadline=$((SECONDS + ${TEKY_LAND_TIMEOUT_MIN:-150} * 60))
  local queued_deadline=$((SECONDS + ${TEKY_LAND_QUEUED_MIN:-30} * 60))
  status="" conclusion=""
  while :; do
    if got=$(gh api "repos/{owner}/{repo}/actions/runs/$run_id" \
      --jq '"\(.status)|\(.conclusion // "")|\(.html_url)|\(.run_attempt // 1)"' 2>/dev/null) &&
      [[ -n $got ]] && IFS="|" read -r st co u at <<<"$got" && ((at > after)); then
      status=$st conclusion=$co url=$u attempt=$at misses=0
    elif ((++misses >= 10)); then
      fail gh-unreachable "gh can't read run $run_id (auth or network); main left alone"
    fi
    [[ -n $status && $status != "$last" ]] && echo "land: CI $status $url" && last=$status
    [[ $status == completed ]] && break
    if ((SECONDS > deadline)) || { [[ $status == queued ]] && ((SECONDS > queued_deadline)); }; then
      fail runner-down "gave up waiting on CI ($status) $url; is the runner up? main left alone"
    fi
    pause "$poll"
  done
}
failed_log() {
  gh run view "$run_id" --log-failed >"$work/failed.log" 2>/dev/null || true
  ledger set "run_url=$url" "failed_tests=$(ledger parse <"$work/failed.log")"
}
# Names each failing test as new, already failing on main, or the same as this branch's last failure.
report_failure() {
  echo "land: CI $conclusion on ${sha:0:12}: $url" >&2
  tail -n 30 "$work/failed.log" >&2
  # Main's push runs mostly pass straight through the queue, so only its full runs (the nightly
  # or a manual one) say whether main itself is red.
  local main_run main_id main_conclusion main_log="" ev
  main_run=$(for ev in schedule workflow_dispatch; do
    gh run list --workflow ci.yml --branch main --status completed --event "$ev" --limit 1 \
      --json databaseId,conclusion,createdAt \
      --jq '.[0] | select(.) | "\(.createdAt)|\(.databaseId)|\(.conclusion)"' 2>/dev/null || true
  done | sort -r | head -n 1)
  IFS="|" read -r _ main_id main_conclusion <<<"$main_run"
  if [[ $main_conclusion == failure ]]; then
    main_log=$work/main.log
    gh run view "$main_id" --log-failed >"$main_log" 2>/dev/null || true
  fi
  ledger attribute ${main_log:+"$main_log"} >&2
}

wait_run 0
ledger set "run_url=$url"
lost_reruns=0
while [[ $conclusion == failure ]] && ((lost_reruns < 2)) &&
  lost=$(python3 -I "$here/ci-lost-jobs.py" "$run_id" 2>/dev/null); do
  echo "land: runner lost on $(awk '{print $2}' <<<"$lost" | sort -u | paste -sd, - | sed 's/,/, /g'); rerunning its jobs"
  gh run rerun "$run_id" --failed >/dev/null 2>&1 || break
  lost_reruns=$((lost_reruns + 1))
  ledger set "lost_reruns=$lost_reruns"
  wait_run "$attempt"
done
if [[ $conclusion == failure ]]; then
  failed_log
  echo "land: CI failure on ${sha:0:12}: $url; rerunning the failed jobs once in case it was a flake"
  if ! gh run rerun "$run_id" --failed >/dev/null 2>&1; then
    report_failure
    fail tests "couldn't start a rerun; if that was a flake, run 'gh run rerun $run_id --failed' and land again"
  fi
  first_attempt=$attempt
  wait_run "$first_attempt"
  if [[ $conclusion == success ]]; then
    echo "land: the rerun passed, so that failure counts as a flake"
    ledger set rerun=true "run_url=$url"
    ledger flakes
  else
    failed_log
    ledger set rerun=true
  fi
fi
if [[ $conclusion != success ]]; then
  if [[ ${first_attempt:-} ]] && python3 -I "$here/ci-lost-jobs.py" "$run_id" >/dev/null 2>&1; then
    fail runner-down "the rerun lost its runner too; rerun when a runner is up: 'gh run rerun $run_id --failed', then land again"
  fi
  [[ -f $work/failed.log ]] || failed_log
  report_failure
  if [[ ${first_attempt:-} ]]; then
    fail tests "the automatic rerun failed too; fix it, or if you're sure it's a flake run 'gh run rerun $run_id --failed' and land again"
  fi
  fail tests "fix it and land again (only failures are rerun automatically; 'gh run rerun $run_id --failed' reruns this one)"
fi

git fetch -q origin main || fail fetch "couldn't fetch origin main after CI; main left alone"
if ! git merge-base --is-ancestor origin/main "$sha"; then
  fail main-moved "main moved outside the queue while CI ran; land again"
fi
# The pre-push hook sees CI passed on this sha and skips its tests. It's told the run, since
# GitHub's filtered run list can lag a run's finish.
TEKY_LAND_RUN=$run_id git push -q origin "$sha:refs/heads/main" || fail push "pushing ${sha:0:12} to main failed (see above); main left alone"
git push -q --no-verify origin --delete "$queue" || echo "land: couldn't delete $queue (harmless)" >&2
echo "land: main is now ${sha:0:12}"
if [[ -n $main_red ]]; then
  if gh workflow run ci.yml --ref main >/dev/null 2>&1; then
    echo "land: started a full CI run on main so its health can clear"
  else
    echo "land: couldn't start a full CI run on main; run 'gh workflow run ci.yml --ref main'" >&2
  fi
fi
