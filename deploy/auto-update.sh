#!/usr/bin/env bash
# Brings the hosted stack up to its branch on origin (UPDATE_BRANCH, main by default) whenever
# it moves; teky-update@<checkout>.timer runs it every 5 minutes. Backs up first when the new commit changes migrations, and goes back to the old
# commit when the new one won't build or come up healthy, unless its migrations have run.
# deploy/README.md section 8 has the setup. Settings come from deploy/.env.update.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=deploy/stack.sh
source deploy/stack.sh
config=${TEKY_UPDATE_CONFIG:-deploy/.env.update}
if [[ -f "$config" ]]; then
  # shellcheck disable=SC1090
  source "$config"
fi
UPDATE_BRANCH=${UPDATE_BRANCH:-main}
UPDATE_PING_URL=${UPDATE_PING_URL:-}
UPDATE_WAIT_TIMEOUT=${UPDATE_WAIT_TIMEOUT:-300}
UPDATE_LOCK_WAIT=${UPDATE_LOCK_WAIT:-1800}
UPDATE_MIN_FREE_GIB=${UPDATE_MIN_FREE_GIB:-5}
UPDATE_BUILD_CACHE_GIB=${UPDATE_BUILD_CACHE_GIB:-5}
UPDATE_FETCH_TRIES=${UPDATE_FETCH_TRIES:-6}
env_file=${TEKY_COMPOSE_ENV_FILE:-deploy/.env}
project=${TEKY_COMPOSE_PROJECT:-$(stack_project "$env_file")}
state_root=${XDG_STATE_HOME:-$HOME/.local/state}/teky-update
state_dir=${TEKY_UPDATE_STATE_DIR:-$state_root/$project}
# Shared by every stack on the server: builds, starts and prunes take turns, since two at once
# don't fit in its memory and a prune can delete what another build is using.
server_lock=${TEKY_UPDATE_SERVER_LOCK:-$state_root/server.lock}
backup_cmd=${TEKY_UPDATE_BACKUP_CMD:-deploy/backup.sh}
migrations=backend/migrations/versions/
max_attempts=3
# Where backup.sh and restore.sh keep their lock, found the way they find it.
backup_dir=$(
  config=${TEKY_BACKUP_CONFIG:-deploy/.env.backup}
  if [[ -f "$config" ]]; then
    # shellcheck disable=SC1090
    source "$config"
  fi
  echo "${BACKUP_DIR:-$(stack_backup_dir "$project")}"
)

say() { echo "update: $*"; }
die() {
  echo "update: $*" >&2
  exit 1
}
ping() {
  [[ -n "$UPDATE_PING_URL" ]] || return 0
  curl -fsS -m 10 --retry 2 -o /dev/null "${UPDATE_PING_URL%/}$1" || echo "update: couldn't reach the ping URL" >&2
}
dc() { docker compose -p "$project" --env-file "$env_file" -f compose.prod.yaml "$@"; }
up() { dc up -d --wait --wait-timeout "$UPDATE_WAIT_TIMEOUT"; }
short() { git rev-parse --short "$1"; }
failed_before() { [[ -f "$state_dir/failed" ]] && grep -qx "$1" "$state_dir/failed"; }

# A commit is given up on only after a few failures, so a short glitch doesn't block it.
# Prints what happens next, for the run's log line.
attempt_failed() {
  local n=1 prev count
  if [[ -f "$state_dir/attempts" ]] && read -r prev count <"$state_dir/attempts" && [[ $prev == "$1" ]]; then
    n=$((count + 1))
  fi
  if ((n >= max_attempts)); then
    echo "$1" >>"$state_dir/failed"
    rm -f "$state_dir/attempts"
    echo "failed $n times, so it won't be tried again"
  else
    echo "$1 $n" >"$state_dir/attempts"
    echo "attempt $n of $max_attempts; trying again next run"
  fi
}

migrations_changed() {
  local a b
  # A commit missing here counts as a change, so the backup still runs.
  a=$(git ls-tree -r "$1" -- "$migrations") || return 0
  b=$(git ls-tree -r "$2" -- "$migrations") || return 0
  [[ "$a" != "$b" ]]
}

# Whether migrate ran to the end on the last up. migrate runs every migration in one
# transaction, so when it failed the database is as it was.
migrate_succeeded() {
  [[ $(dc ps -a --format '{{.ExitCode}}' migrate 2>/dev/null) == 0 ]]
}

prune() {
  # Every backend change leaves a dangling image of about a gigabyte.
  docker image prune -f >/dev/null || say "couldn't prune images"
  docker builder prune -f --max-used-space "${UPDATE_BUILD_CACHE_GIB}GB" >/dev/null || say "couldn't prune the build cache"
}

# A function, so bash has read all of it before the checkout replaces this file.
main() {
  mkdir -p "$state_dir"
  exec 8>"$state_dir/lock"
  if ! flock -n 8; then
    say "another update is running; leaving it to that one"
    return 0
  fi
  # Every run pings, no-ops included, so the monitor also notices the timer stopping.
  trap 'status=$?; if ((status)); then ping /fail; else ping ""; fi' EXIT

  local v
  for v in UPDATE_WAIT_TIMEOUT UPDATE_LOCK_WAIT UPDATE_MIN_FREE_GIB UPDATE_BUILD_CACHE_GIB UPDATE_FETCH_TRIES; do
    [[ "${!v}" =~ ^[1-9][0-9]*$ ]] || die "$v must be a whole number, got '${!v}'"
  done
  git check-ref-format "refs/heads/$UPDATE_BRANCH" || die "UPDATE_BRANCH isn't a branch name: '$UPDATE_BRANCH'"
  stack_owned_here "$project" || exit 1
  [[ -z $(git status --porcelain --untracked-files=no) ]] ||
    die "tracked files are changed in $PWD (see git status); not updating"

  local fetch_failures=0
  if ! git fetch -q --depth 1 origin "refs/heads/$UPDATE_BRANCH"; then
    [[ -f "$state_dir/fetch-failures" ]] && fetch_failures=$(<"$state_dir/fetch-failures")
    fetch_failures=$((fetch_failures + 1))
    echo "$fetch_failures" >"$state_dir/fetch-failures"
    ((fetch_failures < UPDATE_FETCH_TRIES)) || die "couldn't fetch $UPDATE_BRANCH from origin, $fetch_failures runs in a row"
    say "couldn't fetch $UPDATE_BRANCH from origin; trying again next run"
    return 0
  fi
  rm -f "$state_dir/fetch-failures"

  # What's running, which isn't HEAD when a run was cut off between checkout and start.
  local deployed new from migrating=0 note
  deployed=$(cat "$state_dir/deployed" 2>/dev/null || true)
  git rev-parse -q --verify "$deployed^{commit}" >/dev/null 2>&1 || deployed=$(git rev-parse HEAD)
  new=$(git rev-parse FETCH_HEAD)
  from="$(short "$deployed") -> $(short "$new")"

  # Failing again keeps the monitor down until the branch moves on.
  if failed_before "$new"; then
    die "$UPDATE_BRANCH is still at $(short "$new"), which failed before (see the earlier runs' logs); not retrying it. Delete its line in $state_dir/failed to retry"
  fi
  if [[ "$new" == "$deployed" ]]; then
    say "$(short "$new") is current"
    return 0
  fi

  mkdir -p "$(dirname "$server_lock")"
  exec 7>"$server_lock"
  if ! flock -w "$UPDATE_LOCK_WAIT" 7; then
    die "$from: another Teky on this server held the update lock for $UPDATE_LOCK_WAIT seconds; trying again next run"
  fi

  local root free
  root=$(docker info -f '{{.DockerRootDir}}' 2>/dev/null) || root=/
  [[ -d "$root" ]] || root=/
  free=$(df -B1 --output=avail "$root" | tail -n 1 | tr -d ' ')
  if ((free < UPDATE_MIN_FREE_GIB * 1024 * 1024 * 1024)); then
    prune
    free=$(df -B1 --output=avail "$root" | tail -n 1 | tr -d ' ')
  fi
  ((free >= UPDATE_MIN_FREE_GIB * 1024 * 1024 * 1024)) ||
    die "$from: only $((free / 1024 / 1024)) MiB free for Docker in $root, want $UPDATE_MIN_FREE_GIB GiB; not updating"

  # Built without the backup lock, so a long build doesn't make the nightly backup skip.
  say "building $(short "$new")"
  git checkout -q --detach "$new"
  if ! dc build; then
    note=$(attempt_failed "$new")
    git checkout -q --detach "$deployed"
    # The containers never stopped, but a partial build may have retagged some images, which
    # the next restart would pick up.
    dc build || die "$from: build failed ($note), and rebuilding $(short "$deployed") failed too; the containers still run it, but check before restarting anything"
    die "$from: build failed ($note); back on $(short "$deployed")"
  fi

  (umask 077 && mkdir -p "$backup_dir") || die "can't create $backup_dir for the backup lock"
  exec 9>"$backup_dir/.lock"
  if ! flock -w "$UPDATE_LOCK_WAIT" 9; then
    git checkout -q --detach "$deployed"
    dc build || true
    die "$from: a backup or restore held the lock for $UPDATE_LOCK_WAIT seconds; back on $(short "$deployed")"
  fi

  if migrations_changed "$deployed" "$new"; then
    migrating=1
    say "$from changes migrations; backing up first"
    # The restore mode skips backup.sh's own lock (held here), its pruning and its ping.
    if ! TEKY_BACKUP_FOR_RESTORE=1 "$backup_cmd"; then
      git checkout -q --detach "$deployed"
      dc build || true
      die "$from: the backup failed, so nothing was updated"
    fi
  fi

  say "starting $(short "$new")"
  if up; then
    echo "$new" >"$state_dir/deployed.tmp" && mv "$state_dir/deployed.tmp" "$state_dir/deployed"
    rm -f "$state_dir/attempts"
    exec 9>&-
    prune
    say "$from: updated"
    return 0
  fi
  if ((migrating)) && migrate_succeeded; then
    echo "$new" >>"$state_dir/failed"
    die "$from: didn't come up healthy after its migrations ran, so it was left in place. Roll back by hand (deploy/README.md section 9)"
  fi
  note=$(attempt_failed "$new")
  git checkout -q --detach "$deployed"
  if dc build && up; then
    exec 9>&-
    prune
    die "$from: didn't come up healthy ($note); rolled back to $(short "$deployed")"
  fi
  die "$from: didn't come up healthy ($note), and rolling back to $(short "$deployed") failed too; the site may be down"
}

main "$@"; exit
