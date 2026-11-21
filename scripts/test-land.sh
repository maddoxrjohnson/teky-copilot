#!/usr/bin/env bash
# Runs scripts/land.sh in a throwaway clone of a throwaway origin, with a stub gh whose CI run is
# in progress once, then ends with the next of $STUB_CONCLUSIONS for each attempt (no run at all
# when it is empty). Right after a rerun the stub still shows the old attempt once, as GitHub does.
# Main is green unless $STUB_MAIN (its nightly run) or $STUB_MAIN_PUSH (a failed push run) say not.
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
cp "$src/scripts/land.sh" "$src/scripts/land-ledger.py" "$src/scripts/land-status.py" "$src/scripts/ci-local.sh" "$dev/scripts/"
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
    STUB_GH_DOWN=${gh_down:-} "$dev/scripts/land.sh" ${fix_why:+--fix "$fix_why"}) >"$tmp/out" 2>&1 || status=$?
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
[[ $(grep -c "actions/runs/42" "$STUB_LOG") == 2 ]] || fail "waited after the rerun failed"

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

echo "land: all passed"
