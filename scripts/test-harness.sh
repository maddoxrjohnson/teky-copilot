#!/usr/bin/env bash
# Runs scripts/harness.sh in a throwaway clone with stub uv (teky) and pgrep (the runner's Worker
# process, present while $STUB_CI_BUSY exists), checking the order of steps and that CI and
# practice applications never share the VM.
set -euo pipefail

unset $(git rev-parse --local-env-vars)
cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'kill $(jobs -p) 2>/dev/null || true; rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_ASKPASS=/bin/false GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
export HOME=$tmp/home TEKY_VM_LOCK=$tmp/locks/vm.lock TEKY_HARNESS_POLL_S=0.1
export STUB_LOG=$tmp/calls STUB_CI_BUSY=$tmp/ci-busy
export PATH="$tmp/bin:$PATH"
mkdir -p "$tmp/bin" "$HOME"

cat >"$tmp/bin/uv" <<'EOF'
#!/usr/bin/env bash
[[ $1 == run ]] || { echo "uv $*" >>"$STUB_LOG"; exit 0; }
shift 2  # run --frozen
[[ $1 == teky ]] || { echo "$*" >>"$STUB_LOG"; exit 0; }
shift
held=unlocked
flock -n "$TEKY_VM_LOCK" true || held=locked
run_lock=free
flock -n "${TEKY_VM_LOCK%/*}/harness.lock" true || run_lock=held
echo "teky $* [$held run_lock=$run_lock dry_run=$TEKY_APPLY_DRY_RUN readonly=$TEKY_GMAIL_READONLY]" >>"$STUB_LOG"
case "$*" in
  "harness sync --pull") exit "${STUB_PULL_EXIT:-0}" ;;
  "practice seed") cat >"$STUB_LOG.seed" ;;
  "practice ingest")
    if [[ -n ${STUB_INGEST_HOLD:-} ]]; then until [[ -e $STUB_INGEST_HOLD ]]; do sleep 0.05; done; fi
    exit "${STUB_INGEST_EXIT:-0}"
    ;;
  "practice run --n 1")
    n=$(($(cat "$STUB_LOG.runs" 2>/dev/null || echo 0) + 1))
    echo "$n" >"$STUB_LOG.runs"
    echo "app $n start" >>"$STUB_LOG"
    sleep "${STUB_APP_S:-0}"
    echo "app $n end" >>"$STUB_LOG"
    if ((n > ${STUB_PICKS:-99})); then echo "Picked 0; 0 open jobs have no company"; else echo "Picked 1; 0 open jobs have no company"; fi
    ;;
esac
EOF
cat >"$tmp/bin/pgrep" <<'EOF'
#!/usr/bin/env bash
[[ -e $STUB_CI_BUSY ]]
EOF
# Says when harness.sh has read the holder line, for the stale-line case below.
cat >"$tmp/bin/cut" <<'EOF'
#!/usr/bin/env bash
/usr/bin/cut "$@"
if [[ -n ${STUB_CUT_SIGNAL:-} ]]; then touch "$STUB_CUT_SIGNAL"; fi
EOF
chmod +x "$tmp/bin/uv" "$tmp/bin/pgrep" "$tmp/bin/cut"

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" >&2
  echo "--- calls:" >&2
  cat "$STUB_LOG" >&2
  exit 1
}

git init -q --bare -b main "$tmp/origin.git"
work=$tmp/work
git init -q -b main "$work"
git -C "$work" remote add origin "file://$tmp/origin.git"
mkdir -p "$work/backend"
echo base >"$work/backend/a.txt"
git -C "$work" add -A
git -C "$work" commit -qm base
git -C "$work" push -q origin main
h=$tmp/harness
git clone -q "file://$tmp/origin.git" "$h"
mkdir -p "$h/scripts"
cp "$src/scripts/harness.sh" "$h/scripts/"
printf 'scripts/\n.env\n' >"$h/.git/info/exclude"
echo 'TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice' >"$h/.env"

run() {
  rm -f "$STUB_LOG" "$STUB_LOG.runs"
  status=0
  "$h/scripts/harness.sh" run "$@" >"$tmp/out" 2>&1 || status=$?
}
ingest_run() {
  rm -f "$STUB_LOG" "$STUB_LOG.runs"
  status=0
  "$h/scripts/harness.sh" ingest "$@" >"$tmp/out" 2>&1 || status=$?
}
# A holder of harness.lock that says what it is, then keeps it until $tmp/release exists.
hold_lock() {
  rm -f "$tmp/held" "$tmp/release"
  (flock -n 5 && echo "$1 pid x" >&5 && touch "$tmp/held" && until [[ -e $tmp/release ]]; do sleep 0.05; done) 5>"$tmp/locks/harness.lock" &
  holder=$!
  for _ in $(seq 100); do [[ -e $tmp/held ]] && break; sleep 0.05; done
  [[ -e $tmp/held ]] || fail "the fake holder never took the lock"
}
wait_for_out() {
  for _ in $(seq 100); do grep -q "$1" "$tmp/out" 2>/dev/null && return 0; sleep 0.05; done
  fail "never saw '$1'"
}
calls() { grep -v '^uv \|^playwright\|^alembic' "$STUB_LOG" | sed 's/ \[.*//'; }

echo "a run fast-forwards, syncs, fills one at a time under the lock, reports, pushes"
echo newer >>"$work/backend/a.txt"
git -C "$work" commit -qam newer
git -C "$work" push -q origin main
id=0b9a0e3c-1d2f-4a5b-8c7d-0e1f2a3b4c5d
run --n 2 --recheck "$id"
((status == 0)) || fail "exit $status"
[[ $(git -C "$h" rev-parse HEAD) == $(git -C "$work" rev-parse HEAD) ]] || fail "checkout not fast-forwarded"
grep -q '^alembic upgrade head$' "$STUB_LOG" || fail "no migration"
expected="teky harness sync --pull
teky practice ingest
teky practice run --n 1
app 1 start
app 1 end
teky practice run --n 1
app 2 start
app 2 end
teky practice prepare --after-fix $id
teky practice report
teky harness sync --push"
[[ $(calls) == "$expected" ]] || fail "steps out of order: $(calls)"
grep '^teky practice \(run\|prepare\)' "$STUB_LOG" | grep -qv '\[locked run_lock=held dry_run=true readonly=true\]' &&
  fail "an application ran without the VM lock or outside dry run"
grep '^teky \(harness\|practice ingest\|practice report\)' "$STUB_LOG" | grep -qv '\[unlocked' &&
  fail "a step outside the applications held the VM lock"

echo "a recheck-only run fetches no new jobs: nothing it does reads them"
run --n 0 --recheck "$id"
((status == 0)) || fail "exit $status"
expected="teky harness sync --pull
teky practice prepare --after-fix $id
teky practice report
teky harness sync --push"
[[ $(calls) == "$expected" ]] || fail "recheck-only steps: $(calls)"

echo "a run that fast-forwards harness.sh itself goes on with the new version"
# A checkout that tracks harness.sh, unlike $h: bash would keep reading the file it started with.
sh=$tmp/self
git clone -q "file://$tmp/origin.git" "$sh"
mkdir -p "$sh/scripts"
cp "$src/scripts/harness.sh" "$sh/scripts/"
git -C "$sh" add scripts/harness.sh
git -C "$sh" commit -qm "add harness"
git -C "$sh" push -q origin main
cp "$h/.env" "$sh/.env"
printf '.env\n' >"$sh/.git/info/exclude"
git -C "$work" pull -q origin main
sed -i 's/^  teky harness sync --pull || {$/  say "new harness"\n&/' "$work/scripts/harness.sh"
grep -q 'say "new harness"' "$work/scripts/harness.sh" || fail "test setup: marker not added"
git -C "$work" commit -qam "new harness"
git -C "$work" push -q origin main
rm -f "$STUB_LOG"
status=0
"$sh/scripts/harness.sh" run --n 0 >"$tmp/out" 2>&1 || status=$?
((status == 0)) || fail "exit $status"
grep -q "new harness" "$tmp/out" || fail "ran the old harness.sh after fast-forwarding it"
[[ $(grep -c '^teky harness sync --pull' "$STUB_LOG") == 1 ]] || fail "pulled more than once"
grep '^teky ' "$STUB_LOG" | grep -qv 'run_lock=held' && fail "the rerun let go of the harness lock"
[[ $(grep -c 'checkout at' "$tmp/out") == 1 ]] || fail "fast-forwarded more than once"

echo "stops once nothing is left to pick"
STUB_PICKS=1 run --n 5
((status == 0)) || fail "exit $status"
[[ $(grep -c '^teky practice run' "$STUB_LOG") == 2 ]] || fail "kept picking"
grep -q "nothing left to pick" "$tmp/out" || fail "no stop note"

echo "a CI job that starts mid-application waits for it; the next application waits for CI"
rm -f "$STUB_LOG" "$STUB_LOG.runs"
STUB_APP_S=1 "$h/scripts/harness.sh" run --n 2 >"$tmp/out" 2>&1 &
harness=$!
for _ in $(seq 100); do grep -q '^app 1 start' "$STUB_LOG" 2>/dev/null && break; sleep 0.05; done
grep -q '^app 1 start' "$STUB_LOG" || fail "first application never started"
# What ci.yml does: the runner's Worker appears, then the first step waits on the lock.
touch "$STUB_CI_BUSY"
flock "$TEKY_VM_LOCK" true
echo "ci got the lock" >>"$STUB_LOG"
sleep 0.5
echo "ci done" >>"$STUB_LOG"
rm "$STUB_CI_BUSY"
wait "$harness" || fail "harness exit $?"
order=$(grep '^app\|^ci' "$STUB_LOG")
[[ $order == "app 1 start
app 1 end
ci got the lock
ci done
app 2 start
app 2 end" ]] || fail "CI and an application overlapped: $order"
grep -q "CI is running; waiting" "$tmp/out" || fail "no waiting note"

echo "a CI job already running holds off the first application"
touch "$STUB_CI_BUSY"
rm -f "$STUB_LOG" "$STUB_LOG.runs"
"$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 &
harness=$!
sleep 0.5
grep -q '^teky practice run' "$STUB_LOG" && fail "started an application while CI ran"
rm "$STUB_CI_BUSY"
wait "$harness" || fail "harness exit $?"
grep -q '^app 1 end' "$STUB_LOG" || fail "application never ran after CI"

echo "a failed pull runs nothing"
STUB_PULL_EXIT=1 run --n 2
((status == 1)) || fail "exit $status, expected 1"
grep -q '^teky practice' "$STUB_LOG" && fail "ran practice after a failed pull"

echo "an account conflict still runs, then exits 4"
STUB_PULL_EXIT=4 run --n 1
((status == 4)) || fail "exit $status, expected 4"
grep -q '^teky harness sync --push' "$STUB_LOG" || fail "no push after a conflict"

echo "a second run at the same time is refused"
# This holder never writes its line, so the refusal also covers the 2 s empty-line grace running out.
(
  flock -n 5
  run --n 1
  ((status == 1)) || fail "exit $status, expected 1"
  grep -q "another harness run" "$tmp/out" || fail "no refusal note"
) 5>"$tmp/locks/harness.lock"

echo "a second run at the same time is refused, when the holder is another run"
hold_lock run
run --n 1
((status == 1)) || fail "exit $status, expected 1"
grep -q "another harness run" "$tmp/out" || fail "no refusal note"
grep -q "waiting for the daily ingest" "$tmp/out" && fail "waited for something that isn't an ingest"
touch "$tmp/release"
wait "$holder"

echo "a run waits for the daily ingest instead of refusing"
hold_lock ingest
rm -f "$STUB_LOG" "$STUB_LOG.runs"
TEKY_HARNESS_RUN_WAIT_S=5 "$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 &
harness=$!
wait_for_out "waiting for the daily ingest"
grep -q '^teky practice run' "$STUB_LOG" 2>/dev/null && fail "ran while the ingest held the harness lock"
touch "$tmp/release"
wait "$holder"
wait "$harness" || fail "harness exit $?"
grep -q '^app 1 end' "$STUB_LOG" || fail "the run never went after the ingest ended"

echo "a run gives up on an ingest that takes too long"
hold_lock ingest
rm -f "$STUB_LOG" "$STUB_LOG.runs"
status=0
TEKY_HARNESS_RUN_WAIT_S=0.2 "$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 || status=$?
((status == 1)) || fail "exit $status, expected 1"
grep -q "another harness run" "$tmp/out" || fail "no refusal note"
[[ ! -e $STUB_LOG ]] || fail "ran after giving up"
touch "$tmp/release"
wait "$holder"

echo "a run started during a real ingest waits for it"
rm -f "$STUB_LOG" "$STUB_LOG.runs" "$tmp/release"
# Left by yesterday's run: the ingest must say it holds the lock itself.
echo "run pid 1 since 09:00:00" >"$tmp/locks/harness.lock"
STUB_INGEST_HOLD=$tmp/release "$h/scripts/harness.sh" ingest >"$tmp/ingest-out" 2>&1 &
ingester=$!
for _ in $(seq 100); do grep -q '^teky practice ingest' "$STUB_LOG" 2>/dev/null && break; sleep 0.05; done
grep -q '^teky practice ingest' "$STUB_LOG" || fail "the ingest never started"
TEKY_HARNESS_RUN_WAIT_S=5 "$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 &
harness=$!
wait_for_out "waiting for the daily ingest"
touch "$tmp/release"
wait "$ingester" || fail "ingest exit $?"
wait "$harness" || fail "harness exit $?"
grep -q '^app 1 end' "$STUB_LOG" || fail "the run never went after the ingest ended"

echo "a run waiting on the ingest is refused once another run takes the lock"
rm -f "$STUB_LOG" "$STUB_LOG.runs" "$tmp/held" "$tmp/swap" "$tmp/release"
(flock -n 5 && echo "ingest pid x" >&5 && touch "$tmp/held" && until [[ -e $tmp/swap ]]; do sleep 0.05; done &&
  echo "run pid y" >"$tmp/locks/harness.lock" && until [[ -e $tmp/release ]]; do sleep 0.05; done) 5>"$tmp/locks/harness.lock" &
holder=$!
for _ in $(seq 100); do [[ -e $tmp/held ]] && break; sleep 0.05; done
[[ -e $tmp/held ]] || fail "the fake holder never took the lock"
TEKY_HARNESS_RUN_WAIT_S=30 "$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 &
harness=$!
wait_for_out "waiting for the daily ingest"
touch "$tmp/swap"
for _ in $(seq 100); do kill -0 "$harness" 2>/dev/null || break; sleep 0.05; done
if kill -0 "$harness" 2>/dev/null; then
  kill "$harness"
  touch "$tmp/release"
  wait "$holder"
  fail "kept waiting after another run took the lock"
fi
status=0
wait "$harness" || status=$?
((status == 1)) || fail "exit $status, expected 1"
grep -q "another harness run" "$tmp/out" || fail "no refusal note"
grep -q '^teky practice run' "$STUB_LOG" 2>/dev/null && fail "ran while another run held the lock"
touch "$tmp/release"
wait "$holder"
rm -f "$tmp/swap" "$tmp/release"

echo "a run checking in before the holder writes its line waits instead of refusing"
rm -f "$STUB_LOG" "$STUB_LOG.runs" "$tmp/held" "$tmp/release"
(flock -n 5 && touch "$tmp/held" && sleep 0.5 && echo "ingest pid x" >&5 && until [[ -e $tmp/release ]]; do sleep 0.05; done) 5>"$tmp/locks/harness.lock" &
holder=$!
for _ in $(seq 100); do [[ -e $tmp/held ]] && break; sleep 0.05; done
[[ -e $tmp/held ]] || fail "the fake holder never took the lock"
TEKY_HARNESS_RUN_WAIT_S=5 "$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 &
harness=$!
wait_for_out "waiting for the daily ingest"
touch "$tmp/release"
wait "$holder"
wait "$harness" || fail "harness exit $?"
grep -q '^app 1 end' "$STUB_LOG" || fail "the run never went after the ingest ended"
rm -f "$tmp/release"

echo "a run checking in before a new ingest overwrites the last run's line waits instead of refusing"
rm -f "$STUB_LOG" "$STUB_LOG.runs" "$tmp/held" "$tmp/read" "$tmp/release"
echo "run pid 1 since 09:00:00" >"$tmp/locks/harness.lock"
(flock -n 5 && touch "$tmp/held" && until [[ -e $tmp/read ]]; do sleep 0.01; done &&
  echo "ingest pid x" >"$tmp/locks/harness.lock" && until [[ -e $tmp/release ]]; do sleep 0.05; done) 5<>"$tmp/locks/harness.lock" &
holder=$!
for _ in $(seq 100); do [[ -e $tmp/held ]] && break; sleep 0.05; done
[[ -e $tmp/held ]] || fail "the fake holder never took the lock"
STUB_CUT_SIGNAL=$tmp/read TEKY_HARNESS_RUN_WAIT_S=5 "$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 &
harness=$!
wait_for_out "waiting for the daily ingest"
touch "$tmp/release"
wait "$holder"
wait "$harness" || fail "harness exit $?"
grep -q '^app 1 end' "$STUB_LOG" || fail "the run never went after the ingest ended"
rm -f "$tmp/read" "$tmp/release"

echo "an ingest run fast-forwards, migrates and only ingests, holding the VM lock"
echo newest >>"$work/backend/a.txt"
git -C "$work" commit -qam newest
git -C "$work" push -q origin main
ingest_run
((status == 0)) || fail "exit $status"
[[ $(git -C "$h" rev-parse HEAD) == $(git -C "$work" rev-parse HEAD) ]] || fail "checkout not fast-forwarded"
grep -q '^alembic upgrade head$' "$STUB_LOG" || fail "no migration"
[[ $(calls) == "teky practice ingest" ]] || fail "steps: $(calls)"
grep -q '^playwright' "$STUB_LOG" && fail "installed a browser for an ingest"
grep -q 'harness sync' "$STUB_LOG" && fail "synced accounts for an ingest"
grep -qF '[locked run_lock=held dry_run=true readonly=true]' "$STUB_LOG" || fail "ingest ran without the VM lock or outside dry run"

echo "an ingest waits for a CI job already running"
touch "$STUB_CI_BUSY"
rm -f "$STUB_LOG" "$STUB_LOG.runs"
"$h/scripts/harness.sh" ingest >"$tmp/out" 2>&1 &
harness=$!
sleep 0.5
grep -q '^teky practice ingest' "$STUB_LOG" && fail "ingested while CI ran"
rm "$STUB_CI_BUSY"
wait "$harness" || fail "harness exit $?"
grep -q '^teky practice ingest' "$STUB_LOG" || fail "ingest never ran after CI"

echo "a failed ingest exits 1"
STUB_INGEST_EXIT=1 ingest_run
((status == 1)) || fail "exit $status, expected 1"
grep -q "ingest failed" "$tmp/out" || fail "no failure note"

echo "an ingest waits for a harness run instead of refusing"
rm -f "$STUB_LOG"
hold_lock run
TEKY_HARNESS_INGEST_WAIT_S=5 "$h/scripts/harness.sh" ingest >"$tmp/out" 2>&1 &
harness=$!
wait_for_out "waiting for a harness run"
grep -q '^teky practice ingest' "$STUB_LOG" 2>/dev/null && fail "ingested while a run held the harness lock"
touch "$tmp/release"
wait "$holder"
wait "$harness" || fail "harness exit $?"
grep -q '^teky practice ingest' "$STUB_LOG" || fail "ingest never ran after the run ended"
(
  flock -n 5
  TEKY_HARNESS_INGEST_WAIT_S=0.2 ingest_run
  ((status == 1)) || fail "exit $status, expected 1"
  grep -q "another harness run" "$tmp/out" || fail "no refusal note"
  [[ ! -e $STUB_LOG ]] || fail "ingested without the harness lock"
) 5>"$tmp/locks/harness.lock"

echo "an ingest that fast-forwards harness.sh re-execs as ingest"
git -C "$work" pull -q origin main
sed -i 's/^  with_vm practice ingest ||/  say "newer harness"\n&/' "$work/scripts/harness.sh"
grep -q 'say "newer harness"' "$work/scripts/harness.sh" || fail "test setup: marker not added"
git -C "$work" commit -qam "newer harness"
git -C "$work" push -q origin main
rm -f "$STUB_LOG"
status=0
"$sh/scripts/harness.sh" ingest >"$tmp/out" 2>&1 || status=$?
((status == 0)) || fail "exit $status"
grep -q "newer harness" "$tmp/out" || fail "ran the old harness.sh after fast-forwarding it"
[[ $(grep -c '^teky ' "$STUB_LOG") == 1 ]] || fail "more than one teky step"
grep -q '^teky practice ingest' "$STUB_LOG" || fail "no ingest"
grep '^teky ' "$STUB_LOG" | grep -qv 'run_lock=held' && fail "the rerun let go of the harness lock"

echo "ingest refuses extra arguments"
ingest_run --n 1
((status == 2)) || fail "exit $status, expected 2"
[[ ! -e $STUB_LOG ]] || fail "ran something with extra arguments"

echo "Quinn's checkout never syncs accounts and reads no jobs of its own"
quinn_env='TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice_quinn
TEKY_PRACTICE_PERSONA=quinn
TEKY_HARNESS_PULL_ANSWERS=false
TEKY_ATS_ACCOUNT_EMAIL=casey+quinn@example.com'
echo "$quinn_env" >"$h/.env"
run --n 1 --recheck "$id"
((status == 0)) || fail "exit $status"
expected="teky practice run --n 1
app 1 start
app 1 end
teky practice prepare --after-fix $id
teky practice report"
[[ $(calls) == "$expected" ]] || fail "Quinn's steps: $(calls)"
grep '^teky practice \(run\|prepare\)' "$STUB_LOG" | grep -qv '\[locked run_lock=held dry_run=true readonly=true\]' &&
  fail "a Quinn application ran without the VM lock or outside dry run"
STUB_PULL_EXIT=4 run --n 1
((status == 0)) || fail "exit $status: a conflict from a sync that never runs"
ingest_run
((status == 2)) || fail "exit $status, expected 2"
[[ ! -e $STUB_LOG ]] || fail "Quinn's checkout ingested"

echo "seed passes its input through to practice seed, under the harness lock"
seed_in='[{"apply_url": "https://jobs.example.com/1", "company": "Example Co", "title": "Engineer", "hosted_app_id": "x"}]'
seed() {
  rm -f "$STUB_LOG" "$STUB_LOG.seed"
  status=0
  printf '%s' "$seed_in" | "$h/scripts/harness.sh" seed "$@" >"$tmp/out" 2>&1 || status=$?
}
seed
((status == 0)) || fail "exit $status"
[[ $(calls) == "teky practice seed" ]] || fail "seed steps: $(calls)"
[[ $(cat "$STUB_LOG.seed") == "$seed_in" ]] || fail "seed got '$(cat "$STUB_LOG.seed" 2>/dev/null)'"
grep -qF 'run_lock=held' "$STUB_LOG" || fail "seeded without the harness lock"
grep -q '^playwright' "$STUB_LOG" && fail "installed a browser for a seed"
seed --n 1
((status == 2)) || fail "exit $status, expected 2"
[[ ! -e $STUB_LOG ]] || fail "seeded with extra arguments"

echo "a seed waits for a harness run, and gives up on one that takes too long"
hold_lock run
TEKY_HARNESS_INGEST_WAIT_S=0.2 seed
((status == 1)) || fail "exit $status, expected 1"
grep -q "another harness run" "$tmp/out" || fail "no refusal note"
rm -f "$STUB_LOG"
TEKY_HARNESS_INGEST_WAIT_S=5 seed &
seeder=$!
wait_for_out "waiting for a harness run"
grep -q '^teky practice seed' "$STUB_LOG" 2>/dev/null && fail "seeded while a run held the harness lock"
touch "$tmp/release"
wait "$holder"
wait "$seeder" || fail "seed exit $?"
grep -q '^teky practice seed' "$STUB_LOG" || fail "the seed never went after the run ended"

echo "a run waits for a seed instead of refusing"
hold_lock seed
rm -f "$STUB_LOG" "$STUB_LOG.runs"
TEKY_HARNESS_RUN_WAIT_S=5 "$h/scripts/harness.sh" run --n 1 >"$tmp/out" 2>&1 &
harness=$!
wait_for_out "waiting for a seed"
grep -q '^teky practice run' "$STUB_LOG" 2>/dev/null && fail "ran while a seed held the harness lock"
touch "$tmp/release"
wait "$holder"
wait "$harness" || fail "harness exit $?"
grep -q '^app 1 end' "$STUB_LOG" || fail "the run never went after the seed ended"

echo "a persona and database that don't match are refused, by the values that count (the last)"
maddox_db=TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice
for env in 'TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice_quinn' \
  "$maddox_db
TEKY_PRACTICE_PERSONA=quinn" \
  "$quinn_env
$maddox_db"; do
  echo "$env" >"$h/.env"
  run --n 1
  ((status == 2)) || fail "exit $status, expected 2, for: $env"
  [[ ! -e $STUB_LOG ]] || fail "ran with a persona on the wrong database"
done
echo "$maddox_db
TEKY_PRACTICE_PERSONA=quinn
TEKY_PRACTICE_PERSONA=" >"$h/.env"
run --n 0
((status == 0)) || fail "exit $status: a persona cleared later still counted"
grep -q '^teky harness sync --pull' "$STUB_LOG" || fail "Maddox's checkout didn't sync"

echo "Quinn's checkout refuses without its +quinn login email or with Maddox's answers pulled"
for drop in TEKY_ATS_ACCOUNT_EMAIL TEKY_HARNESS_PULL_ANSWERS; do
  grep -v "^$drop=" <<<"$quinn_env" >"$h/.env"
  run --n 1
  ((status == 2)) || fail "exit $status, expected 2, without $drop"
  [[ ! -e $STUB_LOG ]] || fail "ran without $drop"
  seed
  ((status == 2)) || fail "seed exit $status, expected 2, without $drop"
done
for bad in 'TEKY_ATS_ACCOUNT_EMAIL=casey@example.com' 'TEKY_HARNESS_PULL_ANSWERS=true'; do
  printf '%s\n%s\n' "$quinn_env" "$bad" >"$h/.env"
  run --n 1
  ((status == 2)) || fail "exit $status, expected 2, with a later $bad"
  [[ ! -e $STUB_LOG ]] || fail "ran with a later $bad"
done
echo 'TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice' >"$h/.env"
seed
((status == 2)) || fail "exit $status, expected 2: seeded Maddox's checkout"
[[ ! -e $STUB_LOG ]] || fail "seeded Maddox's checkout"

echo "practice.sh --remote runs Quinn's checkout and copies its results to var/practice-quinn"
loc=$tmp/local
mkdir -p "$loc/scripts" "$tmp/sshbin" "$tmp/vm/teky-practice/var/practice" "$tmp/vm/teky-practice-quinn/var/practice"
cp "$src/scripts/practice.sh" "$loc/scripts/"
echo maddox >"$tmp/vm/teky-practice/var/practice/which"
echo quinn >"$tmp/vm/teky-practice-quinn/var/practice/which"
# The VM's side: logs each command, keeps what a seed sends, and tars var/practice from $tmp/vm.
cat >"$tmp/sshbin/ssh" <<'EOF'
#!/usr/bin/env bash
cmd=${!#}
cmd=${cmd#*lima-colima \'}
cmd=${cmd%\'}
echo "$cmd" >>"$STUB_LOG"
case "$cmd" in
  *"harness.sh seed"*) cat >"$STUB_LOG.seed" ;;
  "cd "*"/var/practice && tar -cz .")
    d=${cmd#cd }
    tar -cz -C "$STUB_VM/${d%% *}" .
    ;;
esac
EOF
chmod +x "$tmp/sshbin/ssh"
remote() {
  rm -f "$STUB_LOG" "$STUB_LOG.seed"
  rm -rf "$loc/var"
  status=0
  printf '%s' "$seed_in" | PATH="$tmp/sshbin:$PATH" STUB_VM=$tmp/vm "$loc/scripts/practice.sh" --remote "$@" >"$tmp/out" 2>&1 || status=$?
}
remote --persona quinn run --n 2
((status == 0)) || fail "exit $status"
[[ $(head -1 "$STUB_LOG") == "teky-practice-quinn/scripts/harness.sh run --n 2" ]] || fail "ran: $(head -1 "$STUB_LOG")"
[[ $(cat "$loc/var/practice-quinn/which" 2>/dev/null) == quinn ]] || fail "Quinn's results not in var/practice-quinn"
[[ ! -e $loc/var/practice ]] || fail "Quinn's results went into Maddox's var/practice"
remote run --n 2
((status == 0)) || fail "exit $status"
[[ $(head -1 "$STUB_LOG") == "teky-practice/scripts/harness.sh run --n 2" ]] || fail "ran: $(head -1 "$STUB_LOG")"
[[ $(cat "$loc/var/practice/which" 2>/dev/null) == maddox ]] || fail "Maddox's results not in var/practice"
remote --persona quinn seed
((status == 0)) || fail "exit $status"
[[ $(cat "$STUB_LOG") == "teky-practice-quinn/scripts/harness.sh seed" ]] || fail "seed ran: $(cat "$STUB_LOG")"
[[ $(cat "$STUB_LOG.seed") == "$seed_in" ]] || fail "the seed input didn't reach the VM"
for bad in "--persona someone run" "--persona quinn ingest" "seed" "--persona quinn seed --n 1" "--persona quinn run --n 1;x"; do
  # shellcheck disable=SC2086
  remote $bad
  ((status == 2)) || fail "exit $status, expected 2, for $bad"
  [[ ! -e $STUB_LOG ]] || fail "'$bad' reached the VM"
done

echo "a checkout that isn't on teky_practice is refused"
echo 'TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_real' >"$h/.env"
run --n 1
((status == 2)) || fail "exit $status, expected 2"
[[ ! -e $STUB_LOG ]] || fail "ran something against teky_real"

echo "bad arguments are refused"
run --n x
((status == 2)) || fail "exit $status, expected 2"

echo "harness: all passed"
