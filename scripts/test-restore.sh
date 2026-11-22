#!/usr/bin/env bash
# Runs deploy/restore.sh against a stub docker that logs every call and fails the step named in
# STUB_FAIL (psql, pg_restore or tar). A failure partway must say so: the stack is left stopped.
# Needs no Docker; the real round trip is scripts/test-backup.sh.
set -euo pipefail

cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export TEKY_COMPOSE_ENV_FILE="$tmp/env" TEKY_BACKUP_CONFIG="$tmp/no-config"
export BACKUP_DIR="$tmp/backups" STUB_LOG="$tmp/calls" PATH="$tmp/bin:$PATH"
echo "COMPOSE_PROJECT_NAME=teky-restore-test" >"$tmp/env"

src="$tmp/20261121-120000"
mkdir -p "$src"
echo dump >"$src/teky.dump"
echo tar >"$src/teky-data.tar"
(cd "$src" && sha256sum teky.dump teky-data.tar >SHA256SUMS)

mkdir -p "$tmp/bin"
cat >"$tmp/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >>"$STUB_LOG"
case " $* " in
  *" exec -T postgres psql "*) [[ ${STUB_FAIL:-} != psql ]] ;;
  *" exec -T postgres pg_restore "*) cat >/dev/null; [[ ${STUB_FAIL:-} != pg_restore ]] ;;
  " run --rm -i "*) cat >/dev/null; [[ ${STUB_FAIL:-} != tar ]] ;;
  *" ps -a --format "*) printf '%s\n' "postgres running" "api running" "worker running" "web running" ;;
  *" ps --status running --services "*) echo postgres ;;
  " ps -a --filter "*) echo "$PWD" ;;
esac
EOF
chmod +x "$tmp/bin/docker"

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
  deploy/restore.sh "$src" --yes --no-backup >"$tmp/out" 2>&1 || status=$?
}

run
[[ $status == 0 ]] || fail "a clean restore exited $status"
grep -q "failed partway" "$tmp/out" && fail "a clean restore said it failed partway"
grep -q " start api worker web" "$STUB_LOG" || fail "a clean restore didn't start the stack again"

for step in psql pg_restore tar; do
  STUB_FAIL=$step run
  [[ $status != 0 ]] || fail "restore exited 0 when $step failed"
  [[ $(grep -c "failed partway; api, worker and web are stopped" "$tmp/out") == 1 ]] ||
    fail "a $step failure didn't say once that the restore failed partway"
  grep -q " start api" "$STUB_LOG" && fail "the stack was started again after $step failed"
done

# Each failure stops the steps after it.
STUB_FAIL=psql run
grep -q "pg_restore\| run --rm -i " "$STUB_LOG" && fail "restore went on after psql failed"
STUB_FAIL=pg_restore run
grep -q " run --rm -i " "$STUB_LOG" && fail "restore went on after pg_restore failed"
STUB_FAIL=tar run
grep -q "run --rm migrate" "$STUB_LOG" && fail "restore ran migrate after the volume step failed"

echo "restore stub: ok"
