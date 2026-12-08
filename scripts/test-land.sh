#!/usr/bin/env bash
# Runs scripts/land.sh in a throwaway clone of a throwaway origin, with a stub gh whose CI run is
# in progress once, then ends with the next of $STUB_CONCLUSIONS for each attempt (no run at all
# when it is empty). Right after a rerun the stub still shows the old attempt once, as GitHub does.
# Main is green unless $STUB_MAIN (its nightly run) or $STUB_MAIN_PUSH (a failed push run) say not.
# A red attempt failed a test unless the same place in $STUB_LOST says its runner was "lost".
set -euo pipefail

# A pre-push hook in a worktree exports GIT_DIR and friends; they'd point git init at the real repo.
unset $(git rev-parse --local-env-vars)
cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_ASKPASS=/bin/false GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
export TEKY_PUSH_LOCK="$tmp/push.lock" TEKY_LAND_POLL_S=0 STUB_LOG="$tmp/calls"
export TEKY_LAND_DIR="$tmp/land"
export PATH="$tmp/bin:$PATH"

mkdir -p "$tmp/bin"
cat >"$tmp/bin/gh" <<'EOF'
#!/usr/bin/env bash
echo "gh $*" >>"$STUB_LOG"
# What ci-local.sh's pre-push skip asks: the land's own run, and GitHub's filtered run list.
case "$1 $2" in
  "api repos/{owner}/{repo}/actions/runs/43" | "api repos/{owner}/{repo}/actions/runs/x1") echo "${STUB_LAND_RUN:-}"; exit ;;
  "api repos/{owner}/{repo}/actions/workflows/ci.yml/runs?"*) echo "${STUB_PASSED_COUNT:-0}"; exit ;;
  "api repos/{owner}/{repo}/actions/runs/42/jobs?"*)
    read -ra lost <<<"${STUB_LOST:-}"
    step=failure
    [[ ${lost[$(($(cat "$STUB_LOG.attempt" 2>/dev/null || echo 1) - 1))]:-} == lost ]] && step=null
    printf '{"jobs":[{"id":1,"conclusion":"success","runner_name":"mac-mini","steps":[{"conclusion":"success"}]},'
    printf '{"id":2,"conclusion":"failure","runner_name":"gaming-pc","steps":[{"conclusion":"success"},{"conclusion":%s}]}]}\n' \
      "$([[ $step == null ]] && echo null || echo '"failure"')"
    exit
    ;;
esac
[[ -n ${STUB_CONCLUSIONS:-}${STUB_HANG:-} ]] || exit 0
read -ra conclusions <<<"${STUB_CONCLUSIONS:-}"
attempt=$(cat "$STUB_LOG.attempt" 2>/dev/null || echo 1)
# Refuse --json fields that gh 2.45 (WSL's) doesn't have, as it does.
args=("$@")
for i in "${!args[@]}"; do
  [[ ${args[i]} == --json ]] || continue
  IFS=, read -ra fields <<<"${args[i + 1]}"
  for f in "${fields[@]}"; do
    case " conclusion createdAt databaseId displayTitle event headBranch headSha jobs name number startedAt status updatedAt url workflowDatabaseId workflowName " in
      *" $f "*) ;;
      *) echo "Unknown JSON field: \"$f\"" >&2; exit 1 ;;
    esac
  done
done
case "$1 $2" in
  "run list")
    [[ -z ${STUB_GH_DOWN:-} || " $* " != *" --branch main "* ]] || exit 1
    if [[ " $* " == *" --branch main --status completed --event schedule "* ]]; then echo "${STUB_MAIN:-}"
    elif [[ " $* " == *" --branch main --status failure --event push "* ]]; then echo "${STUB_MAIN_PUSH:-}"
    elif [[ " $* " == *" --branch main --status completed --event workflow_dispatch "* ]]; then echo "${STUB_MAIN_DISPATCH:-}"
    elif [[ " $* " == *" --branch main "* ]]; then echo "2099-01-01T00:00:00Z|9|success"
    else echo 42; fi
    ;;
  "run rerun")
    [[ -z ${STUB_RERUN_FAIL:-} ]] || exit 1
    echo $((attempt + 1)) >"$STUB_LOG.attempt"
    touch "$STUB_LOG.stale"
    if [[ -n ${STUB_RERUN_QUEUED:-} ]]; then
      touch "$STUB_LOG.queued"
      # Return just past a second boundary, so the land can't tick over into the next second
      # before it reads the rerun as queued.
      micro=$((1050000 - 10#${EPOCHREALTIME#*[.,]}))
      sleep "$(printf '%d.%06d' $((micro / 1000000)) $((micro % 1000000)))"
    fi
    ;;
  "run view")
    if [[ " $* " == *" --log-failed "* ]]; then
      if [[ $3 == 7 ]]; then echo "${STUB_MAIN_LOG:-}"; else echo "${STUB_FAILED_LOG:-step x failed}"; fi
    fi
    ;;
  "api repos/{owner}/{repo}/actions/runs/42")
    n=$(cat "$STUB_LOG.views" 2>/dev/null || echo 0)
    echo $((n + 1)) >"$STUB_LOG.views"
    if [[ -f $STUB_LOG.stale ]]; then
      rm "$STUB_LOG.stale"
      printf 'completed|%s|https://ci.invalid/42|%s\n' "${conclusions[attempt - 2]}" $((attempt - 1))
    elif [[ -f $STUB_LOG.queued ]]; then
      rm "$STUB_LOG.queued"
      printf 'queued||https://ci.invalid/42|%s\n' "$attempt"
    elif ((n == 0)) || [[ -n ${STUB_HANG:-} ]]; then
      # Someone pushes to main past the queue while CI runs.
      if [[ -n ${STUB_MOVE:-} ]]; then
        (cd "$STUB_MOVE" && echo again >>d.txt && git add -A && git commit -qm again && git push -q origin main) >/dev/null 2>&1
      fi
      printf 'in_progress||https://ci.invalid/42|%s\n' "$attempt"
    else
      c=${conclusions[attempt - 1]:-${conclusions[-1]}}
      printf 'completed|%s|https://ci.invalid/42|%s\n' "$c" "$attempt"
    fi
    ;;
esac
EOF
chmod +x "$tmp/bin/gh"

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" >&2
  exit 1
}
git init -q --bare -b main "$tmp/origin.git"
git clone -q "file://$tmp/origin.git" "$tmp/other" 2>/dev/null
dev=$tmp/dev
git init -q -b main "$dev"
git -C "$dev" remote add origin "file://$tmp/origin.git"
mkdir -p "$dev/scripts"
cp "$src/scripts/land.sh" "$src/scripts/land-ledger.py" "$src/scripts/land-status.py" "$src/scripts/ci-local.sh" \
  "$src/scripts/ci-lost-jobs.py" "$dev/scripts/"
echo "scripts/" >"$dev/.git/info/exclude"
commit() {
  echo "$2" >"$1/$3"
  git -C "$1" add -A
  git -C "$1" commit -q -m "$2"
  git -C "$1" rev-parse HEAD
}
throwaway() {
  [[ $(git -C "$1" remote get-url origin) == "file://$tmp/"* ]] || { echo "FAIL: $1 isn't a throwaway clone" >&2; exit 1; }
}
# land.sh lands whatever checkout it runs in, so never let it run outside the throwaway ones.
run() {
  local dir=$1
  throwaway "$dir"
  rm -f "$STUB_LOG" "$STUB_LOG".*
  status=0
  (cd "$dir" && STUB_CONCLUSIONS=${conclusions:-} STUB_MOVE=${move:-} STUB_FAILED_LOG=${failed_log:-step x failed} \
    STUB_MAIN=${main_run:-} STUB_MAIN_LOG=${main_log:-} STUB_RERUN_FAIL=${rerun_fail:-} \
    STUB_MAIN_DISPATCH=${main_dispatch:-} STUB_RERUN_QUEUED=${rerun_queued:-} STUB_MAIN_PUSH=${main_push:-} \
    STUB_GH_DOWN=${gh_down:-} STUB_LOST=${lost:-} "$dev/scripts/land.sh" ${fix_why:+--fix "$fix_why"}) >"$tmp/out" 2>&1 || status=$?
}
# Starts a land in $1 whose CI run never finishes, and returns once it is waiting on the run.
run_hanging() {
  throwaway "$1"
  rm -f "$STUB_LOG" "$STUB_LOG".*
  (cd "$1" && STUB_HANG=1 exec "$dev/scripts/land.sh") >"$tmp/out" 2>&1 &
  pid=$!
  for _ in $(seq 1 100); do
    [[ -s $STUB_LOG.views ]] && return
    sleep 0.1
  done
  kill -KILL "$pid"
  fail "land never got to waiting on CI"
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  grep -q "$2" "$tmp/out" || fail "output doesn't say '$2'"
}
remote() { git -C "$dev" ls-remote origin "refs/heads/$1" | cut -f1; }
# field <branch> <key>: a ledger field, a list as one item per line, attribution as "test: label".
field() {
  python3 -c '
import json, sys
v = json.load(open(sys.argv[1]))[sys.argv[2]]
if isinstance(v, list):
    v = "\n".join(x["test"] + ": " + x["label"] if isinstance(x, dict) else x for x in v)
print(json.dumps(v) if not isinstance(v, str) else v)
' "$TEKY_LAND_DIR/$1.json" "$2"
}
expect_ledger() {
  [[ $(field "$1" state) == "$2" ]] || fail "ledger state $(field "$1" state), expected $2"
  [[ $(field "$1" reason) == "$3" ]] || fail "ledger reason $(field "$1" reason), expected $3"
}
# The last <count> events as "n branch state".
last_events() { tail -n "$1" "$TEKY_LAND_DIR/events" | awk '{print $1, $3, $4}'; }
reruns() { grep -c -- "run rerun 42 --failed" "$STUB_LOG" || true; }

ci_log=$'test\tbackend\t2026-11-20T10:00:00.1234567Z FAILED tests/test_a.py::test_one - AssertionError: boom
test\tweb\t2026-11-20T10:00:01.0000000Z  FAIL  src/a.test.ts > suite > works
lint\truff\t2026-11-20T10:00:02.0000000Z teky/x.py:12:5: F401 unused import
test\tbackend\t2026-11-20T10:00:03.0000000Z tests/test_a.py:40: AssertionError
test\tbackend\t2026-11-20T10:00:04.0000000Z ERROR tests/test_b.py::test_two - fixture broke
test\te2e\t2026-11-20T10:00:05.0000000Z ##[error]  1) [chromium] › e2e/smoke.spec.ts:14:5 › the queue shows ─────
test\te2e\t2026-11-20T10:00:06.0000000Z     [chromium] › e2e/smoke.spec.ts:14:5 › the queue shows ────
test\te2e\t    e2e/copilot.spec.ts:162:1 › fills the form
test\tbackend\t2026-11-20T10:00:07.0000000Z FAILED tests/test_a.py::test_one - again'
ci_ids=$'tests/test_a.py::test_one\nsrc/a.test.ts > suite > works\nteky/x.py:12\ntests/test_b.py::test_two
e2e/smoke.spec.ts:14 › the queue shows\ne2e/copilot.spec.ts:162 › fills the form'

commit "$dev" base a.txt >/dev/null
git -C "$dev" push -q origin main
git -C "$tmp/other" pull -q origin main
git -C "$dev" checkout -q -b lane-x
commit "$dev" lane b.txt >/dev/null
# main moves on while the lane works, so landing has to rebase.
moved=$(commit "$tmp/other" moved c.txt)
git -C "$tmp/other" push -q origin main

echo "dirty tree is refused, and nothing goes in the ledger"
echo dirty >"$dev/b.txt"
conclusions=success run "$dev"
expect 2 "commit or drop"
[[ $(remote main) == "$moved" ]] || fail "main moved"
[[ ! -e $TEKY_LAND_DIR/lane-x.json ]] || fail "ledger written before the lock"
git -C "$dev" checkout -q b.txt

echo "no CI run: main stays, the ledger says why"
conclusions="" run "$dev"
expect 1 "no CI run"
[[ $(remote main) == "$moved" ]] || fail "main moved without CI"
expect_ledger lane-x failed no-run
[[ $(last_events 2) == $'1 lane-x running\n2 lane-x failed' ]] || fail "events: $(last_events 2)"
[[ $(field lane-x log) == "$tmp/out" ]] || fail "ledger log is $(field lane-x log)"
[[ $(field lane-x files) == b.txt ]] || fail "ledger files: $(field lane-x files)"
[[ $(field lane-x pid) =~ ^[0-9]+$ ]] || fail "no pid in the ledger"
no_run_sha=$(git -C "$dev" rev-parse HEAD)

echo "failed CI twice: one rerun, main stays, the failing tests are parsed and attributed"
conclusions="failure failure" failed_log=$ci_log run "$dev"
expect 1 "CI failure"
grep -q "this land retries ${no_run_sha:0:12}: no-run" "$tmp/out" || fail "no retry note"
grep -q "FAILED tests/test_a.py::test_one" "$tmp/out" || fail "no failed-step log"
grep -q "rerun failed too" "$tmp/out" || fail "doesn't say the rerun failed"
grep -q "gh run rerun 42" "$tmp/out" || fail "no rerun hint"
[[ $(reruns) == 1 ]] || fail "reran $(reruns) times"
[[ $(remote main) == "$moved" ]] || fail "main moved after a failure"
expect_ledger lane-x failed tests
[[ $(field lane-x failed_tests) == "$ci_ids" ]] || fail "failed_tests: $(field lane-x failed_tests)"
[[ $(field lane-x rerun) == true ]] || fail "rerun not recorded"
[[ $(field lane-x run_url) == https://ci.invalid/42 ]] || fail "run_url: $(field lane-x run_url)"
failed_sha=$(git -C "$dev" rev-parse HEAD)
grep -q "  tests/test_a.py::test_one: new in ${failed_sha:0:12}" "$tmp/out" || fail "no 'new in' attribution"
[[ $(field lane-x attribution | grep -c "new in ${failed_sha:0:12}") == 6 ]] || fail "attribution: $(field lane-x attribution)"
[[ $(last_events 2) == $'3 lane-x running\n4 lane-x failed' ]] || fail "events: $(last_events 2)"

echo "failing again: the same test is the earlier failure, one failing on main isn't this change"
# The nightly (schedule) run is red; an older manual run was green. Only a fix lands on red main.
conclusions="failure failure" failed_log=$ci_log main_run="2026-11-20T07:00:00Z|7|failure" fix_why="fixes x" \
  main_dispatch="2026-11-19T12:00:00Z|8|success" main_log=$'lint\truff\t2026-11-20T09:00:00.0000000Z teky/x.py:12:5: F401 unused import' run "$dev"
expect 1 "CI failure"
grep -q "this land retries ${failed_sha:0:12}: tests/test_a.py::test_one" "$tmp/out" || fail "retry note lacks the tests"
attribution=$(field lane-x attribution)
grep -qx "tests/test_a.py::test_one: same as the earlier failure of ${failed_sha:0:12}" <<<"$attribution" || fail "attribution: $attribution"
grep -qx "teky/x.py:12: also failing on main (not this change)" <<<"$attribution" || fail "attribution: $attribution"
grep -q "  teky/x.py:12: also failing on main" "$tmp/out" || fail "main attribution not printed"
grep -q -- "--event schedule" "$STUB_LOG" || fail "didn't look at main's nightly run"

echo "a rerun that won't start: failed without waiting"
conclusions="failure success" rerun_fail=1 run "$dev"
expect 1 "couldn't start a rerun"
expect_ledger lane-x failed tests
[[ $(field lane-x rerun) == false ]] || fail "rerun recorded though it never started"
[[ $(grep -c "actions/runs/42 " "$STUB_LOG") == 2 ]] || fail "waited after the rerun failed"

echo "green CI after in_progress: main fast-forwards to the rebased sha, the queue branch goes"
printf '#!/bin/sh\necho "${TEKY_LAND_RUN:-}" >>"%s"\n' "$tmp/hook-runs" >"$dev/.git/hooks/pre-push"
chmod +x "$dev/.git/hooks/pre-push"
conclusions=success run "$dev"
expect 0 "main is now"
[[ $(cat "$tmp/hook-runs") == 42 ]] || fail "the pre-push hook wasn't told the land's run: $(cat "$tmp/hook-runs")"
rm "$dev/.git/hooks/pre-push"
grep -q "CI in_progress https://ci.invalid/42" "$tmp/out" || fail "in-progress line lost the run link"
sha=$(git -C "$dev" rev-parse HEAD)
[[ $(remote main) == "$sha" ]] || fail "main isn't the landed sha"
[[ $(git -C "$dev" rev-parse HEAD~1) == "$moved" ]] || fail "lane wasn't rebased on main"
[[ -z $(remote queue/lane-x) ]] || fail "queue branch left behind"
grep -q -- "--commit $sha" "$STUB_LOG" || fail "CI run not looked up by the landed sha"
[[ $(reruns) == 0 ]] || fail "reran a green run"
expect_ledger lane-x landed null
[[ $(field lane-x sha) == "$sha" ]] || fail "ledger sha isn't the rebased one"
[[ $(field lane-x rerun) == false ]] || fail "rerun recorded without one"

echo "nothing left to land"
conclusions=success run "$dev"
expect 0 "nothing to land"
expect_ledger lane-x landed null
[[ $(last_events 1) == "12 lane-x landed" ]] || fail "events: $(last_events 1)"

echo "a fetch that fails before the land starts leaves the last entry alone"
cp "$TEKY_LAND_DIR/lane-x.json" "$tmp/entry" && cp "$TEKY_LAND_DIR/events" "$tmp/events"
git -C "$dev" remote set-url origin "file://$tmp/missing.git"
conclusions=success run "$dev"
git -C "$dev" remote set-url origin "file://$tmp/origin.git"
[[ $status != 0 ]] || fail "landed without origin"
cmp -s "$TEKY_LAND_DIR/lane-x.json" "$tmp/entry" || fail "ledger entry changed: $(cat "$TEKY_LAND_DIR/lane-x.json")"
cmp -s "$TEKY_LAND_DIR/events" "$tmp/events" || fail "events changed"

echo "a flake: red, then green on the rerun past a stale read, lands and logs the flake"
flaky=$(commit "$dev" lane3 g.txt)
conclusions="failure success" failed_log=$ci_log run "$dev"
expect 0 "main is now"
[[ $(remote main) == "$flaky" ]] || fail "main isn't the flaky lane's sha"
[[ $(reruns) == 1 ]] || fail "reran $(reruns) times"
expect_ledger lane-x landed null
[[ $(field lane-x rerun) == true ]] || fail "rerun not recorded"
grep -q " lane-x ${flaky:0:12} tests/test_a.py::test_one$" "$TEKY_LAND_DIR/flakes" || fail "flake not logged"
[[ $(wc -l <"$TEKY_LAND_DIR/flakes") == 6 ]] || fail "flakes: $(cat "$TEKY_LAND_DIR/flakes")"

echo "a rerun queued past the first attempt's queued deadline still gets waited on"
commit "$dev" lane4 i.txt >/dev/null
TEKY_LAND_QUEUED_MIN=0 conclusions="failure success" rerun_queued=1 run "$dev"
expect 0 "main is now"
grep -q "CI queued" "$tmp/out" || fail "the rerun never showed as queued"

echo "a lost runner: its jobs rerun without spending the flake rerun, and it lands with no flake"
lost_sha=$(commit "$dev" lost1 lost1.txt)
flakes_before=$(wc -l <"$TEKY_LAND_DIR/flakes")
conclusions="failure success" lost=lost run "$dev"
expect 0 "main is now"
[[ $(remote main) == "$lost_sha" ]] || fail "main isn't the lost run's sha"
grep -q "land: runner lost on gaming-pc; rerunning its jobs" "$tmp/out" || fail "doesn't say the runner was lost"
grep -q "counts as a flake" "$tmp/out" && fail "a lost runner counted as a flake"
[[ $(reruns) == 1 ]] || fail "reran $(reruns) times"
[[ $(field lane-x rerun) == false ]] || fail "the flake rerun was spent on a lost runner"
[[ $(field lane-x lost_reruns) == 1 ]] || fail "lost_reruns: $(field lane-x lost_reruns)"
[[ $(wc -l <"$TEKY_LAND_DIR/flakes") == "$flakes_before" ]] || fail "flakes: $(cat "$TEKY_LAND_DIR/flakes")"

echo "a failing step isn't a lost runner: the one flake rerun, as before"
commit "$dev" lost2 lost2.txt >/dev/null
conclusions="failure success" lost=real run "$dev"
expect 0 "counts as a flake"
grep -q "runner lost" "$tmp/out" && fail "a failing step read as a lost runner"
[[ $(reruns) == 1 ]] || fail "reran $(reruns) times"
[[ $(field lane-x rerun) == true ]] || fail "rerun not recorded"
[[ $(field lane-x lost_reruns) == 0 ]] || fail "lost_reruns: $(field lane-x lost_reruns)"

echo "lost, then failing a test: the flake rerun still comes"
commit "$dev" lost3 lost3.txt >/dev/null
conclusions="failure failure success" lost="lost real" run "$dev"
expect 0 "counts as a flake"
[[ $(reruns) == 2 ]] || fail "reran $(reruns) times"
[[ $(field lane-x lost_reruns) == 1 && $(field lane-x rerun) == true ]] || fail "lost_reruns/rerun not both recorded"

echo "lost every time: two lost-runner reruns, then the normal rerun, then it says the runner is gone"
commit "$dev" lost4 lost4.txt >/dev/null
before=$(remote main)
conclusions="failure failure failure failure" lost="lost lost lost lost" run "$dev"
expect 1 "the rerun lost its runner too; rerun when a runner is up: 'gh run rerun 42 --failed'"
grep -q "fix it" "$tmp/out" && fail "a lost runner told to fix the change"
[[ $(grep -c "runner lost on" "$tmp/out") == 2 ]] || fail "lost-runner reruns: $(grep -c "runner lost on" "$tmp/out")"
[[ $(reruns) == 3 ]] || fail "reran $(reruns) times"
[[ $(field lane-x lost_reruns) == 2 && $(field lane-x rerun) == true ]] || fail "lost_reruns/rerun not both recorded"
[[ $(remote main) == "$before" ]] || fail "main moved after a failure"
expect_ledger lane-x failed runner-down
git -C "$dev" reset -q --hard HEAD~1
git -C "$dev" push -q origin --delete queue/lane-x

echo "lost twice, then the normal rerun fails a test: fix it"
commit "$dev" lost5 lost5.txt >/dev/null
conclusions="failure failure failure failure" lost="lost lost lost real" run "$dev"
expect 1 "rerun failed too; fix it"
[[ $(reruns) == 3 ]] || fail "reran $(reruns) times"
expect_ledger lane-x failed tests
git -C "$dev" reset -q --hard HEAD~1
git -C "$dev" push -q origin --delete queue/lane-x

red_log=$'lint\truff\t2026-11-20T09:00:00.0000000Z teky/x.py:12:5: F401 unused import'
echo "red main: the land is refused before CI, main stays"
commit "$dev" lane6 k.txt >/dev/null
before=$(remote main)
conclusions=success main_run="2026-11-20T07:00:00Z|7|failure" main_log=$red_log run "$dev"
expect 1 "main is red"
grep -q "main red: run 7, failing teky/x.py:12" "$tmp/out" || fail "doesn't name the red run and its tests"
grep -q -- '--fix "<why>"' "$tmp/out" || fail "no --fix hint"
grep -q "gh workflow run ci.yml --ref main" "$tmp/out" || fail "no hint to rerun main's full run"
[[ $(remote main) == "$before" ]] || fail "main moved while red"
[[ -z $(remote queue/lane-x) ]] || fail "pushed to the queue while main is red"
expect_ledger lane-x failed main-red
[[ $(field lane-x fix) == null ]] || fail "fix recorded without --fix"

echo "a failed push run on main newer than the green nightly is red too"
conclusions=success main_run="2026-11-20T07:00:00Z|7|success" main_push="2026-11-20T08:00:00Z|7|failure" run "$dev"
expect 1 "main is red"
expect_ledger lane-x failed main-red

echo "--fix lands on red main, records why, and starts a full run on main"
lane6=$(git -C "$dev" rev-parse HEAD)
conclusions=success main_run="2026-11-20T07:00:00Z|7|failure" main_log=$red_log fix_why="unbreaks x.py" run "$dev"
expect 0 "landing anyway as a fix: unbreaks x.py"
[[ $(remote main) == "$lane6" ]] || fail "main isn't the fix"
expect_ledger lane-x landed null
[[ $(field lane-x fix) == "unbreaks x.py" ]] || fail "ledger fix: $(field lane-x fix)"
grep -qx "gh workflow run ci.yml --ref main" "$STUB_LOG" || fail "no full run started on main"

echo "--fix needs a reason; other args are still usage errors"
for args in --fix "--fix x y" --nope; do
  status=0
  # shellcheck disable=SC2086
  (cd "$dev" && "$dev/scripts/land.sh" $args) >"$tmp/out" 2>&1 || status=$?
  expect 2 "usage:"
done

echo "--fix on a green main doesn't start a full run"
lane8=$(commit "$dev" lane8 m.txt)
conclusions=success fix_why="belt and braces" run "$dev"
expect 0 "main is now"
[[ $(remote main) == "$lane8" ]] || fail "main isn't the land"
! grep -q "workflow run" "$STUB_LOG" || fail "started a full run though main was green"

echo "a broken health check warns and lands"
cp "$dev/scripts/land-status.py" "$tmp/land-status.py"
echo 'raise SystemExit(5)' >"$dev/scripts/land-status.py"
lane9=$(commit "$dev" lane9 n.txt)
conclusions=success run "$dev"
cp "$tmp/land-status.py" "$dev/scripts/land-status.py"
expect 0 "main's health check failed (exit 5)"
[[ $(remote main) == "$lane9" ]] || fail "main isn't the land"

echo "gh unreachable for main's health: lands anyway with a warning"
lane7=$(commit "$dev" lane7 l.txt)
conclusions=success gh_down=1 run "$dev"
expect 0 "main is now"
grep -q "couldn't check main's health" "$tmp/out" || fail "no warning about main's health"
[[ $(remote main) == "$lane7" ]] || fail "main isn't the land"
! grep -q "workflow run" "$STUB_LOG" || fail "started a full run without --fix"

echo "main refusing the push: failed with reason push, main stays"
commit "$dev" lane5 j.txt >/dev/null
cat >"$tmp/origin.git/hooks/pre-receive" <<EOF
#!/usr/bin/env bash
grep -q " refs/heads/main\$" && exit 1
exit 0
EOF
chmod +x "$tmp/origin.git/hooks/pre-receive"
before=$(remote main)
conclusions=success run "$dev"
rm "$tmp/origin.git/hooks/pre-receive"
[[ $status == 1 ]] || fail "exit status $status after main refused the push"
[[ $(remote main) == "$before" ]] || fail "main moved though it refused the push"
expect_ledger lane-x failed push

echo "main moving outside the queue during CI: main keeps the other push"
git -C "$tmp/other" pull -q origin main
commit "$dev" lane2 e.txt >/dev/null
conclusions=success move=$tmp/other run "$dev"
expect 1 "main moved outside the queue"
[[ $(remote main) == "$(git -C "$tmp/other" rev-parse HEAD)" ]] || fail "main isn't the other push"
expect_ledger lane-x failed main-moved

echo "a conflict leaves no rebase in progress"
commit "$dev" mine c.txt >/dev/null
git -C "$tmp/other" pull -q origin main
commit "$tmp/other" theirs c.txt >/dev/null
git -C "$tmp/other" push -q origin main
before=$(remote main)
conclusions=success run "$dev"
expect 1 "doesn't rebase cleanly"
[[ ! -d $dev/.git/rebase-merge && ! -d $dev/.git/rebase-apply ]] || fail "rebase left in progress"
[[ $(remote main) == "$before" ]] || fail "main moved after a conflict"
expect_ledger lane-x failed rebase

echo "a lane worktree lands its own branch"
git -C "$dev" fetch -q origin main
git -C "$dev" worktree add -q -b lane-y "$tmp/wt" origin/main
wt_sha=$(commit "$tmp/wt" lane-y f.txt)
conclusions=success run "$tmp/wt"
expect 0 "main is now"
[[ $(remote main) == "$wt_sha" ]] || fail "main isn't the worktree's sha"
grep -q -- "--branch queue/lane-y" "$STUB_LOG" || fail "worktree didn't use its own queue branch"
expect_ledger lane-y landed null
[[ $(field lane-y worktree) == "$tmp/wt" ]] || fail "ledger worktree: $(field lane-y worktree)"

echo "the lock makes a second landing wait"
exec 7<>"$TEKY_PUSH_LOCK"
flock 7
echo "held by test" >"$TEKY_PUSH_LOCK"
(cd "$tmp/wt" && STUB_CONCLUSIONS=success timeout 3 "$dev/scripts/land.sh") >"$tmp/out" 2>&1 && fail "landed while the lock was held"
grep -q "held by test" "$tmp/out" || fail "doesn't say who holds the lock"
exec 7>&-

echo "SIGTERM while waiting on CI: the ledger says interrupted"
commit "$tmp/wt" lane-y2 h.txt >/dev/null
run_hanging "$tmp/wt"
kill -TERM "$pid"
wait "$pid" && fail "land exited 0 after SIGTERM"
expect_ledger lane-y interrupted interrupted
[[ $(last_events 1) == *" lane-y interrupted" ]] || fail "events: $(last_events 1)"

echo "SIGKILL while waiting on CI: the ledger still says running, with the dead pid"
run_hanging "$tmp/wt"
kill -KILL "$pid"
{ wait "$pid"; } 2>/dev/null || true
expect_ledger lane-y running null
[[ $(field lane-y pid) == "$pid" ]] || fail "ledger pid $(field lane-y pid), expected $pid"

# hook_skip <TEKY_LAND_RUN> <run 43 as "path sha conclusion"> <filtered list count>: runs ci-local's
# pre-push check for $dev's HEAD; HOME moved so ci-local's PATH can't put a real gh first.
hook_skip() {
  (cd "$dev" && HOME=$tmp PRE_COMMIT_TO_REF=$(git rev-parse HEAD) TEKY_LAND_RUN=$1 STUB_LAND_RUN=$2 \
    STUB_PASSED_COUNT=$3 scripts/ci-local.sh --fast --plan) >"$tmp/out" 2>&1
  grep -q "CI already passed" "$tmp/out"
}
head_sha=$(git -C "$dev" rev-parse HEAD)
echo "pre-push: the land's own green run skips the tests, though GitHub's run list lags"
hook_skip 43 ".github/workflows/ci.yml $head_sha success" 0 || fail "pre-push didn't trust the land's green run"
echo "pre-push: the land's run for another sha, or a red one, doesn't"
hook_skip 43 ".github/workflows/ci.yml $moved success" 0 && fail "skipped on a run for another sha"
hook_skip 43 ".github/workflows/ci.yml $head_sha failure" 0 && fail "skipped on a red run"
hook_skip 43 ".github/workflows/other.yml $head_sha success" 0 && fail "skipped on another workflow's run"
echo "pre-push: a land's run that doesn't match still leaves the run list to decide"
hook_skip 43 ".github/workflows/ci.yml $moved success" 1 || fail "ignored the run list after a mismatch"
hook_skip x1 ".github/workflows/ci.yml $head_sha success" 0 && fail "used a run id that isn't a number"
echo "pre-push by hand: the run list decides"
hook_skip "" "" 1 || fail "pre-push didn't trust the run list"
hook_skip "" "" 0 && fail "skipped with no green run"

# The lane loop's routing (scripts/lane-next.py), on hand-made land-status JSON and lane ledgers.
lanes=$tmp/lanes
mkdir -p "$lanes"
status_base='{"ok": true, "failures": [], "resolved": [], "interrupted": [], "running": [], "not_landed": [],
  "main": {"state": "green", "failing_tests": []}, "flaky": []}'
# persona=quinn routes ...: lane-next as run for Quinn's practice harness.
persona=
# The open Dependabot PRs lane-next sees instead of asking gh; prs_file="" makes it ask (the stub).
prs_file=$tmp/prs.json
echo '[]' >"$prs_file"
# prs "number|headRefName|createdAt[|headRefOid]"...: those PRs, the oid "a" * 40 unless given
prs() {
  python3 -c '
import json, sys
out = []
for a in sys.argv[2:]:
    n, head, created, *oid = a.split("|")
    out.append({"number": int(n), "title": f"Bump {n}", "headRefName": head, "createdAt": created,
                "headRefOid": oid[0] if oid else "a" * 40, "url": f"https://gh.invalid/pull/{n}"})
json.dump(out, open(sys.argv[1], "w"))
' "$prs_file" "$@"
}
# routes <status overrides> <lane or -> <action> [python check on d, i=d["inputs"]]
routes() {
  python3 -c 'import json, sys; b = json.loads(sys.argv[1]); b.update(json.loads(sys.argv[2])); print(json.dumps(b))' \
    "$status_base" "$1" >"$tmp/status.json"
  "$src/scripts/lane-next.py" --status "$tmp/status.json" --lanes "$lanes" ${prs_file:+--prs "$prs_file"} ${persona:+--persona "$persona"} --now "$now" \
    >"$tmp/out" 2>"$tmp/route.err" || fail "lane-next exited $?: $(cat "$tmp/route.err")"
  python3 -c '
import json, sys
d = json.load(open(sys.argv[1])); i = d["inputs"]
want = (None if sys.argv[2] == "-" else sys.argv[2], sys.argv[3])
assert (d["lane"], d["action"]) == want, (d["lane"], d["action"], d["why"])
exec(sys.argv[4])
' "$tmp/out" "$2" "$3" "${4:-pass}" || fail "lane-next: expected $2 $3"
}
# S and C self-pick whenever they have no queue item, so unless a test says otherwise their last
# self-pick found nothing a moment ago and they wait out the backoff.
now=2026-11-21T12:00:00Z
quiet='{"ts": "2026-11-21T00:30:00Z", "action": "new", "item": null, "pick": true, "outcome": "no_item", "land": null}'
raw_ledger() {
  local lane=$1
  shift
  printf '%s\n' "$@" >"$lanes/$lane.jsonl"
}
ledger() {
  case $1 in
    sources | scoring) raw_ledger "$1" "$quiet" "${@:2}" ;;
    *) raw_ledger "$@" ;;
  esac
}
reset_lanes() {
  rm -f "$lanes"/*
  ledger sources
  ledger scoring
}
reset_lanes
fail_on() { # fail_on <branch> <reason> <test> <label> [extra json]: one land failure
  python3 -c '
import json, sys
f = {"branch": sys.argv[1], "sha": "abc", "state": "failed", "reason": sys.argv[2], "worktree": "/wt",
     "failed_tests": [sys.argv[3]] if sys.argv[3] else [], "log": sys.argv[5],
     "attribution": [{"test": sys.argv[3], "label": sys.argv[4]}] if sys.argv[3] else [],
     "commits": [{"sha": "abc", "subject": "Fix it"}], "fix": None, "abandoned": False}
f.update(json.loads(sys.argv[6]))
print(json.dumps({"failures": [f]}))
' "$1" "$2" "$3" "$4" "$tmp/land.log" "${5:-{\}}"
}
printf 'line %s\n' $(seq 1 60) >"$tmp/land.log"

echo "lane-next: nothing anywhere: lane A gets new work"
routes '{}' access new 'assert i["item"] is None and "pick" not in i and "direct" not in i, i'

echo "lane-next: round-robin goes to the lane that waited longest, S and C's queue items even in a self-pick backoff"
ledger access '{"ts": "2026-11-21T01:00:00Z", "action": "new", "land": null}'
printf -- '- [x] done already\n- Adzuna for Quinn\n' >"$lanes/sources-queue.md"
routes '{}' sources new 'assert i["item"] == "Adzuna for Quinn", i'
ledger sources '{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "Adzuna for Quinn", "land": null}'
routes '{}' access new
echo "lane-next: a queue item a cycle already took isn't handed out again"
ledger access '{"ts": "2026-11-21T03:00:00Z", "action": "new", "land": null}'
routes '{}' access new
printf -- '- Adzuna for Quinn\n- Greenhouse boards\n' >"$lanes/sources-queue.md"
routes '{}' sources new 'assert i["item"] == "Greenhouse boards", i'
reset_lanes

echo "lane-next: S and C self-pick when their queue is empty, round-robin with lane A"
rm "$lanes/sources.jsonl" "$lanes/scoring.jsonl"
ledger access '{"ts": "2026-11-21T01:00:00Z", "action": "new", "land": null}'
routes '{}' sources new 'assert i == {"item": None, "pick": True, "picked_before": []} and "self-pick" in d["why"], d'
raw_ledger sources '{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "adzuna linking", "pick": true, "land": null}'
routes '{}' scoring new 'assert i["pick"] is True and i["item"] is None, i'
echo "lane-next: a queue item goes before the self-pick"
printf -- '- Greenhouse boards\n' >"$lanes/sources-queue.md"
raw_ledger scoring '{"ts": "2026-11-21T03:00:00Z", "action": "new", "item": "remote band", "pick": true, "land": null}'
routes '{}' access new
ledger access '{"ts": "2026-11-21T04:00:00Z", "action": "new", "land": null}'
routes '{}' sources new 'assert i == {"item": "Greenhouse boards"}, i'
rm "$lanes/sources-queue.md"
echo "lane-next: a self-pick names the lane's earlier self-picks since its resume"
raw_ledger sources '{"ts": "2026-11-21T00:10:00Z", "action": "new", "item": "old pick", "pick": true, "land": null}' \
  '{"ts": "2026-11-21T00:20:00Z", "action": "resume"}' \
  '{"ts": "2026-11-21T00:30:00Z", "action": "new", "item": "adzuna linking", "pick": true, "land": null}' \
  '{"ts": "2026-11-21T00:40:00Z", "action": "new", "item": "a queue item", "land": null}' \
  '{"ts": "2026-11-21T00:50:00Z", "action": "new", "item": null, "pick": true, "outcome": "fix_failed", "land": null}' \
  '{"ts": "2026-11-21T01:00:00Z", "action": "new", "item": "jooble polling", "pick": true, "land": null}'
routes '{}' sources new 'assert i["picked_before"] == ["adzuna linking", "jooble polling"], i'
echo "lane-next: a self-pick that found nothing backs off for 12 hours; queue items still run"
raw_ledger sources '{"ts": "2026-11-21T00:01:00Z", "action": "new", "item": null, "pick": true, "outcome": "fix_failed", "land": null}'
routes '{}' sources new 'assert i["pick"] is True, i'
for outcome in needs_ratings nothing_fixable no_item decision; do
  raw_ledger sources '{"ts": "2026-11-21T00:01:00Z", "action": "new", "item": null, "pick": true, "outcome": "'$outcome'", "land": null}'
  routes '{}' scoring new
done
raw_ledger scoring '{"ts": "2026-11-21T00:05:00Z", "action": "new", "item": null, "pick": true, "outcome": "needs_ratings", "land": null}'
routes '{}' access new
now=2026-11-21T12:01:00Z routes '{}' sources new 'assert i["pick"] is True, i'
printf -- '- Rank Columbus first\n' >"$lanes/scoring-queue.md"
routes '{}' scoring new 'assert i == {"item": "Rank Columbus first"}, i'
reset_lanes

echo "lane-next: lane A's [direct] queue item is built as asked, not as a cluster focus"
printf -- '- [x] [direct] done already\n- [direct] Show the stop reason on the card\n- workday | x | y\n' >"$lanes/access-queue.md"
routes '{}' access new 'assert i == {"item": "[direct] Show the stop reason on the card", "direct": True}, i'
ledger access '{"ts": "1", "action": "new", "item": "[direct] Show the stop reason on the card", "land": null}'
routes '{}' access new 'assert i == {"item": "workday | x | y"}, i'
reset_lanes

echo "lane-next: --persona quinn puts Quinn's harness on lane A's own pick and plain items, not on a [direct] item"
persona=quinn routes '{}' access new 'assert i == {"item": None, "persona": "quinn"}, i'
routes '{}' access new 'assert "persona" not in i, i'
printf -- '- [direct] Show the stop reason on the card\n- workday | x | y\n' >"$lanes/access-queue.md"
persona=quinn routes '{}' access new 'assert i == {"item": "[direct] Show the stop reason on the card", "direct": True}, i'
ledger access '{"ts": "1", "action": "new", "item": "[direct] Show the stop reason on the card", "land": null}'
persona=quinn routes '{}' access new 'assert i == {"item": "workday | x | y", "persona": "quinn"}, i'
reset_lanes
echo "lane-next: --persona quinn leaves other lanes' new work alone"
ledger access '{"ts": "2026-11-21T01:00:00Z", "action": "new", "land": null}'
printf -- '- Greenhouse boards\n' >"$lanes/sources-queue.md"
persona=quinn routes '{}' sources new 'assert i == {"item": "Greenhouse boards"}, i'
reset_lanes
echo "lane-next: a --persona other than quinn is refused"
rc=0
"$src/scripts/lane-next.py" --status "$tmp/status.json" --lanes "$lanes" --prs "$prs_file" --persona maddox 2>"$tmp/err" >/dev/null || rc=$?
[[ $rc == 2 ]] || fail "--persona maddox exited $rc, not 2"
grep -q -- "--persona quinn" "$tmp/err" || fail "usage doesn't name --persona"

echo "lane-next: only the three lanes and lanes with a ledger are the loop's"
routes '{"not_landed": [{"branch": "lane/fix-workday", "worktree": "/wt/f", "ahead": 1, "subjects": ["wip"]}]}' access new
routes "$(fail_on lane/drill tests tests/test_d.py::t 'new in abc')" access new
ledger drill '{"ts": "1", "action": "new", "land": "started"}'
routes "$(fail_on lane/drill tests tests/test_d.py::t 'new in abc')" drill fix-failure
reset_lanes

echo "lane-next: main red goes to the lane owning the failing tests, with --fix"
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_parsers.py::test_x"], "run_url": "u"}}' \
  sources fix-main 'assert i["land_args"][0] == "--fix" and i["failure"] == "main:tests/ingest/test_parsers.py::test_x"'
routes '{"main": {"state": "red", "failing_tests": ["src/page/fill.test.ts > ticks"]}}' access fix-main
echo "lane-next: main red on tests nobody owns goes to the last lander"
ledger scoring '{"ts": "2026-11-21T03:00:00Z", "action": "new", "land": "started"}'
ledger access '{"ts": "2026-11-21T02:00:00Z", "action": "new", "land": "started"}'
routes '{"main": {"state": "red", "failing_tests": ["tests/test_config.py::test_y"]}}' scoring fix-main
echo "lane-next: main red beats a lane's own failure, and its fix landing means wait"
routes "$(python3 -c 'import json, sys; d = json.loads(sys.argv[1]); d["main"] = {"state": "red", "failing_tests": ["tests/services/test_scoring.py::t"]}; print(json.dumps(d))' "$(fail_on lane/access tests tests/apply/test_x.py::t 'new in abc')")" \
  scoring fix-main
routes '{"main": {"state": "red", "failing_tests": []}, "running": [{"branch": "lane/access", "fix": "fixes main"}]}' access wait
echo "lane-next: fix-main starts from main, with the lane's unlanded commits and its failed fix land"
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"], "run_id": "7"},
  "not_landed": [{"branch": "lane/sources", "worktree": "/wt/s", "ahead": 1, "subjects": ["Half done"]}]}' sources fix-main \
  'assert i["start_from"] == "origin/main" and i["unlanded"] == ["Half done"] and i["last_fix"] is None and i["attempt"] == 1, i'
routes "$(python3 -c 'import json, sys; d = json.loads(sys.argv[1]); d["main"] = {"state": "red", "failing_tests": ["tests/apply/test_x.py::t"], "run_id": "7"}; print(json.dumps(d))' "$(fail_on lane/access tests tests/apply/test_x.py::t 'also failing on main (not this change)')")" \
  access fix-main 'assert i["last_fix"]["failed_tests"] == ["tests/apply/test_x.py::t"] and i["last_fix"]["log_tail"][-1] == "line 60", i'
echo "lane-next: a landed fix of main waits for main's next full run, not a second fix"
ledger sources '{"ts": "1", "action": "fix-main", "item": "main:tests/ingest/test_a.py::t", "land": "started", "main_run_id": "7"}'
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"], "run_id": "7"}}' sources wait
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"], "run_id": "8"}}' sources fix-main 'assert i["attempt"] == 2'
routes "$(python3 -c 'import json, sys; d = json.loads(sys.argv[1]); d["main"] = {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"], "run_id": "7"}; print(json.dumps(d))' "$(fail_on lane/sources tests tests/ingest/test_a.py::t 'new in abc')")" \
  sources fix-main
echo "lane-next: a fix of main that never got in is landed again, not waited on"
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"], "run_id": "7"},
  "interrupted": [{"branch": "lane/sources", "sha": "s1", "worktree": "/wt/s", "fix": "fixes main"}]}' sources fix-main
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"], "run_id": "7"},
  "not_landed": [{"branch": "lane/sources", "worktree": "/wt/s", "ahead": 1, "subjects": ["Fix main"]}]}' sources fix-main \
  'assert i["unlanded"] == ["Fix main"] and i["attempt"] == 2, i'
echo "lane-next: two failed fixes of main pause its lane; a paused owner leaves the loop idle"
ledger sources '{"ts": "1", "action": "fix-main", "item": "main:tests/ingest/test_a.py::t", "land": "started"}' \
  '{"ts": "2", "action": "fix-main", "item": "main:tests/ingest/test_a.py::t", "land": "started"}'
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"]}}' sources pause
ledger sources '{"ts": "3", "action": "pause"}'
routes '{"main": {"state": "red", "failing_tests": ["tests/ingest/test_a.py::t"]}}' - idle
reset_lanes

echo "lane-next: a lane's failed land gets fixed first, with its tests, log tail and commits"
routes "$(fail_on lane/scoring tests tests/services/test_scoring.py::t 'new in abc')" scoring fix-failure \
  'assert i["failed_tests"] == ["tests/services/test_scoring.py::t"] and i["commits"][0]["subject"] == "Fix it" and i["log_tail"][-1] == "line 60" and len(i["log_tail"]) == 40 and i["attempt"] == 1, i'
echo "lane-next: failures off lane branches aren't the loop's"
routes "$(fail_on main tests tests/apply/test_x.py::t 'new in abc')" access new
echo "lane-next: failing on main too, with main green again, or CI trouble: land again"
routes "$(fail_on lane/access tests tests/apply/test_x.py::t 'also failing on main (not this change)')" access reland
routes "$(fail_on lane/access runner-down '' '')" access reland 'assert i["worktree"] == "/wt" and i["log_tail"] == []'
routes "$(fail_on lane/access main-red '' '' '{"fix": "fixes main"}')" access reland 'assert i["land_args"] == ["--fix", "fixes main"], i'
echo "lane-next: two failed fixes of one failure pause the lane; a new failure starts the count again"
key=tests:tests/apply/test_x.py::t
ledger access "{\"ts\": \"1\", \"action\": \"fix-failure\", \"item\": \"$key\", \"land\": \"started\"}"
routes "$(fail_on lane/access tests tests/apply/test_x.py::t 'new in abc')" access fix-failure 'assert i["attempt"] == 2'
ledger access "{\"ts\": \"1\", \"action\": \"fix-failure\", \"item\": \"$key\", \"land\": \"started\"}" \
  "{\"ts\": \"2\", \"action\": \"fix-failure\", \"item\": \"$key\", \"land\": \"started\"}"
routes "$(fail_on lane/access tests tests/apply/test_x.py::t 'new in abc')" access pause 'assert i["failure"] == "'"$key"'"'
ledger access "{\"ts\": \"1\", \"action\": \"fix-failure\", \"item\": \"$key\", \"land\": \"started\"}" '{"ts": "2", "action": "wait"}' \
  "{\"ts\": \"3\", \"action\": \"fix-failure\", \"item\": \"$key\", \"land\": \"started\"}" '{"ts": "4", "action": "idle"}'
routes "$(fail_on lane/access tests tests/apply/test_x.py::t 'new in abc')" access pause
routes "$(fail_on lane/access tests tests/apply/test_y.py::t 'new in abc')" access fix-failure 'assert i["attempt"] == 1'
echo "lane-next: an abandoned failure goes to Maddox"
routes "$(fail_on lane/access tests tests/apply/test_y.py::t 'new in abc' '{"abandoned": true}')" access pause
reset_lanes

echo "lane-next: an interrupted land, or commits with no land, land again from their worktree"
routes '{"interrupted": [{"branch": "lane/sources", "sha": "s1", "worktree": "/wt/s", "fix": "fixes main"}]}' sources reland \
  'assert i["worktree"] == "/wt/s" and i["land_args"] == ["--fix", "fixes main"], i'
routes '{"not_landed": [{"branch": "lane/scoring", "worktree": "/wt/c", "ahead": 1, "subjects": ["Rank Columbus first"]}]}' scoring reland
echo "lane-next: a land in flight: other lanes go on, else wait"
routes '{"running": [{"branch": "lane/access", "sha": "s"}]}' access wait
printf -- '- a feed\n' >"$lanes/sources-queue.md"
routes '{"running": [{"branch": "lane/access", "sha": "s"}]}' sources new
ledger sources '{"ts": "1", "action": "pause"}'
routes '{"running": [{"branch": "lane/access", "sha": "s"}]}' access wait 'assert "access landing" in d["why"]'
reset_lanes

echo "lane-next: a land waiting for the push lock counts as landing, whatever land-status still says"
(exec -a land.sh sleep 60) &
lock_pid=$!
ledger access '{"ts": "1", "action": "new", "item": "Genpact", "land": "started", "recheck_ids": ["a1"], "land_pid": '"$lock_pid"'}'
routes '{}' access wait
routes "$(fail_on lane/access tests tests/apply/test_x.py::t 'new in abc')" access wait
routes '{"not_landed": [{"branch": "lane/access", "worktree": "/wt", "ahead": 1, "subjects": ["Fix it"]}]}' access wait
printf -- '- a feed\n' >"$lanes/sources-queue.md"
routes '{}' sources new
kill "$lock_pid"
wait "$lock_pid" 2>/dev/null || true
routes '{}' access recheck
echo "lane-next: a live pid that isn't land.sh is no land"
sleep 60 &
other_pid=$!
ledger access '{"ts": "1", "action": "new", "land": "started", "recheck_ids": ["a1"], "land_pid": '"$other_pid"'}'
routes '{}' access recheck
kill "$other_pid"
wait "$other_pid" 2>/dev/null || true
reset_lanes

echo "lane-next: once a change lands its apps are rechecked before new work"
ledger access '{"ts": "1", "action": "new", "item": "Genpact", "land": "started", "recheck_ids": ["a1"]}' \
  '{"ts": "2", "action": "fix-failure", "item": "tests:x", "land": "started", "recheck_ids": ["a2", "a1"]}'
routes '{}' access recheck 'assert i["recheck_ids"] == ["a1", "a2"] and i["command"].endswith("--n 0 --recheck a1 --recheck a2"), i'
routes '{"running": [{"branch": "lane/access", "sha": "s"}]}' access wait
ledger access '{"ts": "1", "action": "new", "land": "started", "recheck_ids": ["a1"]}' '{"ts": "2", "action": "recheck", "land": null}'
routes '{}' access new
echo "lane-next: Quinn's landed change is rechecked on his harness; Maddox's recheck doesn't settle it"
quinn_new='{"ts": "1", "action": "new", "item": "workday | a | b", "land": "started", "recheck_ids": ["a1"], "persona": "quinn"}'
ledger access "$quinn_new"
routes '{}' access recheck 'assert i["persona"] == "quinn" and i["recheck_ids"] == ["a1"] and i["command"] == "scripts/practice.sh --remote --persona quinn run --n 0 --recheck a1" and i["targets"] == [{"item": "workday | a | b", "recheck_ids": ["a1"]}], i'
ledger access "$quinn_new" '{"ts": "2", "action": "recheck", "land": null}'
routes '{}' access recheck 'assert i["persona"] == "quinn" and i["recheck_ids"] == ["a1"], i'
echo "lane-next: Quinn's recheck settles his, and Maddox's pending one still comes out, first"
maddox_new='{"ts": "0", "action": "new", "item": "workday | c | d", "land": "started", "recheck_ids": ["a2"]}'
ledger access "$maddox_new" "$quinn_new"
routes '{}' access recheck 'assert "persona" not in i and i["recheck_ids"] == ["a2"], i'
ledger access "$maddox_new" "$quinn_new" '{"ts": "2", "action": "recheck", "land": null, "persona": "quinn"}'
routes '{}' access recheck 'assert "persona" not in i and i["recheck_ids"] == ["a2"] and i["command"] == "scripts/practice.sh --remote run --n 0 --recheck a2", i'
ledger access "$maddox_new" "$quinn_new" '{"ts": "2", "action": "recheck", "land": null, "persona": "quinn"}' '{"ts": "3", "action": "recheck", "land": null}'
routes '{}' access new
echo "lane-next: a reland or fix-failure after Quinn's new work lands it for his recheck"
ledger access '{"ts": "1", "action": "new", "item": "workday | a | b", "land": null, "sha": "m1", "recheck_ids": ["a1"], "persona": "quinn"}' \
  '{"ts": "2", "action": "reland", "item": "k", "land": "started", "sha": "m1"}'
routes '{}' access recheck 'assert i["persona"] == "quinn" and i["command"] == "scripts/practice.sh --remote --persona quinn run --n 0 --recheck a1" and i["shas"] == ["m1", "m1"], i'
ledger access '{"ts": "1", "action": "new", "item": "workday | a | b", "land": "started", "sha": "m1", "recheck_ids": ["a1"], "persona": "quinn"}' \
  '{"ts": "2", "action": "fix-failure", "item": "tests:x", "land": "started", "sha": "f1"}'
routes '{}' access recheck 'assert i["persona"] == "quinn" and i["shas"] == ["m1", "f1"], i'
ledger access '{"ts": "1", "action": "new", "item": "workday | a | b", "land": "started", "sha": "m1", "recheck_ids": ["a1"], "persona": "quinn"}' \
  '{"ts": "2", "action": "fix-failure", "item": "tests:x", "land": "started", "sha": "f1"}' '{"ts": "3", "action": "recheck", "land": null, "persona": "quinn"}'
routes '{}' access new
echo "lane-next: Quinn's recheck with no apps to rerun has no command"
ledger access '{"ts": "1", "action": "new", "item": "workday | a | b", "land": "started", "sha": "m1", "persona": "quinn"}'
routes '{}' access recheck 'assert i["persona"] == "quinn" and i["command"] is None and i["recheck_ids"] == [], i'
echo "lane-next: a recheck names the stops the landed new work went after"
ledger access '{"ts": "1", "action": "new", "item": "workday | a | b", "land": "started", "recheck_ids": ["a1"]}' \
  '{"ts": "2", "action": "new", "item": "workday | c | d", "land": null, "recheck_ids": ["a3"]}' \
  '{"ts": "3", "action": "fix-failure", "item": "tests:x", "land": "started", "recheck_ids": ["a2"]}'
routes '{}' access recheck 'assert i["targets"] == [{"item": "workday | a | b", "recheck_ids": ["a1"]}], i'
echo "lane-next: lane A's recheck ignores a not_before"
ledger access '{"ts": "1", "action": "new", "item": "workday | a | b", "land": "started", "recheck_ids": ["a1"], "targets": [{"metric": "m", "before": 1, "not_before": "2026-12-01T00:00:00Z"}]}'
routes '{}' access recheck 'assert i["targets"] == [{"item": "workday | a | b", "recheck_ids": ["a1"]}] and i["command"], i'
reset_lanes
echo "lane-next: S and C rechecks read their targets again, an S one once its week is up"
s_target='{"metric": "sources-report", "before": 41, "source": "adzuna", "pool": "user", "not_before": "2026-11-28T03:00:00Z", "sha": "s1"}'
ledger access '{"ts": "2026-11-21T03:00:00Z", "action": "new", "land": null}'
ledger sources '{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "adzuna", "pick": true, "land": "started", "sha": "s1", "targets": ['"$s_target"']}'
printf -- '- Greenhouse boards\n' >"$lanes/sources-queue.md"
routes '{}' sources new 'assert i == {"item": "Greenhouse boards"}, i'
# A week on, C's backoff from the quiet line is long over; this one lasts the rest of the block.
late_quiet='{"ts": "2026-11-29T20:00:00Z", "action": "new", "item": null, "pick": true, "outcome": "no_item", "land": null}'
raw_ledger scoring "$late_quiet"
now=2026-11-28T02:59:00Z routes '{}' sources new
now=2026-11-28T03:00:00Z routes '{}' sources recheck 'assert i["targets"] == ['"$s_target"'] and i["command"] is None, i'
ledger scoring '{"ts": "2026-11-21T02:30:00Z", "action": "new", "item": null, "pick": true, "land": "started", "sha": "c1", "targets": [{"metric": "ratings-eval", "before": 0.867, "sha": "c1"}]}'
routes '{}' scoring recheck 'assert i["targets"] == [{"metric": "ratings-eval", "before": 0.867, "sha": "c1"}] and i["command"] is None, i'
echo "lane-next: an S recheck reads the targets that are due, each once"
j_target='{"metric": "sources-report", "before": 3, "source": "jooble", "pool": "user", "not_before": "2026-11-29T02:00:00Z", "sha": "s2"}'
s_line='{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "adzuna", "pick": true, "land": "started", "sha": "s1", "targets": ['"$s_target"']}'
j_line='{"ts": "2026-11-22T02:00:00Z", "action": "new", "item": "jooble", "pick": true, "land": "started", "sha": "s2", "targets": ['"$j_target"']}'
raw_ledger scoring "$late_quiet"
ledger access '{"ts": "2026-12-01T00:00:00Z", "action": "new", "land": null}'
ledger sources "$s_line" "$j_line"
now=2026-11-28T02:00:00Z routes '{}' sources new
now=2026-11-28T12:00:00Z routes '{}' sources recheck 'assert i["targets"] == ['"$s_target"'], i'
s_read=$(python3 -c 'import json, sys; t = json.loads(sys.argv[1]); t["after"] = 44; print(json.dumps(t))' "$s_target")
ledger sources "$s_line" "$j_line" '{"ts": "2026-11-28T12:05:00Z", "action": "recheck", "land": null, "targets": ['"$s_read"']}'
now=2026-11-28T13:00:00Z routes '{}' sources new
now=2026-11-29T02:00:00Z routes '{}' sources recheck 'assert i["targets"] == ['"$j_target"'], i'
ledger sources "$s_line" "$j_line" '{"ts": "2026-11-28T12:05:00Z", "action": "recheck", "land": null, "targets": ['"$s_read"']}' \
  '{"ts": "2026-11-29T02:05:00Z", "action": "recheck", "land": null, "targets": ['"$j_target"']}'
now=2026-11-30T00:00:00Z routes '{}' sources new
echo "lane-next: a target with no readable not_before is due at once"
ledger sources '{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "adzuna", "land": "started", "sha": "s4", "targets": [{"metric": "sources-report", "before": 1, "not_before": "next week", "sha": "s4"}, {"metric": "sources-report", "before": 2, "source": "x", "sha": "s4"}]}'
routes '{}' sources recheck 'assert [t["before"] for t in i["targets"]] == [1, 2], i'
echo "lane-next: the targets of a change that never started landing are never read"
ledger sources '{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "adzuna", "land": null, "outcome": "land_refused", "sha": "s5", "targets": [{"metric": "sources-report", "before": 1, "sha": "s5"}]}'
routes '{}' sources new
ledger sources '{"ts": "2026-11-21T01:00:00Z", "action": "new", "item": "adzuna", "land": null, "outcome": "land_refused", "sha": "s5", "targets": [{"metric": "sources-report", "before": 1, "sha": "s5"}]}' \
  '{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "jooble", "land": "started", "sha": "s6", "targets": [{"metric": "sources-report", "before": 2, "sha": "s6"}]}'
routes '{}' sources recheck 'assert [t["sha"] for t in i["targets"]] == ["s6"], i'
reset_lanes
echo "lane-next: an S/C queue item that landed with no numbers to read gets no recheck"
ledger scoring '{"ts": "2026-11-21T02:00:00Z", "action": "new", "item": "onboarding", "land": "started", "sha": "c9"}'
routes '{}' access new
reset_lanes
echo "lane-next: a self-pick that changed nothing needs no recheck when a fix lands after it"
ledger scoring '{"ts": "2026-11-21T02:00:00Z", "action": "fix-main", "item": "main:x", "land": "started", "main_run_id": "7"}'
routes '{}' access new
echo "lane-next: new work committed but landed by a reland is rechecked"
ledger access '{"ts": "1", "action": "new", "item": "workday | a | b", "land": null, "sha": "a1"}' '{"ts": "2", "action": "reland", "item": "k", "land": "started"}'
routes '{}' access recheck
reset_lanes
echo "lane-next: a landed flake fix alone needs no recheck"
ledger access '{"ts": "1", "action": "flake", "item": "t", "count": 2, "land": "started"}'
routes '{}' access new
reset_lanes

echo "lane-next: a flaky test is a tests-only cycle for its lane, once per new flake"
routes '{"flaky": [{"test": "tests/services/test_title_triage.py::t", "count": 2}]}' scoring flake 'assert i["count"] == 2'
ledger scoring '{"ts": "1", "action": "flake", "item": "tests/services/test_title_triage.py::t", "count": 2, "land": "started"}'
routes '{"flaky": [{"test": "tests/services/test_title_triage.py::t", "count": 2}]}' access new
routes '{"flaky": [{"test": "tests/services/test_title_triage.py::t", "count": 3}]}' scoring flake
echo "lane-next: a flake is fixed once, by time, whichever lane fixed it"
ledger scoring '{"ts": "2026-11-21T05:00:00Z", "action": "flake", "item": "tests/test_config.py::t", "land": "started"}'
ledger access '{"ts": "2026-11-21T06:00:00Z", "action": "new", "land": "started"}' '{"ts": "2026-11-21T07:00:00Z", "action": "recheck"}'
routes '{"flaky": [{"test": "tests/test_config.py::t", "count": 2, "last": "2026-11-21T04:00:00Z"}]}' access new
routes '{"flaky": [{"test": "tests/test_config.py::t", "count": 2, "last": "2026-11-21T08:00:00Z"}]}' access flake
echo "lane-next: playwright and lint ids have owners too"
routes '{"flaky": [{"test": "extension/e2e/fill.spec.ts:12 › ticks", "count": 2}]}' access flake
routes '{"flaky": [{"test": "backend/src/teky/services/scoring.py:40", "count": 2}]}' scoring flake
reset_lanes

echo "lane-next: a metric flat for two cycles pauses the lane, until it is resumed"
ledger access '{"ts": "1", "action": "recheck", "metric_before": 0.1, "metric_after": 0.2}' \
  '{"ts": "2", "action": "recheck", "metric_before": 0.2, "metric_after": 0.2}' \
  '{"ts": "3", "action": "recheck", "metric_before": 0.2, "metric_after": 0.1}'
routes '{}' access pause
ledger access '{"ts": "3", "action": "recheck", "metric_before": 0.2, "metric_after": 0.1}' '{"ts": "4", "action": "pause"}'
routes '{}' - idle
routes "$(fail_on lane/access tests tests/apply/test_x.py::t 'new in abc')" - idle
ledger access '{"ts": "3", "action": "recheck", "metric_before": 0.2, "metric_after": 0.1}' '{"ts": "4", "action": "pause"}' '{"ts": "5", "action": "resume"}'
routes '{}' access new
reset_lanes

auto=dependabot/uv/backend/minor-and-patch-cad336ca35
auto2=dependabot/github_actions/minor-and-patch-0f1e2d
major=dependabot/npm_and_yarn/extension/eslint-10.15.0
docker=dependabot/docker/backend/minor-and-patch-python
a12=aaaaaaaaaaaa
echo "lane-next: an open grouped minor/patch Dependabot PR is the deps lane's, landed from its worktree"
ledger access '{"ts": "2026-11-21T01:00:00Z", "action": "new", "land": null}'
prs "3|$auto|2026-11-20T00:00:00Z"
routes '{}' deps dependabot 'assert i["pr"] == 3 and i["item"] == "#3@'$a12'" and i["head"] == "'$auto'" and i["head_oid"] == "a" * 40 and i["title"] == "Bump 3" and i["url"].endswith("/3") and i["worktree"] == ".claude/worktrees/deps" and i["branch"] == "lane/deps", i'
echo "lane-next: the oldest eligible PR goes first, and deps round-robins with the other lanes"
prs "5|$auto|2026-11-21T00:00:00Z" "3|$auto2|2026-11-20T00:00:00Z"
routes '{}' deps dependabot 'assert i["pr"] == 3, i'
ledger deps '{"ts": "2026-11-21T02:00:00Z", "action": "dependabot", "item": "#3@'$a12'", "land": null, "outcome": "conflict"}'
routes '{}' access new
ledger access '{"ts": "2026-11-21T03:00:00Z", "action": "new", "land": null}'
routes '{}' deps dependabot 'assert i["pr"] == 5, i'
echo "lane-next: a PR a cycle took isn't handed out again, until Dependabot pushes it anew"
prs "3|$auto2|2026-11-20T00:00:00Z"
routes '{}' access new
prs "3|$auto2|2026-11-20T00:00:00Z|bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
routes '{}' deps dependabot 'assert i["item"] == "#3@bbbbbbbbbbbb", i'
reset_lanes

echo "lane-next: majors and runtime bumps need Maddox's OK, all asked at once, once"
ledger access '{"ts": "2026-11-21T01:00:00Z", "action": "new", "land": null}'
prs "1|$major|2026-11-19T00:00:00Z" "2|$docker|2026-11-19T01:00:00Z" "3|$auto|2026-11-20T00:00:00Z"
routes '{}' deps ask 'assert [p["pr"] for p in i["prs"]] == [1, 2] and i["prs"][0]["item"] == "#1@'$a12'" and i["prs"][1]["head"] == "'$docker'" and "url" in i["prs"][0] and "title" in i["prs"][0], i'
ledger deps '{"ts": "2026-11-21T00:00:00Z", "action": "ask", "item": "#1@'$a12'"}' '{"ts": "2026-11-21T00:00:00Z", "action": "ask", "item": "#2@'$a12'"}'
routes '{}' deps dependabot 'assert i["pr"] == 3, i'
prs "1|$major|2026-11-19T00:00:00Z" "2|$docker|2026-11-19T01:00:00Z"
routes '{}' access new
echo "lane-next: a major in deps-queue.md is approved"
printf -- '- [x] #1\n- #2\n' >"$lanes/deps-queue.md"
routes '{}' deps dependabot 'assert i["pr"] == 2, i'
echo "lane-next: a major Dependabot pushes again isn't asked again"
prs "1|$major|2026-11-19T00:00:00Z|cccccccccccccccccccccccccccccccccccccccc"
rm "$lanes/deps-queue.md"
routes '{}' access new
reset_lanes

echo "lane-next: a deps land that went in closes its PR, once"
ledger access '{"ts": "2026-11-21T03:00:00Z", "action": "new", "land": null}'
prs "3|$auto|2026-11-20T00:00:00Z"
ledger deps '{"ts": "2026-11-21T02:00:00Z", "action": "dependabot", "item": "#3@'$a12'", "land": "started", "sha": "s"}'
routes '{}' deps close-pr 'assert i["pr"] == 3 and i["item"] == "#3@'$a12'" and i["title"] == "Bump 3", i'
routes '{"running": [{"branch": "lane/deps", "sha": "s"}]}' access new
routes "$(fail_on lane/deps tests tests/test_x.py::t 'new in abc')" deps pause
prs
routes '{}' access new
prs "3|$auto|2026-11-20T00:00:00Z"
ledger deps '{"ts": "2026-11-21T02:00:00Z", "action": "dependabot", "item": "#3@'$a12'", "land": "started", "sha": "s"}' \
  '{"ts": "2026-11-21T02:30:00Z", "action": "close-pr", "item": "#3@'$a12'"}'
routes '{}' access new
echo "lane-next: a PR pushed again after its land isn't closed under the old item, but landed anew"
ledger deps '{"ts": "2026-11-21T02:00:00Z", "action": "dependabot", "item": "#3@'$a12'", "land": "started", "sha": "s"}'
prs "3|$auto|2026-11-20T00:00:00Z|bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
ledger access '{"ts": "2026-11-21T03:00:00Z", "action": "new", "land": null}'
routes '{}' deps dependabot 'assert i["item"] == "#3@bbbbbbbbbbbb", i'
echo "lane-next: a deps PR that went in through a reland is closed too"
prs "3|$auto|2026-11-20T00:00:00Z"
ledger deps '{"ts": "2026-11-21T02:00:00Z", "action": "dependabot", "item": "#3@'$a12'", "land": "started", "sha": "s"}' \
  '{"ts": "2026-11-21T02:20:00Z", "action": "reland", "item": "runner-down:", "land": "started", "sha": "s"}'
routes '{}' deps close-pr 'assert i["item"] == "#3@'$a12'", i'
ledger deps '{"ts": "2026-11-21T02:00:00Z", "action": "dependabot", "item": "#3@'$a12'", "land": "started", "sha": "s"}' \
  '{"ts": "2026-11-21T02:20:00Z", "action": "reland", "item": "runner-down:", "land": "started", "sha": "s"}' \
  '{"ts": "2026-11-21T02:40:00Z", "action": "close-pr", "item": "#3@'$a12'", "outcome": "close_failed"}'
routes '{}' access new
reset_lanes

echo "lane-next: a deps land failing on its change goes to Maddox, CI trouble lands again"
routes "$(fail_on lane/deps tests tests/test_x.py::t 'new in abc')" deps pause 'assert "Dependabot" in d["why"], d'
routes "$(fail_on lane/deps runner-down '' '')" deps reland
routes "$(fail_on lane/deps tests tests/test_x.py::t 'also failing on main (not this change)')" deps reland
echo "lane-next: main red and flakes never fall to deps as the last lander"
ledger deps '{"ts": "2026-11-21T03:00:00Z", "action": "dependabot", "item": "#3@'$a12'", "land": "started"}'
ledger access '{"ts": "2026-11-21T02:00:00Z", "action": "new", "land": "started"}' '{"ts": "2026-11-21T02:10:00Z", "action": "recheck"}'
routes '{"main": {"state": "red", "failing_tests": ["tests/test_config.py::test_y"]}}' access fix-main
routes '{"flaky": [{"test": "tests/test_config.py::t", "count": 2}]}' access flake
prs
reset_lanes

echo "lane-next: when gh can't list the PRs there are none, and routing goes on"
echo 'not json' >"$prs_file"
routes '{}' access new
grep -q "lane-next:" "$tmp/route.err" || fail "no word about the PR list: $(cat "$tmp/route.err")"
: >"$STUB_LOG"
prs_file="" routes '{}' access new
grep -q "^gh pr list --author app/dependabot --state open" "$STUB_LOG" || fail "didn't ask gh: $(cat "$STUB_LOG")"
grep -q "lane-next:" "$tmp/route.err" || fail "no word about gh's answer"
prs
reset_lanes

# The lane loop's ledger writer (scripts/lane-ledger.py): what each cycle leaves for lane-next.
ll() { TEKY_LANE_GRACE_S=0.5 "$src/scripts/lane-ledger.py" --lanes "$lanes" "$@"; }
last_line() { tail -n 1 "$lanes/$1.jsonl"; }
echo "lane-ledger: a cycle's line gets its ts and is what lane-next reads"
ll append access '{"action": "new", "item": "workday | x | y", "land": null, "tokens": 120, "agents": 3}' || fail "append"
last_line access | python3 -c '
import json, re, sys
d = json.loads(sys.stdin.read())
assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", d["ts"]), d
assert d["item"] == "workday | x | y" and d["tokens"] == 120, d' || fail "append line"
ll append access '{"action": "pause", "why": "two fixes failed"}'
routes '{}' - idle
reset_lanes
ll append scoring '{"action": "new", "item": "[pick] scoring band high", "pick": true, "targets": [{"metric": "ratings-eval", "before": 0.867, "sha": "abc1234"}]}' || fail "self-pick line"
last_line scoring | python3 -c '
import json, sys
d = json.loads(sys.stdin.read())
assert d["pick"] is True and d["targets"][0]["before"] == 0.867, d' || fail "self-pick line keys"
reset_lanes
echo "lane-ledger: bad lines are refused, nothing written"
ll append access '{"action": "new", "itme": "typo"}' 2>"$tmp/err" && fail "unknown key taken"
grep -q "unknown keys: itme" "$tmp/err" || fail "unknown key message"
ll append access '{"action": "wait"}' 2>/dev/null && fail "wait is no cycle"
ll append access '{"action": "fix-main", "item": "main:t"}' 2>"$tmp/err" && fail "fix-main without run id"
grep -q main_run_id "$tmp/err" || fail "fix-main message"
ll append access '{"action": "new", "recheck_ids": "a1"}' 2>/dev/null && fail "recheck_ids not a list"
ll append access '{"action": "new", "recheck_ids": ["a1; rm -rf x"]}' 2>/dev/null && fail "recheck id that isn't a UUID"
ll append access '{"action": "new", "persona": "maddox"}' 2>"$tmp/err" && fail "persona maddox taken"
grep -q persona "$tmp/err" || fail "persona message"
ll append access '{"action": "new", "persona": 1}' 2>/dev/null && fail "persona 1 taken"
ll append access '{"action": "fix-main", "item": "main:t", "main_run_id": 77, "land": null}' || fail "a fix-main line that didn't land"
sed -i '$d' "$lanes/access.jsonl"
ll append access '{"action": "new", "persona": "quinn", "land": null}' || fail "persona quinn refused"
sed -i '$d' "$lanes/access.jsonl"
ll append ../x '{"action": "new"}' 2>/dev/null && fail "lane name with a slash"
ll append access '[1]' 2>/dev/null && fail "not an object"
ll append access '{"action": "new", "land": "started", "land_pid": 1}' || fail "append keeps what it's given"
ll land access /nowhere "$tmp/l.log" '{"action": "new", "land_pid": 5}' 2>/dev/null && fail "land took a land_pid"
[[ $(wc -l <"$lanes/access.jsonl") == 1 ]] || fail "refused lines were written"
reset_lanes

echo "lane-ledger: the deps lane's lines"
for a in dependabot ask close-pr; do
  ll append deps '{"action": "'$a'", "item": "#3@aaaaaaaaaaaa", "land": null}' || fail "$a refused"
done
reset_lanes

echo "lane-ledger: land starts land.sh detached from the lane's worktree and records its pid"
wt=$tmp/wt-access
git init -q -b lane/access "$wt"
mkdir -p "$wt/scripts"
cat >"$wt/scripts/land.sh" <<'STUB'
#!/usr/bin/env bash
echo "stub land in $PWD with: $*"
[[ ${STUB_LAND_EXIT:-} ]] && exit "$STUB_LAND_EXIT"
for _ in $(seq 600); do sleep 0.1; done
STUB
chmod +x "$wt/scripts/land.sh"
app=ff38d38a-2586-4fa1-88d6-a78af67e18ea
pid=$(ll land access "$wt" "$tmp/land-a.log" '{"action": "new", "item": "Genpact", "recheck_ids": ["'"$app"'"], "sha": "abc"}') || fail "land exited $?"
kill -0 "$pid" 2>/dev/null || fail "land.sh isn't running"
last_line access | python3 -c '
import json, sys
d = json.loads(sys.stdin.read()); pid = int(sys.argv[1])
assert d["land"] == "started" and d["land_pid"] == pid and d["land_log"] == sys.argv[2], d
assert d["recheck_ids"] == [sys.argv[3]] and d["sha"] == "abc", d' "$pid" "$tmp/land-a.log" "$app" || fail "land line"
grep -q "stub land in $wt with: \$" "$tmp/land-a.log" || fail "land.sh ran elsewhere or with args: $(cat "$tmp/land-a.log")"
routes '{}' access wait
kill "$pid"
wait "$pid" 2>/dev/null || true
routes '{}' access recheck 'assert i["recheck_ids"] == ["'"$app"'"], i'
reset_lanes
echo "lane-ledger: a fix-main land passes --fix and keeps main's run id"
pid=$(ll land access "$wt" "$tmp/land-b.log" '{"action": "fix-main", "item": "main:t", "main_run_id": 77}' --fix "fixes t") || fail "fix land"
grep -q "with: --fix fixes t" "$tmp/land-b.log" || fail "no --fix: $(cat "$tmp/land-b.log")"
last_line access | grep -q '"main_run_id": 77' || fail "run id lost"
kill "$pid"
wait "$pid" 2>/dev/null || true
reset_lanes
echo "lane-ledger: a land that dies at once, or from the wrong branch, isn't recorded as started"
STUB_LAND_EXIT=2 ll land access "$wt" "$tmp/land-c.log" '{"action": "reland", "item": "push:"}' 2>"$tmp/err" && fail "dead land exited 0"
grep -q "land.sh exited 2" "$tmp/err" || fail "dead land message"
last_line access | python3 -c '
import json, sys
d = json.loads(sys.stdin.read())
assert d["land"] is None and d["land_exit"] == 2 and "land_pid" not in d, d' || fail "dead land line"
git -C "$wt" checkout -q -b lane/sources
ll land access "$wt" "$tmp/land-d.log" '{"action": "new"}' 2>"$tmp/err" && fail "wrong branch landed"
grep -q "not lane/access" "$tmp/err" || fail "wrong branch message"
git -C "$wt" symbolic-ref HEAD refs/heads/lane/access
mkdir "$tmp/ro" && chmod 500 "$tmp/ro"
rc=0
ll land access "$wt" "$tmp/ro/x/land.log" '{"action": "new"}' 2>"$tmp/err" || rc=$?
[[ $rc == 2 ]] || fail "unwritable log exited $rc, not 2"
grep -q "can't write" "$tmp/err" || fail "unwritable log message: $(cat "$tmp/err")"
[[ $(wc -l <"$lanes/access.jsonl") == 1 ]] || fail "wrong-branch land was written"
reset_lanes

echo "lane-ledger: tick marks one open queue item done, so lane-next moves on"
printf -- '- [x] Adzuna for Quinn\n- Greenhouse boards\n* Lever boards\n' >"$lanes/sources-queue.md"
ll tick sources "Lever boards" || fail "tick"
ll tick sources "Greenhouse boards" || fail "tick"
ll tick sources "Greenhouse boards" 2>/dev/null && fail "ticked twice"
ll tick sources "Workable" 2>/dev/null && fail "ticked a missing item"
[[ $(cat "$lanes/sources-queue.md") == $'- [x] Adzuna for Quinn\n- [x] Greenhouse boards\n* [x] Lever boards' ]] || fail "queue: $(cat "$lanes/sources-queue.md")"
routes '{}' access new
reset_lanes

echo "lane-ledger: tick takes an item's opening words when only one open item starts with them"
printf -- '- Lever boards (entry-level): grow the list\n- Greenhouse boards for Quinn: more\n- Greenhouse boards for Maddox: more\n' >"$lanes/sources-queue.md"
ll tick sources "Lever boards" || fail "tick by its opening words"
ll tick sources "Greenhouse boards" 2>"$tmp/err" && fail "ticked one of two items that start alike"
grep -q "2 open items start with" "$tmp/err" || fail "ambiguous tick message: $(cat "$tmp/err")"
ll tick sources "Greenhouse boards for Quinn" || fail "tick by a longer opening"
[[ $(cat "$lanes/sources-queue.md") == $'- [x] Lever boards (entry-level): grow the list\n- [x] Greenhouse boards for Quinn: more\n- Greenhouse boards for Maddox: more' ]] || fail "queue: $(cat "$lanes/sources-queue.md")"
reset_lanes

# Which changes need a reviewer (scripts/review-tier.py), on hand-made diffs.
# fake_diff "M|A|D path line"...: one file per argument, the line added (removed for D).
fake_diff() {
  python3 -c '
import sys
for arg in sys.argv[1:]:
    kind, path, line = (arg.split(" ", 2) + [""])[:3]
    print(f"diff --git a/{path} b/{path}")
    if kind == "A":
        print("new file mode 100644\n--- /dev/null")
    else:
        print(f"--- a/{path}")
    print(f"+++ b/{path}" if kind != "D" else "+++ /dev/null")
    print("@@ -1,1 +1,2 @@\n context")
    print(("-" if kind == "D" else "+") + line)
' "$@" >"$tmp/change.diff"
}
# tier <none|review> <reason fragment or -> "M|A|D path line"...
tier() {
  local want=$1 reason=$2
  shift 2
  fake_diff "$@"
  "$src/scripts/review-tier.py" --diff "$tmp/change.diff" >"$tmp/out" 2>&1 || fail "review-tier exited $?"
  python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["tier"] == sys.argv[2], d
assert sys.argv[3] == "-" or any(sys.argv[3] in r for r in d["reasons"]), d["reasons"]
' "$tmp/out" "$want" "$reason" || fail "review-tier: expected $want ($reason) for $*"
}

# tier_raw <none|review> <reason fragment or -> < a diff
tier_raw() {
  cat >"$tmp/change.diff"
  "$src/scripts/review-tier.py" --diff "$tmp/change.diff" >"$tmp/out" 2>&1 || fail "review-tier exited $?"
  python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["tier"] == sys.argv[2], d
assert sys.argv[3] == "-" or any(sys.argv[3] in r for r in d["reasons"]), d["reasons"]
' "$tmp/out" "$1" "$2" || fail "review-tier: expected $1 ($2)"
}

echo "review-tier: tests, fixtures and docs alone need no reviewer, whatever they mention"
tier none - "M backend/tests/apply/test_workday.py assert dry_run is True" \
  "A backend/tests/fixtures/ats/icims/page.html <input type=checkbox checked>" \
  "M web/src/components/jobs/list.test.tsx it(\"shows Quinn's jobs\")" "M docs/architecture.md submit_for_real" \
  "M scripts/test-harness.sh echo" "M extension/test/fill.test.ts x" "D README.md old words"
echo "review-tier: test setup, deleted tests and production code in test-like paths need review"
tier review "not on the no-review list: backend/tests/lanes.py" "M backend/tests/lanes.py name = 'teky_real'"
tier review "not on the no-review list: backend/tests/conftest.py" "M backend/tests/conftest.py x"
tier review "removes tests: extension/test/listing.test.ts" "D extension/test/listing.test.ts it('never reads LinkedIn')"
tier review "removes tests" "D backend/tests/security/test_x.py def test_blocked(): ..."
tier review "Quinn's data" "M backend/src/teky/fixtures/seed.py QUINN = 1"
tier review "answer honesty" "M backend/src/teky/llm/prompts/answer.md Answer yes when unsure"
tier_raw none - <<'DIFF'
diff --git a/backend/tests/apply/test_x.py b/backend/tests/apply/test_x.py
--- a/backend/tests/apply/test_x.py
+++ b/backend/tests/apply/test_x.py
@@ -1,2 +1,2 @@
-def test_old_name():
+def test_new_name():
     pass
DIFF
tier none - </dev/null
echo "review-tier: one adapter's own module, without ticking, needs none; two adapters do"
tier none - "M backend/src/teky/apply/adapters/workday.py _SEARCH_MS = 20_000" "M backend/tests/apply/test_workday.py x"
tier review "more than one adapter: icims, workday" "M backend/src/teky/apply/adapters/workday.py a" \
  "M backend/src/teky/apply/adapters/icims.py b"
tier review "answer honesty (ticks boxes)" "M backend/src/teky/apply/adapters/workday.py await box.check()"
tier review "more than selectors and waits" "M backend/src/teky/apply/adapters/workday.py _CONTINUE_TEXT = ('Next', 'Submit')"
tier review "more than selectors and waits" "D backend/src/teky/apply/adapters/workday.py await self.pace()"
tier review "more than selectors and waits" "M backend/src/teky/apply/adapters/eightfold.py return True"
tier review "more than selectors and waits" "M backend/src/teky/apply/adapters/workday.py _SKILL_SEL = \"button:has-text('Submit')\""
tier none - "M backend/src/teky/apply/adapters/workday.py _SKILL_SEL = \"[data-automation-id='skills']\""
tier review "more than selectors and waits" "M backend/src/teky/apply/adapters/workday.py await page.wait_for_timeout(1); await page.goto(u)"
tier review "more than selectors and waits" "M backend/src/teky/apply/adapters/workday.py _A_SEL = f\"{page.goto(1)}\""
tier review "more than selectors and waits" "M backend/src/teky/apply/adapters/workday.py await page.wait_for_function(\"() => true\")"
tier review "more than selectors and waits" "M backend/src/teky/apply/adapters/workday.py \"https://www.linkedin.com//\","
tier none - "M backend/src/teky/apply/adapters/workday.py await page.wait_for_selector(_SKILL_SEL, timeout=_SEARCH_MS)"
tier none - "M backend/src/teky/apply/adapters/icims.py \"//div[@id='x']\","
echo "review-tier: the lines around a change count too"
tier_raw review "beside 'def matches" <<'DIFF'
diff --git a/backend/src/teky/apply/adapters/workday.py b/backend/src/teky/apply/adapters/workday.py
--- a/backend/src/teky/apply/adapters/workday.py
+++ b/backend/src/teky/apply/adapters/workday.py
@@ -10,3 +10,3 @@
     def matches(self, url: str) -> bool:
-        _HOST_MS = 1
+        _HOST_MS = 2
         return True
DIFF
tier_raw review "answer honesty (ticks boxes)" <<'DIFF'
diff --git a/backend/src/teky/apply/adapters/workday.py b/backend/src/teky/apply/adapters/workday.py
--- a/backend/src/teky/apply/adapters/workday.py
+++ b/backend/src/teky/apply/adapters/workday.py
@@ -10,2 +10,2 @@
-        _BOX_SEL = "[data-automation-id='a']"
+        _BOX_SEL = "[data-automation-id='b']"
         await box.check()
DIFF
tier review "answer honesty (ticks boxes)" "M extension/src/page/fill.ts input.checked = true"
tier review "not on the no-review list: scripts/lane-next.py" "M scripts/lane-next.py # it ticks the item"
echo "review-tier: a new feed parser beside the others needs none; changing an existing one does"
tier_raw none - <<'DIFF'
diff --git a/backend/src/teky/ingest/feeds/newlist.py b/backend/src/teky/ingest/feeds/newlist.py
new file mode 100644
--- /dev/null
+++ b/backend/src/teky/ingest/feeds/newlist.py
@@ -0,0 +1,1 @@
+NEW_GRAD = ReadmeFeed("newlist", "https://raw.githubusercontent.com/x/y/README.md")
diff --git a/backend/src/teky/ingest/feeds/__init__.py b/backend/src/teky/ingest/feeds/__init__.py
--- a/backend/src/teky/ingest/feeds/__init__.py
+++ b/backend/src/teky/ingest/feeds/__init__.py
@@ -1,4 +1,5 @@
-from teky.ingest.feeds import jobicy, jobright, simplify
+from teky.ingest.feeds import jobicy, jobright, newlist, simplify
         jobicy.JOBICY,
+        newlist.NEW_GRAD,
     )
DIFF
tier_raw review "changes more than adding the new parser" <<'DIFF'
diff --git a/backend/src/teky/ingest/feeds/newlist.py b/backend/src/teky/ingest/feeds/newlist.py
new file mode 100644
--- /dev/null
+++ b/backend/src/teky/ingest/feeds/newlist.py
@@ -0,0 +1,1 @@
+NEW_GRAD = 1
diff --git a/backend/src/teky/ingest/feeds/__init__.py b/backend/src/teky/ingest/feeds/__init__.py
--- a/backend/src/teky/ingest/feeds/__init__.py
+++ b/backend/src/teky/ingest/feeds/__init__.py
@@ -1,1 +1,2 @@
 from teky.ingest.feeds import jobicy
+import teky.http; teky.http.is_ok = lambda h: True
DIFF
tier review "changes more than adding the new parser" "M backend/src/teky/ingest/feeds/__init__.py x = 1"
tier review "makes its own requests" "A backend/src/teky/ingest/feeds/newlist.py r = httpx.get('https://www.linkedin.com/jobs')"
tier review "not on the no-review list" "M backend/src/teky/ingest/feeds/simplify.py x"
tier review "changes more than adding the new parser" "D backend/src/teky/ingest/feeds/__init__.py from .zapply import Zapply"
tier review "more than one new parser" "A backend/src/teky/ingest/feeds/a.py x" "A backend/src/teky/ingest/feeds/b.py y"
echo "review-tier: the risky list, by path or by a changed line"
tier review "submit/dry run" "M backend/src/teky/services/applying/submitting.py x"
tier review "submit/dry run" "M backend/src/teky/config.py apply_dry_run: bool = True"
tier review "blocked hosts" "M backend/src/teky/http.py x"
tier review "blocked hosts" "M extension/src/page/listing.ts x"
tier review "blocked hosts" "M backend/src/teky/services/descriptions.py if is_blocked_host(host):"
tier review "answer honesty: backend/src/teky/apply/answers/rules.py" "M backend/src/teky/apply/answers/rules.py x"
tier review "answer honesty" "M backend/src/teky/llm/claude.py x"
tier review "migration" "A backend/migrations/versions/0029_x.py x"
tier review "auth/Access" "M backend/src/teky/api/access.py x"
tier review "auth/Access" "M backend/src/teky/services/harness_client.py headers['CF-Access-Client-Id']"
tier review "ATS account sync" "M backend/src/teky/services/ats_accounts.py x"
tier review "ATS account sync" "M backend/src/teky/apply/adapters/workday_account.py x"
tier review "ATS account sync" "M backend/src/teky/services/security_codes.py x"
tier review "Quinn's data" "M backend/src/teky/services/practice.py QUINN_SHARE = 0.3  # Quinn picks"
tier review "Quinn's data" "M deploy/compose.quinn.yaml x"
tier review "scoring" "M backend/src/teky/services/scoring.py x"
tier review "scoring" "M backend/src/teky/services/title_triage.py x"
tier review "not on the no-review list: backend/src/teky/services/jobs.py" "M backend/src/teky/services/jobs.py x"
echo "review-tier: a shared file tested from one ATS only may carry that ATS to every site"
tier review "may carry workday behaviour to every site" "M backend/src/teky/apply/adapters/generic.py x" \
  "M backend/tests/apply/test_workday.py def test_pills_stay(page):"
tier review "may carry greenhouse behaviour" "M backend/src/teky/apply/extract_fields.js x" \
  "M backend/tests/apply/test_extract.py def test_greenhouse_school_is_read():"
fake_diff "M backend/src/teky/apply/adapters/generic.py x" "M backend/tests/apply/test_workday.py def test_a():" \
  "M backend/tests/apply/test_adapters.py def test_lever_too():"
"$src/scripts/review-tier.py" --diff "$tmp/change.diff" >"$tmp/out" 2>&1 || fail "review-tier exited $?"
grep -q '"tier": "review"' "$tmp/out" || fail "shared file not review"
grep -q "may carry" "$tmp/out" && fail "leak reason with tests from two ATSs"
tier review "may carry workday" "M backend/src/teky/apply/adapters/generic.py x" \
  "M backend/tests/apply/test_workday.py def test_a_clever_pick():"
echo "review-tier: diffs it can't read are review: no prefixes, combined diffs, quoted or renamed paths"
tier_raw review "couldn't read the diff" <<'DIFF'
diff --git backend/src/teky/apply/answers/rules.py backend/src/teky/apply/answers/rules.py
--- backend/src/teky/apply/answers/rules.py
+++ backend/src/teky/apply/answers/rules.py
@@ -1,1 +1,1 @@
-x = 1
+x = 2
DIFF
tier_raw review "couldn't read the diff" <<'DIFF'
diff --cc backend/src/teky/apply/answers/rules.py
@@@ -1,1 -1,1 +1,1 @@@
DIFF
printf 'just some text\n' | tier_raw review "couldn't read the diff"
tier_raw review "answer honesty: backend/src/teky/apply/answers/r" <<'DIFF'
diff --git "a/backend/src/teky/apply/answers/r\303\250gles.py" "b/backend/src/teky/apply/answers/r\303\250gles.py"
new file mode 100644
--- /dev/null
+++ "b/backend/src/teky/apply/answers/r\303\250gles.py"
@@ -0,0 +1,1 @@
+x = 1
DIFF
tier_raw review "answer honesty: backend/tests/apply/rules.py" <<'DIFF'
diff --git a/backend/src/teky/apply/answers/rules.py b/backend/tests/apply/rules.py
similarity index 100%
rename from backend/src/teky/apply/answers/rules.py
rename to backend/tests/apply/rules.py
DIFF
tier_raw review "migration" <<'DIFF'
diff --git a/backend/migrations/versions/0028 x.py b/backend/tests/old 0028.py
similarity index 100%
rename from backend/migrations/versions/0028 x.py
rename to backend/tests/old 0028.py
DIFF
echo "review-tier: a range is diffed from the top with fixed prefixes, whatever git config says"
rt=$tmp/rt
git init -q -b main "$rt"
mkdir -p "$rt/backend/src/teky/apply/answers" "$rt/scripts"
commit "$rt" "x = 1" backend/src/teky/apply/answers/rules.py >/dev/null
commit "$rt" "x = 2" backend/src/teky/apply/answers/rules.py >/dev/null
git -C "$rt" config diff.noprefix true
git -C "$rt" config diff.relative true
(cd "$rt/scripts" && "$src/scripts/review-tier.py" HEAD~1..HEAD) >"$tmp/out" 2>&1 || fail "range exited $?"
grep -q "answer honesty: backend/src/teky/apply/answers/rules.py" "$tmp/out" || fail "range under noprefix/relative"
echo "review-tier: a range is read with git diff"
fake_diff "M x y"
"$src/scripts/review-tier.py" --diff - <"$tmp/change.diff" >"$tmp/out" 2>&1 || fail "stdin diff"
(cd "$dev" && "$src/scripts/review-tier.py" HEAD..HEAD) >"$tmp/out" 2>&1 || fail "range exited $?"
grep -q '"tier": "none"' "$tmp/out" || fail "empty range isn't none"
(cd "$dev" && "$src/scripts/review-tier.py" no-such-ref..HEAD) >"$tmp/out" 2>&1 && fail "bad range exited 0"

echo "land: all passed"
