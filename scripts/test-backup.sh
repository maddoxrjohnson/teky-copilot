#!/usr/bin/env bash
# Round trip for deploy/backup.sh and deploy/restore.sh on a throwaway compose project: back up,
# change things, restore, check they came back. Also checks the remote copy, pruning and the
# checksum refusal. Starts only postgres; needs the postgres:17 image.
set -euo pipefail

cd "$(dirname "$0")/.."
project=${TEKY_BACKUP_TEST_PROJECT:-teky-backup-test}
# An allowlist: this deletes the project's volumes, and "teky" is the real dev database.
if [[ "$project" != teky-backup-test* ]]; then
  echo "refusing to run against the $project project (it must start with teky-backup-test)" >&2
  exit 2
fi

tmp=$(mktemp -d)
# The scripts find the project in the env file, as a second stack's deploy/.env sets it.
{
  cat deploy/env.example
  echo "COMPOSE_PROJECT_NAME=$project"
} >"$tmp/env"
export TEKY_COMPOSE_ENV_FILE="$tmp/env"
# shellcheck source=deploy/stack.sh
source deploy/stack.sh
[[ $(stack_project "$tmp/env") == "$project" ]] || {
  echo "the scripts wouldn't find the $project project in $tmp/env; stopping before they touch another" >&2
  exit 2
}
dc() { docker compose -p "$project" --env-file deploy/env.example -f compose.prod.yaml "$@"; }
cleanup() {
  dc down -v --remove-orphans >/dev/null 2>&1 || true
  docker volume rm -f "${project}_teky-data" >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
trap cleanup EXIT

export TEKY_BACKUP_CONFIG="$tmp/no-config"
export BACKUP_DIR="$tmp/local"
export BACKUP_REMOTE="$tmp/remote"
export BACKUP_KEEP_DAYS=7
export BACKUP_REMOTE_KEEP_DAYS=30

fail() {
  echo "FAIL: $*" >&2
  exit 1
}
dated() { find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -regextype egrep -regex '.*/[0-9]{8}-[0-9]{6}' -printf '%f\n' | sort; }
sql() { dc exec -T postgres psql -U teky -d teky -tAq -c "$1"; }
in_volume() {
  docker run --rm -i --network none -v "${project}_teky-data:/data" --entrypoint sh postgres:17 -c "$1"
}

dc up -d --wait postgres
sql "create table probe (v text); insert into probe values ('before')"
in_volume 'mkdir -p /data/secrets && echo before > /data/secrets/probe.txt &&
  chown -R 1234:1234 /data/secrets && chmod 600 /data/secrets/probe.txt'

old=20000101-000000
mkdir -p "$BACKUP_DIR/$old" "$BACKUP_DIR/keep-me" "$BACKUP_REMOTE/$old" "$BACKUP_REMOTE/keep-me"

TEKY_BACKUP_FREE_MARGIN=$((1 << 60)) deploy/backup.sh 2>"$tmp/err" && fail "backup ran without enough free space"
grep -q 'nothing written or pruned' "$tmp/err" || fail "backup failed, but not on the free-space check: $(cat "$tmp/err")"
[[ $(dated) == "$old" ]] || fail "the free-space refusal wrote or pruned something"

dc stop postgres
deploy/backup.sh 2>/dev/null && fail "backup succeeded with postgres down"
[[ $(dated) == "$old" ]] || fail "a failed backup wrote or pruned something"
ls "$BACKUP_DIR"/*.partial >/dev/null 2>&1 || fail "the failed run's .partial should wait for the next run to clean it"
dc up -d --wait postgres

# The ping URL can't be reached; that must not fail the backup.
BACKUP_PING_URL=http://127.0.0.1:9 deploy/backup.sh
name=$(dated | grep -vx "$old" || true)
[[ $(wc -l <<<"$name") == 1 && -n "$name" ]] || fail "expected one new backup, got: $name"
backup=$BACKUP_DIR/$name
[[ $(stat -c %a "$BACKUP_DIR") == 700 ]] || fail "backup dir isn't 0700"
[[ $(stat -c %a "$backup/teky.dump") == 600 ]] || fail "dump isn't 0600"
[[ $(stat -c %a "$backup/teky-data.tar") == 600 ]] || fail "tar isn't 0600"
for f in teky.dump teky-data.tar logs.txt.gz SHA256SUMS; do
  [[ -f "$BACKUP_REMOTE/$name/$f" ]] || fail "remote is missing $name/$f"
done
(cd "$BACKUP_REMOTE/$name" && sha256sum --quiet -c SHA256SUMS) || fail "remote copy doesn't match its checksums"
[[ ! -e "$BACKUP_DIR/$old" ]] || fail "old local backup wasn't pruned"
[[ ! -e "$BACKUP_REMOTE/$old" ]] || fail "old remote backup wasn't pruned"
[[ -d "$BACKUP_DIR/keep-me" && -d "$BACKUP_REMOTE/keep-me" ]] || fail "pruning removed a dir that isn't a backup"
ls "$BACKUP_DIR"/*.partial >/dev/null 2>&1 && fail "a .partial dir was left behind"

sql "update probe set v = 'after'"
in_volume 'echo after > /data/secrets/probe.txt && chown 0:0 /data/secrets/probe.txt &&
  chmod 644 /data/secrets/probe.txt && echo stray > /data/stray.txt'

deploy/restore.sh "$backup" >/dev/null && fail "restore ran without --yes"
[[ $(sql 'select v from probe') == after ]] || fail "restore without --yes changed the database"

corrupt="$tmp/corrupt"
cp -r "$backup" "$corrupt"
chmod u+w "$corrupt/teky-data.tar"
echo garbage >>"$corrupt/teky-data.tar"
deploy/restore.sh "$corrupt" --yes 2>/dev/null && fail "restore accepted a corrupted backup"
[[ $(sql 'select v from probe') == after ]] || fail "a corrupted backup changed the database"

# A remote copy that's missing (a failed upload) is completed by the next run.
rm -rf "${BACKUP_REMOTE:?}/$name"
deploy/backup.sh >/dev/null
[[ -f "$BACKUP_REMOTE/$name/SHA256SUMS" ]] || fail "the next run didn't re-upload a missing remote backup"

# Restore one older than BACKUP_KEEP_DAYS, as if copied down from the storage box: the backup
# restore takes first must not prune it, nor touch the remote.
src=$BACKUP_DIR/20000102-000000
cp -rp "$backup" "$src"
before=$(dated | wc -l)
remote_before=$(find "$BACKUP_REMOTE" | sort)
deploy/restore.sh "$src" --yes
[[ -f "$src/teky.dump" ]] || fail "the pre-restore backup pruned the backup being restored"
[[ $(dated | wc -l) == $((before + 1)) ]] || fail "restore didn't back up the current state first"
[[ $(find "$BACKUP_REMOTE" | sort) == "$remote_before" ]] || fail "the pre-restore backup touched the remote"
[[ $(sql 'select v from probe') == before ]] || fail "database row wasn't restored"
got=$(in_volume 'cat /data/secrets/probe.txt; stat -c "%u:%g %a" /data/secrets/probe.txt; ls /data')
expected=$'before\n1234:1234 600\nsecrets'
[[ "$got" == "$expected" ]] || fail "data volume wasn't restored; got: $got"

echo "backup round trip: ok"
