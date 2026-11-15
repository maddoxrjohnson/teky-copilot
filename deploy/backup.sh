#!/usr/bin/env bash
# Nightly backup of the hosted stack: database dump, the teky-data volume and the last day's
# container logs, into BACKUP_DIR/<UTC timestamp>/, optionally copied off the server.
# deploy/README.md section 11 has the setup. Settings come from deploy/.env.backup.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=deploy/stack.sh
source deploy/stack.sh

# Set by restore.sh, which holds the lock and is about to restore a backup this run must not
# prune. Read before the config is sourced, so that file can't change it.
for_restore=${TEKY_BACKUP_FOR_RESTORE:-0}
config=${TEKY_BACKUP_CONFIG:-deploy/.env.backup}
if [[ -f "$config" ]]; then
  # shellcheck disable=SC1090
  source "$config"
fi
env_file=${TEKY_COMPOSE_ENV_FILE:-deploy/.env}
project=${TEKY_COMPOSE_PROJECT:-$(stack_project "$env_file")}
BACKUP_DIR=${BACKUP_DIR:-$(stack_backup_dir "$project")}
stack_owned_here "$project" || exit 1
BACKUP_KEEP_DAYS=${BACKUP_KEEP_DAYS:-7}
BACKUP_REMOTE=${BACKUP_REMOTE:-}
BACKUP_REMOTE_KEEP_DAYS=${BACKUP_REMOTE_KEEP_DAYS:-30}
BACKUP_SSH_PORT=${BACKUP_SSH_PORT:-22}
BACKUP_SSH_KEY=${BACKUP_SSH_KEY:-}
BACKUP_PING_URL=${BACKUP_PING_URL:-}

ping() {
  [[ -n "$BACKUP_PING_URL" && $for_restore != 1 ]] || return 0
  curl -fsS -m 10 --retry 2 -o /dev/null "${BACKUP_PING_URL%/}$1" || echo "backup: couldn't reach the ping URL" >&2
}
# A failed run still pings, so the monitor notices tonight rather than when the next one is late.
trap 'status=$?; if ((status)); then ping /fail; else ping ""; fi' EXIT

die() {
  echo "backup: $*" >&2
  exit 1
}
for v in BACKUP_KEEP_DAYS BACKUP_REMOTE_KEEP_DAYS; do
  [[ "${!v}" =~ ^[1-9][0-9]*$ ]] || die "$v must be a whole number of days, got '${!v}'"
done

dc() { docker compose -p "$project" --env-file "$env_file" -f compose.prod.yaml "$@"; }
dated='^[0-9]{8}-[0-9]{6}$'
complete() {
  local d
  for d in "$BACKUP_DIR"/*/; do
    d=$(basename "$d")
    [[ "$d" =~ $dated ]] && echo "$d"
  done
  return 0
}

volume="${project}_teky-data"
docker volume inspect "$volume" >/dev/null 2>&1 || die "no volume $volume (is the compose project '$project' right?)"

umask 077
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
if [[ $for_restore != 1 ]]; then
  exec 9>"$BACKUP_DIR/.lock"
  flock -n 9 || die "another backup or restore is running"
fi

# Holding the lock, so any .partial left here is from a run that died.
for d in "$BACKUP_DIR"/*.partial; do
  [[ -d "$d" ]] || continue
  name=$(basename "$d" .partial)
  [[ "$name" =~ $dated ]] && rm -rf "$d"
done

newest=$(complete | tail -n 1)
gib=$((1024 * 1024 * 1024))
if [[ -n "$newest" ]]; then
  need=$((2 * $(du -sb "$BACKUP_DIR/$newest" | cut -f1) + ${TEKY_BACKUP_FREE_MARGIN:-$gib}))
else
  need=${TEKY_BACKUP_FREE_MARGIN:-$((2 * gib))}
fi
free=$(df -B1 --output=avail "$BACKUP_DIR" | tail -n 1 | tr -d ' ')
((free >= need)) || die "only $((free / 1024 / 1024)) MiB free in $BACKUP_DIR, want $((need / 1024 / 1024)) MiB; nothing written or pruned"

name=$(date -u +%Y%m%d-%H%M%S)
# A restore runs a backup first, which can land in the same second as the one it restores.
while [[ -e "$BACKUP_DIR/$name" ]]; do
  sleep 1
  name=$(date -u +%Y%m%d-%H%M%S)
done
work="$BACKUP_DIR/$name.partial"
mkdir "$work"

echo "backup: dumping the database"
dc exec -T postgres pg_dump -U teky -Fc teky >"$work/teky.dump"

echo "backup: archiving $volume"
status=0
docker run --rm --network none -v "$volume:/data:ro" --entrypoint tar postgres:17 \
  -C /data --numeric-owner -cpf - . >"$work/teky-data.tar" || status=$?
# GNU tar exits 1 when a file changed while it was read (a log being written); the archive is
# still good.
((status <= 1)) || die "tar of $volume failed (exit $status)"

echo "backup: saving the last 25 hours of logs"
dc logs --no-color --timestamps --since 25h | gzip >"$work/logs.txt.gz"

(cd "$work" && sha256sum teky.dump teky-data.tar logs.txt.gz >SHA256SUMS)
chmod 600 "$work"/*
mv "$work" "$BACKUP_DIR/$name"
echo "backup: wrote $BACKUP_DIR/$name"
[[ $for_restore == 1 ]] && exit 0

# Names are UTC timestamps, so they compare as strings.
cutoff=$(date -u -d "-$BACKUP_KEEP_DAYS days" +%Y%m%d-%H%M%S)
for old in $(complete); do
  if [[ "$old" < "$cutoff" ]]; then
    rm -rf "${BACKUP_DIR:?}/$old"
    echo "backup: pruned $old"
  fi
done

if [[ -n "$BACKUP_REMOTE" ]]; then
  ssh_cmd="ssh -p $BACKUP_SSH_PORT -o BatchMode=yes${BACKUP_SSH_KEY:+ -i $BACKUP_SSH_KEY}"
  remote=${BACKUP_REMOTE%/}
  remote_cutoff=$(date -u -d "-$BACKUP_REMOTE_KEEP_DAYS days" +%Y%m%d-%H%M%S)
  echo "backup: copying to $remote"
  # Every local backup, so one a failed night didn't finish gets completed; rsync skips what's
  # already there. SHA256SUMS goes last, so a remote copy without it is one that didn't finish.
  for d in $(complete); do
    [[ "$d" < "$remote_cutoff" ]] && continue
    rsync -rtp -e "$ssh_cmd" --exclude SHA256SUMS "$BACKUP_DIR/$d" "$remote/"
    rsync -rtp -e "$ssh_cmd" "$BACKUP_DIR/$d/SHA256SUMS" "$remote/$d/"
  done

  filters=()
  while read -r entry; do
    [[ "$entry" =~ $dated && "$entry" < "$remote_cutoff" ]] && filters+=(--include="/$entry/***")
  done < <(rsync --list-only -e "$ssh_cmd" "$remote/" | awk '{print $NF}')
  if ((${#filters[@]})); then
    # Syncing an empty dir with --delete removes only what the filters include.
    empty=$(mktemp -d)
    rsync -r --delete -e "$ssh_cmd" "${filters[@]}" --exclude='*' "$empty/" "$remote/"
    rmdir "$empty"
    echo "backup: pruned ${#filters[@]} old remote backup(s)"
  fi
fi
