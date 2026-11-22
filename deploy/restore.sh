#!/usr/bin/env bash
# Puts a backup made by deploy/backup.sh back: the database and the whole teky-data volume.
# Takes a fresh backup of the current state first, so a wrong restore can itself be undone.
# usage: deploy/restore.sh <backup dir> [--yes] [--no-backup]
# -E: the ERR trap set below must also fire when a command inside dc() fails.
set -Eeuo pipefail

die() {
  echo "restore: $*" >&2
  exit 1
}

src="" yes=0 backup_first=1
for arg in "$@"; do
  case "$arg" in
    --yes) yes=1 ;;
    --no-backup) backup_first=0 ;;
    -*) die "unknown option $arg" ;;
    *) [[ -z "$src" ]] || die "one backup dir only"; src=$arg ;;
  esac
done
[[ -n "$src" ]] || die "usage: deploy/restore.sh <backup dir> [--yes] [--no-backup]"
src=$(cd "$src" 2>/dev/null && pwd) || die "no such directory: $src"

cd "$(dirname "$0")/.."
# shellcheck source=deploy/stack.sh
source deploy/stack.sh
config=${TEKY_BACKUP_CONFIG:-deploy/.env.backup}
if [[ -f "$config" ]]; then
  # shellcheck disable=SC1090
  source "$config"
fi
env_file=${TEKY_COMPOSE_ENV_FILE:-deploy/.env}
project=${TEKY_COMPOSE_PROJECT:-$(stack_project "$env_file")}
BACKUP_DIR=${BACKUP_DIR:-$(stack_backup_dir "$project")}
stack_owned_here "$project" || exit 1
dc() { docker compose -p "$project" --env-file "$env_file" -f compose.prod.yaml "$@"; }
volume="${project}_teky-data"

[[ -f "$src/SHA256SUMS" ]] || die "$src has no SHA256SUMS (an unfinished copy?)"
(cd "$src" && sha256sum --quiet -c SHA256SUMS) || die "checksums don't match; not restoring from $src"
for f in teky.dump teky-data.tar; do
  [[ -f "$src/$f" ]] || die "$src has no $f"
done
docker volume inspect "$volume" >/dev/null 2>&1 || die "no volume $volume (is the compose project '$project' right?)"

if ((!yes)); then
  cat <<EOF
This replaces, in compose project $project:
  - the database "teky", with $src/teky.dump
  - everything in the volume $volume, with $src/teky-data.tar
It backs up the current state to $BACKUP_DIR first (skip with --no-backup), stops api, worker
and web while it runs, runs migrate, and starts them again after.
Run again with --yes to go ahead.
EOF
  exit 1
fi

# Taken before anything stops, and held through the pre-restore backup, so the timer's backup
# can't dump a half-restored database or slip in between.
umask 077
mkdir -p "$BACKUP_DIR"
exec 9>"$BACKUP_DIR/.lock"
flock -n 9 || die "a backup is running; try again when it's done"

was_up=()
while read -r svc state; do
  case "$svc:$state" in
    api:running | api:restarting | worker:running | worker:restarting | web:running | web:restarting) was_up+=("$svc") ;;
  esac
done < <(dc ps -a --format '{{.Service}} {{.State}}')

start_again() {
  ((${#was_up[@]})) || return 0
  echo "restore: starting ${was_up[*]}"
  dc start "${was_up[@]}"
}

echo "restore: stopping api, worker and web"
dc stop api worker web
if ! dc ps --status running --services | grep -qx postgres; then
  echo "restore: starting postgres"
  dc up -d --wait --no-deps postgres
fi

if ((backup_first)); then
  echo "restore: backing up the current state first"
  if ! TEKY_BACKUP_FOR_RESTORE=1 deploy/backup.sh; then
    start_again
    die "the backup of the current state failed, so nothing was restored (--no-backup skips it)"
  fi
  safety=$(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -regextype egrep -regex '.*/[0-9]{8}-[0-9]{6}' -printf '%f\n' | sort | tail -n 1)
  echo "restore: the state before this restore is in $BACKUP_DIR/$safety"
fi

for f in SHA256SUMS teky.dump teky-data.tar; do
  if [[ ! -f "$src/$f" ]]; then
    start_again
    die "$src/$f has gone; nothing was restored"
  fi
done
trap 'echo "restore: failed partway; api, worker and web are stopped${safety:+. The state before it is in $BACKUP_DIR/$safety}" >&2' ERR

echo "restore: replacing the database"
# FORCE ends any other session still connected.
dc exec -T postgres psql -v ON_ERROR_STOP=1 -q -U teky -d postgres \
  -c 'DROP DATABASE IF EXISTS teky WITH (FORCE)' -c 'CREATE DATABASE teky OWNER teky'
dc exec -T postgres pg_restore -U teky -d teky --no-owner --exit-on-error --single-transaction <"$src/teky.dump"

echo "restore: replacing the contents of $volume"
docker run --rm -i --network none -v "$volume:/data" --entrypoint sh postgres:17 \
  -c 'find /data -mindepth 1 -delete && tar -C /data --numeric-owner -xpf -' <"$src/teky-data.tar"
trap - ERR

if ((${#was_up[@]})); then
  # A backup from older code needs this code's migrations before the API starts on it.
  echo "restore: running migrations"
  if ! dc run --rm migrate; then
    die "migrate failed, so api, worker and web are still stopped. Fix it, then: dc up -d"
  fi
  start_again
fi
echo "restore: done. Database and $volume are as they were at $(basename "$src")."
