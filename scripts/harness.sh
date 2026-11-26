#!/usr/bin/env bash
# Practice fills on the practice harness (scripts/harness-setup.sh): the Mac mini's VM, against
# teky_practice, synced with the hosted Teky. The VM also runs CI and can't hold both a practice
# browser and CI's workers, so each application holds the VM lock, none starts while a CI job
# runs, and ci.yml's first step waits on the same lock. Dry run is forced here, whatever .env says.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: scripts/harness.sh run [--n N] [--recheck APP_ID]...
       scripts/harness.sh ingest

Fast-forwards this checkout to origin/main, migrates teky_practice, pulls ATS accounts and
answers from the hosted Teky, reads new jobs once (skipped with --n 0), then fills N practice
applications (default 8) one at a time, and re-prepares each --recheck application once for this
commit (after a fix). Ends with the scoreboard (var/practice) and a push of new accounts. Exits 4
if the sync found an account conflict.

`ingest` only reads new jobs into teky_practice (what the VM's daily timer runs): it waits for a
running harness run instead of refusing, then fast-forwards, migrates and ingests under the VM lock.
A run started while an ingest is going waits for it, but gives up if another run gets the lock
first; a run started during another run is refused.

  TEKY_HARNESS_INGEST_WAIT_S  longest an ingest waits for a harness run (default 7200)
  TEKY_HARNESS_RUN_WAIT_S     longest a run waits for the daily ingest (default 3600)
  TEKY_VM_LOCK            lock shared with CI (default ~/.cache/teky/vm.lock)
  TEKY_HARNESS_POLL_S     seconds between checks while CI runs (default 30)
  TEKY_HARNESS_APP_TIMEOUT  longest one application may hold the lock (default 30m)
EOF
}

cmd=${1:-}
[[ $cmd == run || $cmd == ingest ]] || { usage >&2; exit 2; }
shift
args=("$@")
n=8
rechecks=()
while (($#)); do
  case "$cmd:$1" in
    run:--n) [[ ${2:-} =~ ^[0-9]+$ ]] || { usage >&2; exit 2; }; n=$2; shift 2 ;;
    run:--recheck) [[ ${2:-} =~ ^[0-9a-fA-F-]{36}$ ]] || { usage >&2; exit 2; }; rechecks+=("$2"); shift 2 ;;
    *:-h | *:--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

cd "$(dirname "$0")/.."
root=$PWD
lock=${TEKY_VM_LOCK:-$HOME/.cache/teky/vm.lock}
poll=${TEKY_HARNESS_POLL_S:-30}
app_timeout=${TEKY_HARNESS_APP_TIMEOUT:-30m}
export PATH="$HOME/.local/bin:$PATH"
export TEKY_APPLY_DRY_RUN=true TEKY_GMAIL_READONLY=true
# Only ever the practice database: a checkout pointed at a real Teky must not run this.
unset TEKY_DATABASE_URL
grep -qE '^TEKY_DATABASE_URL=[^#]*/teky_practice$' .env 2>/dev/null ||
  { echo "harness: .env's TEKY_DATABASE_URL isn't teky_practice; run scripts/harness-setup.sh" >&2; exit 2; }

mkdir -p "${lock%/*}"
# A rerun after the fast-forward below already holds the harness lock on fd 7.
if [[ -z ${TEKY_HARNESS_REEXEC:-} ]]; then
  exec 7<>"${lock%/*}/harness.lock"
  hlock=${lock%/*}/harness.lock
  # An ingest waits its turn so a --n 0 recheck run doesn't cost that day's ingest.
  if [[ $cmd == ingest ]]; then
    flock -n 7 || {
      echo "harness: waiting for a harness run to finish"
      flock -w "${TEKY_HARNESS_INGEST_WAIT_S:-7200}" 7 ||
        { echo "harness: another harness run is going" >&2; exit 1; }
    }
  else
    # A run started while the daily ingest is going waits for that short job; another run is refused.
    # It re-reads the holder between short waits so it gives up if another run takes the lock first.
    flock -n 7 || {
      now_ms() { local t=${EPOCHREALTIME/[.,]/}; echo $((t / 1000)); }
      wait_ms=$(awk -v s="${TEKY_HARNESS_RUN_WAIT_S:-3600}" 'BEGIN { printf "%d", s * 1000 }')
      deadline=$(($(now_ms) + wait_ms))
      announced= empty_deadline= rechecked=
      while :; do
        holder=$(cut -d' ' -f1 "$hlock")
        now=$(now_ms)
        if [[ $holder == ingest ]]; then
          empty_deadline=
          [[ -n $announced ]] || { echo "harness: waiting for the daily ingest to finish"; announced=1; }
          step=1000
        elif [[ -z $holder ]]; then
          # A new holder truncates the file before it writes its line.
          [[ -n $empty_deadline ]] || empty_deadline=$((now + 2000))
          ((now < empty_deadline)) || { echo "harness: another harness run is going" >&2; exit 1; }
          step=100
        else
          # The last holder's line stays until a new holder, maybe an ingest, writes its own.
          [[ -n $rechecked ]] || { rechecked=1; flock -w 0.1 7 && break; continue; }
          echo "harness: another harness run is going" >&2
          exit 1
        fi
        remaining=$((deadline - now))
        ((remaining > 0)) || { echo "harness: another harness run is going" >&2; exit 1; }
        ((step <= remaining)) || step=$remaining
        flock -w "$(printf '%d.%03d' $((step / 1000)) $((step % 1000)))" 7 && break
      done
    }
  fi
  # Truncating is safe: flock locks the inode, not what's in it.
  echo "$cmd pid $$ since $(date +%H:%M:%S)" >"$hlock"
fi
exec 9<>"$lock"

say() { echo "harness $(date +%H:%M:%S): $*"; }

# A job on the runner (its Worker process) means CI runs or waits on the lock right now.
ci_busy() { pgrep -f '[R]unner.Worker' >/dev/null; }

# Runs one teky command with the VM to itself: after any CI job ends, holding the lock.
with_vm() {
  local waited=0
  while :; do
    while ci_busy; do
      ((waited)) || say "CI is running; waiting for it to finish"
      waited=1
      sleep "$poll"
    done
    flock 9
    # A CI job that started in between waits on the lock, so it goes first.
    ci_busy || break
    flock -u 9
  done
  echo "pid $$ harness $* since $(date +%H:%M:%S)" >"$lock"
  local status=0
  # Children get no copy of the lock, so a stray browser can't keep CI waiting.
  (cd backend && timeout -k 60 "$app_timeout" uv run --frozen teky "$@" 9>&-) || status=$?
  flock -u 9
  return "$status"
}

teky() { (cd backend && uv run --frozen teky "$@"); }

if [[ -z ${TEKY_HARNESS_REEXEC:-} ]]; then
  before=$(git rev-parse HEAD)
  git fetch -q origin main
  git merge -q --ff-only origin/main
  say "checkout at $(git rev-parse --short HEAD)"
  # Bash goes on reading the file it started with, so a new harness.sh would only count next run.
  if ! git diff --quiet "$before" HEAD -- scripts/harness.sh; then
    TEKY_HARNESS_REEXEC=1 exec scripts/harness.sh "$cmd" "${args[@]}"
  fi
fi
(cd backend && uv sync --frozen --quiet &&
  { [[ $cmd == ingest ]] || uv run --frozen playwright install chromium >/dev/null; } &&
  uv run --frozen alembic upgrade head)

# Touches neither accounts nor answers, so no sync and no report.
if [[ $cmd == ingest ]]; then
  with_vm practice ingest || { say "ingest failed"; exit 1; }
  exit 0
fi

conflict=0
# Without the hosted Teky's accounts the harness could make a second account on some tenant.
teky harness sync --pull || {
  status=$?
  ((status == 4)) || { say "pull failed; nothing run"; exit 1; }
  conflict=1
}
# A recheck re-prepares applications already here; new jobs only matter to the picks.
if ((n > 0)); then
  teky practice ingest || say "ingest failed; picking from the jobs already here"
fi

for ((i = 1; i <= n; i++)); do
  out=$(mktemp)
  status=0
  with_vm practice run --n 1 2>&1 | tee "$out" 9>&- || status=$?
  if ((status)); then
    say "application $i of $n ended with exit $status"
  elif grep -q '^Picked 0;' "$out"; then
    rm -f "$out"
    say "nothing left to pick"
    break
  fi
  rm -f "$out"
done

for id in "${rechecks[@]}"; do
  with_vm practice prepare --after-fix "$id" || say "recheck $id ended with exit $?"
done

if teky practice report >/dev/null; then
  say "scoreboard in $root/var/practice"
else
  say "report failed"
fi
teky harness sync --push || {
  status=$?
  ((status == 4)) || { say "push failed; the next run pushes these accounts"; exit 1; }
  conflict=1
}
if ((conflict)); then
  say "account conflicts: see var/practice/harness-sync.json"
  exit 4
fi
