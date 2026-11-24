#!/usr/bin/env bash
# Runs deploy/auto-update.sh against a throwaway origin and a shallow clone of it, with a stub
# docker that fails the build, the start or the migration of any commit holding a fail-build,
# fail-up or fail-migrate file, and answers `teky busy` from STUB_BUSY (only while STUB_BUSY_ON,
# if set, is checked out) or STUB_BUSY_EXIT, with the services in STUB_DOWN stopped, and gives
# container cid-<service> the log in STUB_LOGS_DIR/cid-<service> (or hangs, with STUB_LOGS_HANG).
# Needs no Docker.
set -euo pipefail

cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
export TEKY_UPDATE_CONFIG="$tmp/no-config" TEKY_BACKUP_CONFIG="$tmp/no-config"
export TEKY_UPDATE_STATE_DIR="$tmp/state" BACKUP_DIR="$tmp/backups"
export TEKY_UPDATE_BACKUP_CMD="$tmp/bin/fake-backup"
export TEKY_UPDATE_SERVER_LOCK="$tmp/server.lock" STUB_SERVER_LOCK="$tmp/server.lock"
export UPDATE_PING_URL=https://ping.invalid/check UPDATE_MIN_FREE_GIB=1
export STUB_LOG="$tmp/calls" STUB_DOCKER_ROOT="$tmp"
export PATH="$tmp/bin:$PATH"
state=$TEKY_UPDATE_STATE_DIR

mkdir -p "$tmp/bin"
cat >"$tmp/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "$(git rev-parse HEAD) $*" >>"$STUB_LOG"
unlocked() {
  if flock -n "$STUB_SERVER_LOCK" true; then
    echo "docker $* ran without the server lock held" >&2
  else
    return 1
  fi
}
case " $* " in
  " info "*) echo "$STUB_DOCKER_ROOT" ;;
  *" exec -T "*" teky busy ")
    service=${*: -3:1}
    [[ " ${STUB_DOWN:-} " != *" $service "* ]] || exit 1
    [[ -z ${STUB_BUSY_EXIT:-} ]] || exit "$STUB_BUSY_EXIT"
    if [[ -n ${STUB_BUSY:-} && ${STUB_BUSY_ON:-$(git rev-parse HEAD)} == $(git rev-parse HEAD) ]]; then
      echo "$STUB_BUSY"
      exit 3
    fi
    ;;
  " logs "*)
    [[ -z ${STUB_LOGS_HANG:-} ]] || exec sleep 30
    cat "${STUB_LOGS_DIR:-/nonexistent}/${*: -1}" 2>/dev/null
    ;;
  *" ps -a -q "*) echo "cid-${*: -1}" ;;
  *" ps --status running -q "*) [[ " ${STUB_DOWN:-} " == *" ${*: -1} "* ]] || echo 0123abcd ;;
  *" prune "*) ! unlocked "$@" ;;
  *" build "*) ! unlocked "$@" && [[ ! -f fail-build ]] ;;
  *" up "*) ! unlocked "$@" && [[ ! -f fail-up && ! -f fail-migrate ]] ;;
  *" ps "*"label=com.docker.compose.project="*) echo "${STUB_OWNER:-$PWD}" ;;
  *" ps "*) if [[ -f fail-migrate ]]; then echo 1; else echo 0; fi ;;
esac
EOF
cat >"$tmp/bin/curl" <<'EOF'
#!/usr/bin/env bash
echo "ping ${*: -1}" >>"$STUB_LOG"
EOF
cat >"$tmp/bin/fake-backup" <<'EOF'
#!/usr/bin/env bash
if flock -n "$BACKUP_DIR/.lock" true; then
  echo "backup ran without the backup lock held" >&2
  exit 1
fi
[[ ${TEKY_BACKUP_FOR_RESTORE:-} == 1 ]] || exit 1
echo "$(git rev-parse HEAD) backup" >>"$STUB_LOG"
[[ -z ${FAKE_BACKUP_FAIL:-} ]]
EOF
chmod +x "$tmp/bin"/*

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" >&2
  echo "--- calls:" >&2
  cat "$STUB_LOG" >&2
  exit 1
}

dev=$tmp/dev
server=$tmp/server
git init -q --bare -b main "$tmp/origin.git"
git init -q -b main "$dev"
git -C "$dev" remote add origin "file://$tmp/origin.git"
mkdir -p "$dev/deploy" "$dev/backend/migrations/versions"
cp "$src/deploy/auto-update.sh" "$src/deploy/stack.sh" "$dev/deploy/"
printf '.env\n.env.*\n' >"$dev/.gitignore"
echo "services: {}" >"$dev/compose.prod.yaml"
echo "# first" >"$dev/backend/migrations/versions/0001_first.py"

# commit <message> [file to create]...: fail markers last only for the commit that adds them.
commit() {
  local msg=$1 f
  shift
  rm -f "$dev/fail-build" "$dev/fail-up" "$dev/fail-migrate"
  for f in "$@"; do
    echo "$msg" >"$dev/$f"
  done
  echo "$msg" >"$dev/app.txt"
  git -C "$dev" add -A
  git -C "$dev" commit -q -m "$msg"
  git -C "$dev" push -q origin HEAD:main
  git -C "$dev" rev-parse HEAD
}
run() {
  : >"$STUB_LOG"
  status=0
  "$@" "$server/deploy/auto-update.sh" >"$tmp/out" 2>&1 || status=$?
  # The stub's prune failures are swallowed by the script, so its complaint is checked here.
  if grep -q "without the server lock" "$tmp/out"; then fail "docker ran without the server lock"; fi
}
head_is() { [[ $(git -C "$server" rev-parse HEAD) == "$1" ]] || fail "server should be on $1"; }
deployed_is() { [[ $(cat "$state/deployed") == "$1" ]] || fail "deployed should be $1"; }
# The build, backup and up steps, each with the commit checked out at the time.
steps() {
  awk '/ compose .* build$/ { print $1, "build" } / compose .* up / { print $1, "up" }
    / backup$/ { print $1, "backup" }' "$STUB_LOG"
}
no_steps() { [[ -z $(steps) ]] || fail "expected no build, up or backup"; }
pruned() { grep -q ' image prune -f$' "$STUB_LOG" && grep -q ' builder prune -f --max-used-space 5GB$' "$STUB_LOG"; }
pinged() { [[ $(grep '^ping ' "$STUB_LOG") == "ping $UPDATE_PING_URL$1" ]] || fail "expected one ping to '$1'"; }
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  grep -q "$2" "$tmp/out" || fail "output doesn't say '$2'"
}

c1=$(commit one)
git clone -q --depth 1 "file://$tmp/origin.git" "$server"
echo "SECRET=x" >"$server/deploy/.env"

echo "no-op, with no deployed file yet"
run
expect 0 "is current"
no_steps
pinged ""

echo "a changed tracked file is refused"
echo "edited" >>"$server/app.txt"
c2=$(commit two)
run
expect 1 "tracked files are changed"
head_is "$c1"
no_steps
pinged /fail
git -C "$server" checkout -q -- app.txt

echo "fetch failures fail only on the sixth run in a row"
git -C "$server" remote set-url origin "file://$tmp/nowhere.git"
for i in 1 2 3 4 5; do
  run
  expect 0 "couldn't fetch"
  pinged ""
done
run
expect 1 "6 runs in a row"
pinged /fail
git -C "$server" remote set-url origin "file://$tmp/origin.git"

echo "low disk is refused"
run env UPDATE_MIN_FREE_GIB=100000000
expect 1 "free for Docker in $tmp"
head_is "$c1"
no_steps
pinged /fail

echo "an overlapping run is left alone; a backup holding the lock too long is given up on"
mkdir -p "$state" "$BACKUP_DIR"
run flock -n "$state/lock"
expect 0 "another update is running"
no_steps
run env UPDATE_LOCK_WAIT=1 flock -n "$BACKUP_DIR/.lock"
expect 1 "held the lock for 1 seconds"
head_is "$c1"
[[ $(steps) == "$c2 build
$c1 build" ]] || fail "expected the build without the lock, then the old one rebuilt, and no up"

echo "another stack's update holding the server lock too long is given up on, uncounted"
run env UPDATE_LOCK_WAIT=1 flock -n "$TEKY_UPDATE_SERVER_LOCK"
expect 1 "another Teky on this server held the update lock for 1 seconds"
grep -q "attempt" "$tmp/out" && fail "waiting for another stack shouldn't count as an attempt"
head_is "$c1"
no_steps
pinged /fail

echo "a project whose containers belong to another checkout is refused"
run env STUB_OWNER=/home/deploy/other
expect 1 "belongs to /home/deploy/other"
head_is "$c1"
no_steps
pinged /fail

echo "update"
run
expect 0 "updated"
head_is "$c2"
deployed_is "$c2"
[[ $(steps) == "$c2 build
$c2 up" ]] || fail "expected a build and an up"
grep -q "$c2 compose -p teky-prod --env-file deploy/.env -f compose.prod.yaml up -d --wait --wait-timeout 300" "$STUB_LOG" ||
  fail "up wasn't called as expected"
pruned || fail "didn't prune after updating"
pinged ""

echo "a commit that rewrites auto-update.sh itself"
{
  head -n 1 "$dev/deploy/auto-update.sh"
  for i in $(seq 300); do echo "# padding line $i, to move every offset in the file"; done
  tail -n +2 "$dev/deploy/auto-update.sh"
} >"$tmp/script" && cat "$tmp/script" >"$dev/deploy/auto-update.sh"
c3=$(commit three)
run
expect 0 "updated"
head_is "$c3"
deployed_is "$c3"

echo "the replaced api's and worker's error lines are kept, the newest 2000, and old files pruned"
logs=$tmp/logs
mkdir -p "$logs" "$state/errors"
{
  echo '{"event": "worker.started", "level": "info"}'
  for i in $(seq 2005); do echo "{\"event\": \"jobs.failed\", \"n\": $i, \"level\": \"error\"}"; done
} >"$logs/cid-api"
{
  echo "2026-11-24T10:00:00.1Z INFO:     Application startup complete."
  echo "2026-11-24T10:00:01.1Z Traceback (most recent call last):"
  echo '2026-11-24T10:00:01.2Z   File "x.py", line 1'
  echo "2026-11-24T10:00:02.1Z 10:00:02:   1.23s ! 4f2a9c:prepare_application failed, ValueError: bad"
  echo "2026-11-24T10:00:03.1Z ERROR:    Exception in ASGI application"
} >"$logs/cid-worker"
touch -d "20 days ago" "$state/errors/old-api.jsonl"
touch "$state/errors/recent-api.jsonl"
l1=$(commit logs-one)
run env STUB_LOGS_DIR="$logs"
expect 0 "updated"
deployed_is "$l1"
saved=$(find "$state/errors" -name "$c3-*-api.jsonl")
[[ $(basename "$saved") =~ ^$c3-[0-9]{8}T[0-9]{6}Z-api\.jsonl$ ]] || fail "expected one file for the api, named by the old sha and time: '$saved'"
[[ $(wc -l <"$saved") == 2000 && $(head -n 1 "$saved") == *'"n": 6,'* ]] || fail "expected the last 2000 error lines"
worker=$(find "$state/errors" -name "$c3-*-worker.jsonl")
[[ $(cut -d' ' -f2- "$worker") == "Traceback (most recent call last):
10:00:02:   1.23s ! 4f2a9c:prepare_application failed, ValueError: bad
ERROR:    Exception in ASGI application" ]] || fail "the worker's crash lines weren't kept: $(cat "$worker")"
grep -q " logs --timestamps --since 96h cid-api$" "$STUB_LOG" || fail "the logs should be read with timestamps, from 96 h back"
[[ ! -e "$state/errors/old-api.jsonl" && -e "$state/errors/recent-api.jsonl" ]] || fail "files over 14 days old should go, newer ones stay"
[[ $(grep -n -m 1 " logs .*cid-api$" "$STUB_LOG" | cut -d: -f1) -lt $(grep -n " teky busy$" "$STUB_LOG" | tail -n 1 | cut -d: -f1) ]] ||
  fail "the logs should be saved before the last busy check, so nothing starts in between"

echo "logs that hang or can't be read don't hold up the deploy"
l2=$(commit logs-two)
SECONDS=0
run env STUB_LOGS_HANG=1 TEKY_UPDATE_LOG_SAVE_TIMEOUT=1
expect 0 "updated"
deployed_is "$l2"
((SECONDS < 15)) || fail "a hanging docker logs held the deploy up for ${SECONDS}s"
l3=$(commit logs-three)
run
expect 0 "updated"
deployed_is "$l3"
[[ -z $(find "$state/errors" -name "$l1-*" -o -name "$l2-*") ]] || fail "no error lines should mean no file"

echo "build failure goes back, and the commit is given up on after three"
c4=$(commit four fail-build)
for i in 1 2; do
  run
  expect 1 "attempt $i of 3"
  head_is "$l3"
  [[ $(steps) == "$c4 build
$l3 build" ]] || fail "expected the new build, then the old one rebuilt, and no up"
  pinged /fail
done
run
expect 1 "failed 3 times"
run
expect 1 "failed before"
no_steps
pinged /fail
c5=$(commit five)
run
expect 0 "updated"
deployed_is "$c5"

echo "health failure without a migration rolls back"
c6=$(commit six fail-up)
run
expect 1 "rolled back to"
grep -q "attempt 1 of 3" "$tmp/out" || fail "a health failure should count as an attempt"
head_is "$c5"
deployed_is "$c5"
[[ $(steps) == "$c6 build
$c6 up
$c5 build
$c5 up" ]] || fail "expected the new commit built and started, then the old one"
pruned || fail "didn't prune after rolling back"
pinged /fail

echo "a migration that fails to apply rolls back"
c7=$(commit seven backend/migrations/versions/0002_seven.py fail-migrate)
run
expect 1 "rolled back to"
head_is "$c5"
[[ $(steps) == "$c7 build
$c7 backup
$c7 up
$c5 build
$c5 up" ]] || fail "expected a backup, the new commit, then the old one"

echo "health failure after a migration ran backs up and stays put"
c8=$(commit eight backend/migrations/versions/0002_seven.py fail-up)
run
expect 1 "section 9"
head_is "$c8"
deployed_is "$c5"
[[ $(steps) == "$c8 build
$c8 backup
$c8 up" ]] || fail "expected a build, a backup and an up, then no rollback"
run
expect 1 "failed before"
no_steps

echo "a failed backup stops a migration update"
c9=$(commit nine backend/migrations/versions/0002_seven.py)
git -C "$server" checkout -q --detach "$c5"
run env FAKE_BACKUP_FAIL=1
expect 1 "the backup failed"
head_is "$c5"
[[ $(steps) == "$c9 build
$c9 backup
$c5 build" ]] || fail "expected no up after a failed backup"
run
expect 0 "updated"
deployed_is "$c9"

echo "a run cut off after the checkout is finished by the next"
c10=$(commit ten)
git -C "$server" fetch -q --depth 1 origin main
git -C "$server" checkout -q --detach "$c10"
run
expect 0 "updated"
deployed_is "$c10"
[[ $(steps) == "$c10 build
$c10 up" ]] || fail "expected the cut-off update to be built and started"

echo "a damaged deployed file falls back to what's checked out"
c11=$(commit eleven)
printf 'c1' >"$state/deployed"
run
expect 0 "updated"
deployed_is "$c11"

echo "low disk is pruned first"
run env UPDATE_MIN_FREE_GIB=100000000
expect 0 "is current"
c12=$(commit twelve)
run env UPDATE_MIN_FREE_GIB=100000000
expect 1 "free for Docker in $tmp"
pruned || fail "didn't prune before refusing for low disk"
no_steps

echo "a stack that follows live ignores main"
git -C "$dev" push -q origin "$c11:refs/heads/live"
echo "UPDATE_BRANCH=live" >"$TEKY_UPDATE_CONFIG"
run
expect 0 "is current"
head_is "$c11"
no_steps
git -C "$dev" push -q origin "$c12:refs/heads/live"
run
expect 0 "updated"
deployed_is "$c12"
echo "UPDATE_BRANCH=bad..name" >"$TEKY_UPDATE_CONFIG"
run
expect 1 "isn't a branch name"
rm "$TEKY_UPDATE_CONFIG"

echo "busy before the build waits, without building or counting an attempt"
b1=$(commit busy-one)
run env STUB_BUSY="preparing application x"
expect 0 "${c12:0:7} -> ${b1:0:7}: waiting: preparing application x"
grep -q "attempt" "$tmp/out" && fail "waiting shouldn't count as an attempt"
head_is "$c12"
deployed_is "$c12"
no_steps
pinged ""
[[ -f $state/busy-since ]] || fail "busy-since wasn't recorded"
since=$(($(date +%s) - 60))
echo "$since" >"$state/busy-since"

echo "busy only once built goes back to the running commit, and idle before it keeps the clock"
run env STUB_BUSY="submitting application x" STUB_BUSY_ON="$b1"
expect 0 "waiting: submitting application x"
head_is "$c12"
deployed_is "$c12"
[[ $(steps) == "$b1 build
$c12 build" ]] || fail "expected the new build, then the old one rebuilt, and no up"
[[ $(cat "$state/busy-since") == "$since" ]] || fail "busy-since should keep when it started"
pinged ""

echo "busy past UPDATE_BUSY_ALERT_HOURS fails the run, still without updating"
echo $(($(date +%s) - 7 * 3600)) >"$state/busy-since"
run env STUB_BUSY="preparing application x"
expect 1 "waiting: preparing application x, for 7 hours now"
head_is "$c12"
no_steps
pinged /fail
run env STUB_BUSY="preparing application x" STUB_BUSY_ON="$b1"
expect 1 "waiting: preparing application x, for 7 hours now"
head_is "$c12"
[[ $(steps) == "$b1 build
$c12 build" ]] || fail "expected the alert only after going back to the running commit"
run env UPDATE_BUSY_ALERT_HOURS=soon
expect 1 "UPDATE_BUSY_ALERT_HOURS must be a whole number"

echo "a run that ends any other way than waiting starts the clock again"
echo $(($(date +%s) - 7 * 3600)) >"$state/busy-since"
run env UPDATE_MIN_FREE_GIB=100000000
expect 1 "free for Docker"
[[ ! -e $state/busy-since ]] || fail "busy-since should go when a run doesn't end waiting"

echo "idle again, the update lands and busy-since goes"
run
expect 0 "updated"
deployed_is "$b1"
[[ ! -e $state/busy-since ]] || fail "busy-since should go once it's idle"

echo "busy after the migration backup goes back without starting"
b2=$(commit busy-two backend/migrations/versions/0003_busy.py)
run env STUB_BUSY="tailoring the resume for application x" STUB_BUSY_ON="$b2"
expect 0 "waiting: tailoring the resume for application x"
head_is "$b1"
deployed_is "$b1"
[[ $(steps) == "$b2 build
$b2 backup
$b1 build" ]] || fail "expected the build and backup, then the old one rebuilt, and no up"
flock -n "$BACKUP_DIR/.lock" true || fail "the backup lock should be released"
rm "$state/busy-since"

echo "an image without teky busy updates anyway"
run env STUB_BUSY_EXIT=2
expect 0 "couldn't tell whether it's busy (exit 2); updating anyway"
deployed_is "$b2"

echo "with the api down the worker is asked, and with both down it's idle"
b3=$(commit busy-three)
run env STUB_DOWN=api STUB_BUSY="submitting application x"
expect 0 "waiting: submitting application x"
head_is "$b2"
grep -q " exec -T worker teky busy$" "$STUB_LOG" || fail "the worker wasn't asked"
run env STUB_DOWN="api worker" STUB_BUSY="submitting application x"
expect 0 "updated"
grep -q "couldn't tell" "$tmp/out" && fail "stopped containers shouldn't be reported"
deployed_is "$b3"

echo "a second stack takes its project from deploy/.env, with its own state and the shared lock"
echo "COMPOSE_PROJECT_NAME=teky-second" >>"$server/deploy/.env"
xdg=(env -u TEKY_UPDATE_STATE_DIR -u TEKY_UPDATE_SERVER_LOCK XDG_STATE_HOME="$tmp/xdg"
  STUB_SERVER_LOCK="$tmp/xdg/teky-update/server.lock")
c13=$(commit thirteen)
run "${xdg[@]}"
expect 0 "${b3:0:7} -> ${c13:0:7}: updated"
[[ $(cat "$tmp/xdg/teky-update/teky-second/deployed") == "$c13" ]] || fail "deployed wasn't kept under the project's name"
grep -q "$c13 compose -p teky-second --env-file deploy/.env -f compose.prod.yaml up " "$STUB_LOG" ||
  fail "up didn't use the project from deploy/.env"
c14=$(commit fourteen)
run "${xdg[@]}" UPDATE_LOCK_WAIT=1 flock -n "$tmp/xdg/teky-update/server.lock"
expect 1 "held the update lock"
no_steps
echo "COMPOSE_PROJECT_NAME=Teky Second" >>"$server/deploy/.env"
run "${xdg[@]}"
expect 1 "must be lowercase"
no_steps

echo "stack names and backup dirs"
# shellcheck source=deploy/stack.sh
source "$src/deploy/stack.sh"
printf 'A=1\nCOMPOSE_PROJECT_NAME="teky-second" \n' >"$tmp/env"
[[ $(stack_project "$tmp/env") == teky-second ]] || fail "quoted COMPOSE_PROJECT_NAME wasn't read"
printf 'export COMPOSE_PROJECT_NAME=teky-third\n' >"$tmp/env"
[[ $(stack_project "$tmp/env") == teky-third ]] || fail "exported COMPOSE_PROJECT_NAME wasn't read"
[[ $(stack_project "$tmp/missing") == teky-prod ]] || fail "no deploy/.env should mean teky-prod"
[[ $(stack_backup_dir teky-prod) == /var/backups/teky ]] || fail "teky-prod's backups moved"
[[ $(stack_backup_dir teky-second) == /var/backups/teky-second ]] || fail "a second stack shares backups"

echo "auto-update: all passed"
