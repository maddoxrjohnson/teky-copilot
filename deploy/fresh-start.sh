#!/usr/bin/env bash
# Wipes a hosted Teky back to a fresh install, keeping only the Google client secret and the ATS
# sign-ins in /data. Backs up first, so it can be undone with restore.sh. deploy/README.md
# section 13 has when and how.
# usage: deploy/fresh-start.sh --project P --confirm HOST [--dry-run]
# -E so the ERR trap below also fires for a failure inside dc().
set -Eeuo pipefail

die() {
  echo "fresh-start: $*" >&2
  exit 1
}
usage() {
  echo "usage: deploy/fresh-start.sh --project P --confirm HOST [--dry-run]" >&2
  exit 2
}

want_project="" confirm="" dry_run=0
while (($#)); do
  case "$1" in
    --project) (($# > 1)) || usage; want_project=$2; shift ;;
    --confirm) (($# > 1)) || usage; confirm=$2; shift ;;
    --dry-run) dry_run=1 ;;
    *) usage ;;
  esac
  shift
done
[[ -n $want_project && -n $confirm ]] || usage

cd "$(dirname "$0")/.."
# As the checkout's owner, like the updater and the backup timer: run as anyone else, it would
# miss the updater's lock (under its HOME) and leave a backup the nightly prune can't remove.
owner=$(stat -c %U .)
[[ $(id -un) == "$owner" ]] || die "run this as $owner, who owns this checkout"
# shellcheck source=deploy/stack.sh
source deploy/stack.sh
env_file=${TEKY_COMPOSE_ENV_FILE:-deploy/.env}
[[ -f $env_file ]] || die "no $env_file; run this from the checkout of the stack to wipe"
project=$(stack_project "$env_file") || exit 1
[[ $project == "$want_project" ]] || die "this checkout's deploy/.env is for $project, not $want_project"

# The host alone: no scheme, port, path or quotes, lowercased.
host_of() {
  local h=$1
  h=${h#[\"\']}
  h=${h%[\"\']}
  h=${h#*://}
  h=${h%%/*}
  h=${h%%:*}
  echo "${h,,}"
}
public_url=$(sed -En 's/^[[:space:]]*(export[[:space:]]+)?TEKY_PUBLIC_URL[[:space:]]*=[[:space:]]*//p' "$env_file" | tail -n 1)
public_host=$(host_of "${public_url%"${public_url##*[![:space:]]}"}")
[[ -n $public_host ]] || die "$env_file has no TEKY_PUBLIC_URL"
[[ $public_host == "$(host_of "$confirm")" ]] || die "TEKY_PUBLIC_URL in $env_file is $public_host, not $confirm"

stack_owned_here "$project" || exit 1
volume="${project}_teky-data"
docker volume inspect "$volume" >/dev/null 2>&1 || die "no volume $volume (is the compose project '$project' right?)"
dc() { docker compose -p "$project" --env-file "$env_file" -f compose.prod.yaml "$@"; }

config=${TEKY_BACKUP_CONFIG:-deploy/.env.backup}
if [[ -f $config ]]; then
  # shellcheck disable=SC1090
  source "$config"
fi
BACKUP_DIR=${BACKUP_DIR:-$(stack_backup_dir "$project")}
update_state=${TEKY_UPDATE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/teky-update/$project}
backup_cmd=${TEKY_FRESH_START_BACKUP_CMD:-deploy/backup.sh}

# Held from here to the end, so the updater can't restart the stack halfway and the nightly
# backup can't dump a half-wiped database.
if ((!dry_run)); then
  umask 077
  mkdir -p "$update_state" "$BACKUP_DIR"
  exec 8>"$update_state/lock"
  flock -n 8 || die "the updater is running; try again when it's done"
  exec 9>"$BACKUP_DIR/.lock"
  flock -n 9 || die "a backup or restore is running; try again when it's done"
fi

# Unlike the updater, an answer it can't get counts as busy: this deletes things.
for service in api worker; do
  [[ -n $(dc ps --status running -q "$service" 2>/dev/null) ]] || continue
  status=0
  why=$(timeout 60 docker compose -p "$project" --env-file "$env_file" -f compose.prod.yaml \
    exec -T "$service" teky busy) || status=$?
  ((status == 3)) && die "$project is busy: ${why%%$'\n'*}; try again when it's done"
  ((status == 0)) || die "couldn't tell whether $project is busy (teky busy in $service exited $status)"
  break
done

# Everything else in /data goes; secrets/ (the Google client) and sign-ins/ stay.
entries=$(docker run --rm --network none -v "$volume:/data:ro" --entrypoint sh postgres:17 -c 'ls -A /data')
remove=() keep=()
while read -r e; do
  [[ -n $e ]] || continue
  case "$e" in
    profile.yaml* | preferences*.yaml* | resume | artifacts) remove+=("$e") ;;
    *) keep+=("$e") ;;
  esac
done <<<"$entries"

if ((dry_run)); then
  cat <<EOF
fresh-start: would wipe compose project $project ($public_host):
  1. stop api, worker and web
  2. back up the current state with $backup_cmd into $BACKUP_DIR
  3. drop and recreate the database "teky"
  4. empty redis (redis-cli FLUSHALL), so no queued job points at a row that's gone
  5. remove from $volume: ${remove[*]:-(nothing)}
     keep: ${keep[*]:-(nothing)}
  6. start the stack again (dc up -d), which migrates the empty database to head
fresh-start: dry run: nothing changed
EOF
  exit 0
fi

was_up=()
while read -r svc; do
  case "$svc" in api | worker | web) was_up+=("$svc") ;; esac
done < <(dc ps --status running --services)

echo "fresh-start: stopping api, worker and web"
dc stop api worker web
for svc in postgres redis; do
  if ! dc ps --status running --services | grep -qx "$svc"; then
    echo "fresh-start: starting $svc"
    dc up -d --wait --no-deps "$svc"
  fi
done

echo "fresh-start: backing up the current state first"
if ! TEKY_BACKUP_FOR_RESTORE=1 TEKY_COMPOSE_PROJECT="$project" TEKY_COMPOSE_ENV_FILE="$env_file" "$backup_cmd"; then
  ((${#was_up[@]} == 0)) || dc start "${was_up[@]}"
  die "the safety backup failed, so nothing was wiped"
fi
safety=$(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -regextype egrep -regex '.*/[0-9]{8}-[0-9]{6}' -printf '%f\n' | sort | tail -n 1)
echo "fresh-start: the state before it is in $BACKUP_DIR/$safety (deploy/restore.sh puts it back)"
trap 'echo "fresh-start: failed partway; api, worker and web are stopped. The state before it is in $BACKUP_DIR/$safety" >&2' ERR

echo "fresh-start: dropping and recreating the database"
# FORCE ends any other session still connected.
dc exec -T postgres psql -v ON_ERROR_STOP=1 -q -U teky -d postgres \
  -c 'DROP DATABASE IF EXISTS teky WITH (FORCE)' -c 'CREATE DATABASE teky OWNER teky'

echo "fresh-start: emptying redis"
dc exec -T redis redis-cli FLUSHALL

if ((${#remove[@]})); then
  echo "fresh-start: removing ${remove[*]} from $volume"
  docker run --rm --network none -v "$volume:/data" --entrypoint rm postgres:17 -rf -- "${remove[@]/#//data/}"
fi
trap - ERR

echo "fresh-start: starting the stack (migrates to head)"
dc up -d --wait --wait-timeout 900 || die "the stack didn't come up healthy; the wipe is done. Check: dc ps, dc logs migrate api"
echo "fresh-start: fresh start done. $public_host is an empty Teky; sign in and run onboarding."
