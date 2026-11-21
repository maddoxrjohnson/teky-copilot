#!/usr/bin/env bash
# Runs deploy/fresh-start.sh against a stub docker that logs every call, answers `teky busy` from
# STUB_BUSY or STUB_BUSY_EXIT, has the services in STUB_DOWN stopped and no volume when
# STUB_NO_VOLUME is set. Checks the refusals, the dry run and the order of a real run. Needs no
# Docker.
set -euo pipefail

cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export TEKY_COMPOSE_ENV_FILE="$tmp/env" TEKY_BACKUP_CONFIG="$tmp/no-config"
export BACKUP_DIR="$tmp/backups" TEKY_UPDATE_STATE_DIR="$tmp/update-state"
export TEKY_FRESH_START_BACKUP_CMD="$tmp/bin/fake-backup"
export STUB_LOG="$tmp/calls"
export PATH="$tmp/bin:$PATH"
project=teky-fresh-test
host=fresh.example.com
cat >"$tmp/env" <<EOF
COMPOSE_PROJECT_NAME=$project
TEKY_PUBLIC_URL="https://$host/"
EOF

mkdir -p "$tmp/bin"
cat >"$tmp/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >>"$STUB_LOG"
case " $* " in
  *" down "* | " volume rm "*) echo "stub: refused $*" >&2; exit 1 ;;
  *" exec -T postgres psql "*) [[ -z ${STUB_PSQL_FAIL:-} ]] || exit 1 ;;
  *" exec -T "*" teky busy ")
    service=${*: -3:1}
    [[ " ${STUB_DOWN:-} " != *" $service "* ]] || exit 1
    [[ -z ${STUB_BUSY_EXIT:-} ]] || exit "$STUB_BUSY_EXIT"
    if [[ -n ${STUB_BUSY:-} ]]; then
      echo "$STUB_BUSY"
      exit 3
    fi
    ;;
  " volume inspect "*) [[ -z ${STUB_NO_VOLUME:-} ]] ;;
  *" ps --status running -q "*) [[ " ${STUB_DOWN:-} " == *" ${*: -1} "* ]] || echo 0123abcd ;;
  *" ps --status running --services "*)
    for s in postgres redis api worker web; do
      [[ " ${STUB_DOWN:-} " == *" $s "* ]] || echo "$s"
    done
    ;;
  *" ps "*"label=com.docker.compose.project="*) echo "${STUB_OWNER:-$PWD}" ;;
  " run "*" ls -A /data"*) printf '%s\n' artifacts preferences.yaml profile.yaml resume secrets sign-ins ;;
esac
EOF
cat >"$tmp/bin/fake-backup" <<'EOF'
#!/usr/bin/env bash
if flock -n "$BACKUP_DIR/.lock" true; then
  echo "backup ran without the backup lock held" >&2
  exit 1
fi
[[ ${TEKY_BACKUP_FOR_RESTORE:-} == 1 ]] || exit 1
[[ ${TEKY_COMPOSE_PROJECT:-} == teky-fresh-test ]] || { echo "backup got project '${TEKY_COMPOSE_PROJECT:-}'" >&2; exit 1; }
echo "backup" >>"$STUB_LOG"
[[ -z ${FAKE_BACKUP_FAIL:-} ]] || exit 1
mkdir -p "$BACKUP_DIR/20261121-120000"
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
run() {
  : >"$STUB_LOG"
  status=0
  deploy/fresh-start.sh "$@" >"$tmp/out" 2>&1 || status=$?
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  grep -q -- "$2" "$tmp/out" || fail "output doesn't say '$2'"
}
# Anything that changes the stack: stopping, dropping, flushing, deleting or starting.
changed() { grep -E ' (stop|up|start) |psql|redis-cli|entrypoint rm|^backup' "$STUB_LOG" || true; }
untouched() { [[ -z $(changed) ]] || fail "expected nothing changed, got: $(changed)"; }

echo "no --project"
run --confirm "$host"
expect 2 "usage"
untouched

echo "no --confirm"
run --project "$project"
expect 2 "usage"
untouched

echo "a project other than this checkout's"
run --project teky-prod --confirm "$host"
expect 1 "this checkout's deploy/.env is for $project, not teky-prod"
untouched

echo "a project that doesn't exist"
STUB_NO_VOLUME=1 run --project "$project" --confirm "$host"
expect 1 "no volume ${project}_teky-data"
untouched

echo "a missing env file"
TEKY_COMPOSE_ENV_FILE="$tmp/nope" run --project "$project" --confirm "$host"
expect 1 "no $tmp/nope"
untouched

echo "the wrong host"
run --project "$project" --confirm other.example.com
expect 1 "TEKY_PUBLIC_URL in $tmp/env is $host, not other.example.com"
untouched

echo "a stack started from another checkout"
STUB_OWNER=/somewhere/else run --project "$project" --confirm "$host"
expect 1 "belongs to /somewhere/else"
untouched

echo "busy"
STUB_BUSY="applying to Acme (application 1234)" run --project "$project" --confirm "$host"
expect 1 "busy: applying to Acme (application 1234)"
untouched

echo "busy, in a dry run too"
STUB_BUSY="sending" run --project "$project" --confirm "$host" --dry-run
expect 1 "busy: sending"
untouched

echo "can't tell whether it's busy"
STUB_BUSY_EXIT=2 run --project "$project" --confirm "$host"
expect 1 "couldn't tell whether $project is busy"
untouched

echo "the worker answers when the api is down"
STUB_DOWN=api STUB_BUSY="applying" run --project "$project" --confirm "$host"
expect 1 "busy: applying"
grep -q "exec -T worker teky busy" "$STUB_LOG" || fail "the worker wasn't asked"
untouched

echo "the updater is running"
mkdir -p "$TEKY_UPDATE_STATE_DIR"
exec 8>"$TEKY_UPDATE_STATE_DIR/lock"
flock 8
run --project "$project" --confirm "$host"
expect 1 "the updater is running"
untouched
exec 8>&-

echo "a backup is running"
mkdir -p "$BACKUP_DIR"
exec 8>"$BACKUP_DIR/.lock"
flock 8
run --project "$project" --confirm "$host"
expect 1 "a backup or restore is running"
untouched
echo "a dry run doesn't wait for the locks"
run --project "$project" --confirm "$host" --dry-run
expect 0 "dry run: nothing changed"
exec 8>&-

echo "dry run"
run --project "$project" --confirm "HTTPS://Fresh.Example.com" --dry-run
expect 0 "dry run: nothing changed"
untouched
for want in "1. stop api, worker and web" "2. back up the current state" "drop and recreate the database" "FLUSHALL" \
  "remove from ${project}_teky-data: artifacts preferences.yaml profile.yaml resume" \
  "keep: secrets sign-ins"; do
  grep -qF -- "$want" "$tmp/out" || fail "dry run doesn't mention '$want'"
done

echo "the safety backup fails"
FAKE_BACKUP_FAIL=1 run --project "$project" --confirm "$host"
expect 1 "the safety backup failed, so nothing was wiped"
[[ -z $(grep -E 'psql|redis-cli|entrypoint rm' "$STUB_LOG") ]] || fail "wiped after a failed backup"
grep -q " start api worker web$" "$STUB_LOG" || fail "what was running wasn't started again"

echo "a step after the backup fails"
STUB_PSQL_FAIL=1 run --project "$project" --confirm "$host"
expect 1 "failed partway; api, worker and web are stopped. The state before it is in $BACKUP_DIR/20261121-120000"
grep -q "redis-cli\|entrypoint rm\| up -d --wait --wait-timeout" "$STUB_LOG" && fail "went on after the database step failed"

echo "a real run, in order"
run --project "$project" --confirm "$host"
expect 0 "fresh start done"
grep -q "the state before it is in $BACKUP_DIR/20261121-120000" "$tmp/out" || fail "doesn't name the safety backup"
order=$(changed | sed -E 's/.* (stop api worker web)$/\1/; s/.*DROP DATABASE.*/drop/;
  s/.*redis-cli FLUSHALL.*/flush/; s/.*entrypoint rm.*/data/; s/.* up -d --wait --wait-timeout.*/up/')
expected="stop api worker web
backup
drop
flush
data
up"
[[ $order == "$expected" ]] || fail "steps out of order: $order"
grep -q "CREATE DATABASE teky OWNER teky" "$STUB_LOG" || fail "the database wasn't recreated"
deleted=$(grep 'entrypoint rm' "$STUB_LOG")
[[ $deleted == *" -rf -- /data/artifacts /data/preferences.yaml /data/profile.yaml /data/resume" ]] ||
  fail "removes the wrong things: $deleted"
[[ $deleted != *secrets* && $deleted != *sign-ins* ]] || fail "the delete names secrets or sign-ins"
[[ $deleted == *" -v ${project}_teky-data:/data "* ]] || fail "removes from the wrong volume: $deleted"
other=$(grep "^docker compose " "$STUB_LOG" | grep -v "^docker compose -p $project --env-file $tmp/env " || true)
[[ -z $other ]] || fail "compose ran without this project and env file: $other"
other=$(grep -E "^docker run .* -v " "$STUB_LOG" | grep -v " -v ${project}_teky-data:/data" || true)
[[ -z $other ]] || fail "a container mounted another volume: $other"

echo "all fresh-start tests passed"
