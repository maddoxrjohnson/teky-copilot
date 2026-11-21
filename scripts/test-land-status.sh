#!/usr/bin/env bash
# Runs scripts/land-status.sh against a throwaway repo with lane worktrees, a hand-written land
# ledger and a stub gh whose main runs come from $STUB_MAIN (nightly), $STUB_MAIN_DISPATCH
# (manual) and $STUB_MAIN_PUSH (push runs, filtered by --status as GitHub does).
set -euo pipefail

# A pre-push hook in a worktree exports GIT_DIR and friends; they'd point git init at the real repo.
unset $(git rev-parse --local-env-vars)
cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
sleeper=""
trap '[[ -z $sleeper ]] || kill "$sleeper" 2>/dev/null; rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_ASKPASS=/bin/false GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
export TEKY_LAND_DIR="$tmp/land" STUB_LOG="$tmp/calls" TEKY_PUSH_LOCK="$tmp/push.lock"
export PATH="$tmp/bin:$PATH"
export STUB_MAIN="" STUB_MAIN_DISPATCH="" STUB_MAIN_PUSH="" STUB_MAIN_LOG="" STUB_GH_DOWN=""

mkdir -p "$tmp/bin"
cat >"$tmp/bin/gh" <<'EOF'
#!/usr/bin/env bash
echo "gh $*" >>"$STUB_LOG"
[[ -z ${STUB_GH_SLOW:-} ]] || sleep "$STUB_GH_SLOW"
[[ -z $STUB_GH_DOWN ]] || exit 1
case "$1 $2" in
  "run list")
    if [[ " $* " == *" --event schedule "* ]]; then echo "$STUB_MAIN"
    elif [[ " $* " == *" --event workflow_dispatch "* ]]; then echo "$STUB_MAIN_DISPATCH"
    elif [[ " $* " =~ \ --status\ ([a-z_]+)\ --event\ push\  ]]; then
      grep "|${BASH_REMATCH[1]}|" <<<"$STUB_MAIN_PUSH" || true
    fi
    ;;
  "run view") echo "$STUB_MAIN_LOG" ;;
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
dev=$tmp/dev
git init -q -b main "$dev"
git -C "$dev" remote add origin "file://$tmp/origin.git"
mkdir -p "$dev/scripts"
cp "$src/scripts/land-status.sh" "$src/scripts/land-status.py" "$src/scripts/land-ledger.py" "$dev/scripts/"
echo "scripts/" >"$dev/.git/info/exclude"
commit() {
  echo "$2" >"$1/$3"
  git -C "$1" add -A
  git -C "$1" commit -q -m "$2"
  git -C "$1" rev-parse HEAD
}
commit "$dev" base a.txt >/dev/null
git -C "$dev" push -q origin main
git -C "$dev" fetch -q origin

# status [args...]: runs land-status.sh in the main checkout, output in $tmp/out, exit in $status.
status=0
st() {
  status=0
  (cd "$dev" && "$dev/scripts/land-status.sh" "$@") >"$tmp/out" 2>&1 || status=$?
}
# hook <event> [stdin]: a hook run for session s1 unless the stdin says otherwise.
hook() {
  local input=${2:-}
  [[ -n $input ]] || input='{"session_id": "s1", "cwd": "x"}'
  status=0
  (cd "$dev" && "$dev/scripts/land-status.sh" --hook "$1" <<<"$input") >"$tmp/out" 2>&1 || status=$?
  [[ $status == 0 ]] || fail "--hook $1 exited $status"
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  [[ -z ${2:-} ]] || grep -qF -- "$2" "$tmp/out" || fail "output doesn't say '$2'"
}
lacks() { ! grep -qF -- "$1" "$tmp/out" || fail "output says '$1'"; }
calls() { grep -c "^gh run" "$STUB_LOG" 2>/dev/null || true; }
# context: the hook's additionalContext, after checking the JSON shape.
context() {
  python3 -c '
import json, sys
out = json.load(open(sys.argv[1]))
assert list(out) == ["hookSpecificOutput"], out
spec = out["hookSpecificOutput"]
assert spec["hookEventName"] == sys.argv[2], spec
print(spec["additionalContext"])
' "$tmp/out" "$1" || fail "bad hook JSON for $1"
}
# entry <branch> <state> <sha> [json fields]: a ledger entry.
entry() {
  python3 -c '
import json, sys
e = {"branch": sys.argv[2], "state": sys.argv[3], "sha": sys.argv[4], "commits": [], "files": [],
     "reason": None, "run_url": None, "failed_tests": [], "attribution": [], "pid": None,
     "worktree": None, "log": None, "started": "2026-11-20T10:00:00Z", "finished": None}
e.update(json.loads(sys.argv[5] if len(sys.argv) > 5 else "{}"))
json.dump(e, open(sys.argv[1] + "/" + sys.argv[2] + ".json", "w"))
' "$TEKY_LAND_DIR" "$@"
}
event() {
  local n
  n=$(($( (tail -n 1 "$TEKY_LAND_DIR/events" 2>/dev/null || true) | cut -d' ' -f1) + 1))
  echo "$n 2026-11-20T12:00:00Z $1 $2 $3" >>"$TEKY_LAND_DIR/events"
}
age_cache() {
  python3 -c '
import json, sys
p = sys.argv[1]
h = json.load(open(p)); h["checked"] -= 601; json.dump(h, open(p, "w"))
' "$TEKY_LAND_DIR/cache/main-health.json"
}

echo "all clear: --brief prints nothing, exit 0"
st --brief
expect 0
[[ ! -s $tmp/out ]] || fail "--brief printed something"
st
expect 0 "Nothing to look at."
st --json
expect 0
python3 -c 'import json, sys; assert json.load(open(sys.argv[1]))["ok"] is True' "$tmp/out" || fail "--json not ok"

echo "main health is cached 10 minutes, then checked again"
before=$(calls)
st --brief
[[ $(calls) == "$before" ]] || fail "gh called again within 10 minutes"
age_cache
st --brief
(($(calls) > before)) || fail "a stale cache wasn't refreshed"

echo "main red from its nightly run, with the failing tests"
export STUB_MAIN="2026-11-20T07:00:00Z|7|failure|https://ci.invalid/7"
export STUB_MAIN_LOG=$'lint\truff\t2026-11-20T09:00:00.0000000Z teky/x.py:12:5: F401 unused import'
age_cache
st --brief
expect 1 "main red: https://ci.invalid/7, failing teky/x.py:12"

echo "a newer short-circuit push success doesn't make main green"
export STUB_MAIN_PUSH="2026-11-20T08:00:00Z|8|success|https://ci.invalid/8"
age_cache
st --brief
expect 1 "main red: https://ci.invalid/7"

echo "a newer manual run that passed makes it green; an older failed push doesn't undo that"
export STUB_MAIN_DISPATCH="2026-11-20T09:00:00Z|9|success|https://ci.invalid/9"
export STUB_MAIN_PUSH="2026-11-20T08:30:00Z|10|failure|https://ci.invalid/10"
age_cache
st
expect 0 "main green: https://ci.invalid/9"

echo "a failed push run newer than every full run is red"
export STUB_MAIN_PUSH="2026-11-20T10:00:00Z|11|failure|https://ci.invalid/11"
age_cache
st --brief
expect 1 "main red: https://ci.invalid/11"

echo "gh unreachable: main health unknown, not red"
export STUB_GH_DOWN=1
age_cache
st
expect 0 "main health unknown"
lacks "main red"
export STUB_GH_DOWN="" STUB_MAIN_PUSH=""
rm -f "$TEKY_LAND_DIR/cache/main-health.json"
st --brief
expect 0

echo "failures: tests with their labels; one whose commits are gone is abandoned?"
git -C "$dev" worktree add -q -b lane-a "$tmp/wt-a" origin/main
commit "$tmp/wt-a" "lane a work" b.txt >/dev/null
git -C "$dev" worktree add -q -b lane-b "$tmp/wt-b" origin/main
commit "$tmp/wt-b" "lane b one" c.txt >/dev/null
commit "$tmp/wt-b" "lane b two" d.txt >/dev/null
# lane-a's land was of an older sha of the same commit (rebased since).
entry lane-a failed 1111111111111111111111111111111111111111 '{
  "reason": "tests", "commits": [{"sha": "1111111111111111111111111111111111111111", "subject": "lane a work"}],
  "failed_tests": ["tests/test_a.py::test_one", "teky/x.py:12"],
  "attribution": [{"test": "tests/test_a.py::test_one", "label": "new in 111111111111"},
                  {"test": "teky/x.py:12", "label": "also failing on main (not this change)"}],
  "run_url": "https://ci.invalid/42", "log": "/tmp/land-a.log", "worktree": "'"$tmp/wt-a"'",
  "finished": "2026-11-20T11:00:00Z"}'
entry lane-gone failed 2222222222222222222222222222222222222222 '{
  "reason": "rebase", "commits": [{"sha": "2222222222222222222222222222222222222222", "subject": "gone work"}]}'
event lane-a failed 1111111111111111111111111111111111111111
event lane-gone failed 2222222222222222222222222222222222222222
st
expect 1 "Open failures:"
expect 1 "lane-a at 111111111111: tests, finished 2026-11-20T11:00:00Z"
expect 1 "tests/test_a.py::test_one: new in 111111111111"
expect 1 "teky/x.py:12: also failing on main (not this change)"
expect 1 "run: https://ci.invalid/42"
expect 1 "log: /tmp/land-a.log"
grep "lane-a at" "$tmp/out" | grep -q abandoned && fail "lane-a counted as abandoned"
grep "lane-gone at" "$tmp/out" | grep -q "abandoned?" || fail "lane-gone not abandoned?"
st --brief
expect 1 "land failed on lane-a at 111111111111: tests; tests/test_a.py::test_one, teky/x.py:12; https://ci.invalid/42"
grep "lane-gone" "$tmp/out" | grep -q "abandoned?$" || fail "--brief lacks abandoned?"

echo "committed but not landed, per worktree"
expect 1 "2 commit(s) on lane-b not landed ($tmp/wt-b)"
expect 1 "1 commit(s) on lane-a not landed"
st
expect 1 "lane b two"

# hold_lock: a stand-in land, alive and holding the push lock, as $sleeper.
hold_lock() {
  (exec 7>"$TEKY_PUSH_LOCK" && flock 7 && exec sleep 300) &
  sleeper=$!
  for _ in $(seq 1 50); do
    flock -n "$TEKY_PUSH_LOCK" true || return 0
    sleep 0.1
  done
  fail "the stand-in land never took the lock"
}

echo "a live pid without the push lock is an interrupted land (the pid was reused)"
sleep 300 &
other=$!
entry lane-b running 3333333333333333333333333333333333333333 '{"pid": '"$other"', "worktree": "'"$tmp/wt-b"'"}'
st --brief
kill "$other"
expect 1 "land interrupted on lane-b at 333333333333"

echo "a running land: elapsed, run url, files; its branch isn't 'not landed'"
hold_lock
entry lane-b running 3333333333333333333333333333333333333333 '{
  "pid": '"$sleeper"', "run_url": "https://ci.invalid/43", "files": ["c.txt", "d.txt"],
  "worktree": "'"$tmp/wt-b"'"}'
st
expect 1 "Running:"
expect 1 "lane-b at 333333333333, "
expect 1 "so far"
expect 1 "run: https://ci.invalid/43"
expect 1 "files: c.txt d.txt"
lacks "on lane-b not landed"
lacks "lane-b: 2 commit(s)"

echo "a running land whose pid is gone is interrupted, and so is one stopped by a signal"
kill "$sleeper"
sleeper_was=$sleeper
wait "$sleeper" 2>/dev/null || true
sleeper=""
st --brief
expect 1 "land interrupted on lane-b at 333333333333: rerun scripts/land.sh from $tmp/wt-b"
st
expect 1 "(pid $sleeper_was is gone)"
expect 1 "2 commit(s) in $tmp/wt-b"
entry lane-c interrupted 4444444444444444444444444444444444444444 '{"reason": "interrupted", "worktree": "/w/c"}'
st --brief
expect 1 "land interrupted on lane-c at 444444444444: rerun scripts/land.sh from /w/c"

echo "flaky: a test in the flakes file twice"
recent=$(date -u -d '-1 day' +%Y-%m-%dT%H:%M:%SZ) old=$(date -u -d '-15 days' +%Y-%m-%dT%H:%M:%SZ)
printf '%s\n' "$recent lane-a abc tests/test_f.py::test_flaky" \
  "$recent lane-b def tests/test_f.py::test_flaky" \
  "$recent lane-b def tests/test_once.py::test_x" \
  "$old lane-b def tests/test_old.py::test_stale" "$old lane-b def tests/test_old.py::test_stale" \
  "$old lane-b def tests/test_once.py::test_x" \
  "$recent lane-b def (no test ids)" "$recent lane-b def (no test ids)" >"$TEKY_LAND_DIR/flakes"
st --brief
expect 1 "flaky: tests/test_f.py::test_flaky (2x): queue a tests-only fix"
lacks "test_once"
lacks "test_stale"
lacks "no test ids"

echo "a failure whose commits are all on main is resolved: listed, not a problem"
entry lane-r failed 7777777777777777777777777777777777777777 '{
  "reason": "tests", "commits": [{"sha": "7777777777777777777777777777777777777777", "subject": "base"}]}'
st
expect 1 "lane-r at 777777777777: resolved on main"
st --brief
lacks "lane-r"

echo "--json has every section"
st --json
expect 1
python3 -c '
import json, sys
r = json.load(open(sys.argv[1]))
assert r["ok"] is False
assert [f["branch"] for f in r["failures"]] == ["lane-a", "lane-gone"], r["failures"]
assert [f["branch"] for f in r["resolved"]] == ["lane-r"], r["resolved"]
assert [f["abandoned"] for f in r["failures"]] == [False, True]
assert sorted(i["branch"] for i in r["interrupted"]) == ["lane-b", "lane-c"]
assert {n["branch"]: n["ahead"] for n in r["not_landed"]} == {"lane-a": 1, "lane-b": 2}
assert r["main"]["state"] == "green" and [(f["test"], f["count"]) for f in r["flaky"]] == [("tests/test_f.py::test_flaky", 2)]
assert r["flaky"][0]["last"].endswith("Z") and len(r["flaky"][0]["last"]) == 20, r["flaky"]
' "$tmp/out" || fail "--json shape"

echo "hooks: missing session id, ledger or events are silent"
hook PostToolUse '{"cwd":"x"}'
[[ ! -s $tmp/out ]] || fail "printed without a session id"
hook SessionStart '{"session_id":"../../etc"}'
[[ ! -s $tmp/out ]] || fail "printed for a bad session id"
TEKY_LAND_DIR=$tmp/nowhere hook SessionStart
[[ ! -s $tmp/out ]] || fail "printed without a ledger"
(cd "$dev" && "$dev/scripts/land-status.sh" --hook Nope </dev/null) >"$tmp/out" 2>&1 || fail "--hook Nope exited nonzero"

echo "SessionStart: the --brief text, and every event so far marked seen"
before=$(calls)
age_cache
hook SessionStart
ctx=$(context SessionStart)
[[ $(head -n 1 <<<"$ctx") == "Land status:" ]] || fail "SessionStart context: $ctx"
grep -qF "land failed on lane-a at 111111111111" <<<"$ctx" || fail "SessionStart lacks the failure: $ctx"
(($(calls) > before)) || fail "SessionStart didn't refresh main health"
[[ $(cat "$TEKY_LAND_DIR/seen/s1") == 2 ]] || fail "seen: $(cat "$TEKY_LAND_DIR/seen/s1")"

echo "PostToolUse: silent with nothing new"
before=$(calls)
hook PostToolUse
[[ ! -s $tmp/out ]] || fail "PostToolUse printed with nothing new"

echo "PostToolUse: a new event once, in full, then silent"
entry lane-d failed 5555555555555555555555555555555555555555 '{
  "reason": "tests", "failed_tests": ["tests/test_d.py::test_d", "t2", "t3", "t4", "t5", "t6", "t7"],
  "attribution": [{"test": "tests/test_d.py::test_d", "label": "new in 555555555555"}],
  "run_url": "https://ci.invalid/44", "log": "/tmp/land-d.log"}'
event lane-d failed 5555555555555555555555555555555555555555
hook PostToolUse
ctx=$(context PostToolUse)
grep -qF "land failed on lane-d at 555555555555 (2026-11-20T12:00:00Z): tests" <<<"$ctx" || fail "PostToolUse: $ctx"
grep -qF "tests/test_d.py::test_d: new in 555555555555" <<<"$ctx" || fail "PostToolUse lacks tests: $ctx"
grep -qF "run: https://ci.invalid/44" <<<"$ctx" || fail "PostToolUse lacks the run: $ctx"
grep -qF "log: /tmp/land-d.log" <<<"$ctx" || fail "PostToolUse lacks the log: $ctx"
grep -qF "  and 2 more" <<<"$ctx" || fail "PostToolUse didn't cap the tests: $ctx"
grep -qF "t6" <<<"$ctx" && fail "PostToolUse listed every test: $ctx"
lacks "lane-a"
hook PostToolUse
[[ ! -s $tmp/out ]] || fail "PostToolUse showed an event twice"
[[ $(calls) == "$before" ]] || fail "PostToolUse called gh"

echo "a subagent's tool calls (agent_id set) are silent and leave the session's seen alone"
seen_before=$(cat "$TEKY_LAND_DIR/seen/s1")
for ev in PostToolUse UserPromptSubmit SessionStart; do
  hook "$ev" '{"session_id": "s1", "agent_id": "a1", "tool_name": "Bash"}'
  [[ ! -s $tmp/out ]] || fail "$ev printed for a subagent"
done
# agent_id after a large tool_response still counts.
hook PostToolUse "{\"session_id\": \"s1\", \"tool_response\": \"$(head -c 200000 /dev/zero | tr '\0' x)\", \"agent_id\": \"a1\"}"
[[ ! -s $tmp/out ]] || fail "printed for a subagent with a large payload"
[[ $(cat "$TEKY_LAND_DIR/seen/s1") == "$seen_before" ]] || fail "a subagent moved seen"

echo "UserPromptSubmit: new events once, the open-failure reminder every time, no gh"
entry lane-f failed 8888888888888888888888888888888888888888 '{"reason": "main-red"}'
entry lane-g failed 9999999999999999999999999999999999999999 '{"reason": "no-run"}'
event lane-e landed 6666666666666666666666666666666666666666
hook UserPromptSubmit
ctx=$(context UserPromptSubmit)
grep -qF "land landed on lane-e at 666666666666" <<<"$ctx" || fail "UserPromptSubmit: $ctx"
grep -qF "open land failure on lane-a: fix it before new work" <<<"$ctx" || fail "no reminder: $ctx"
grep -qF "open land failure on lane-gone: rebase it by hand, then land again" <<<"$ctx" || fail "no rebase advice: $ctx"
grep -qF "open land failure on lane-f: land again after main is green" <<<"$ctx" || fail "no main-red advice: $ctx"
grep -qF "open land failure on lane-g: land again" <<<"$ctx" || fail "no no-run advice: $ctx"
grep -qF "lane-r" <<<"$ctx" && fail "reminded of a resolved failure: $ctx"
grep -qF "interrupted land on lane-c: rerun scripts/land.sh from /w/c" <<<"$ctx" || fail "no interrupted reminder: $ctx"
hook UserPromptSubmit
ctx=$(context UserPromptSubmit)
grep -qF "lane-e" <<<"$ctx" && fail "UserPromptSubmit showed an event twice: $ctx"
grep -qF "open land failure on lane-a" <<<"$ctx" || fail "reminder didn't repeat: $ctx"
[[ $(calls) == "$before" ]] || fail "UserPromptSubmit called gh"

echo "a session with no seen file isn't flooded with old events"
hook PostToolUse '{"session_id":"s2"}'
[[ ! -s $tmp/out ]] || fail "new session shown old events"
[[ $(cat "$TEKY_LAND_DIR/seen/s2") == 4 ]] || fail "seen s2: $(cat "$TEKY_LAND_DIR/seen/s2")"

echo "UserPromptSubmit reminds of a red main from the cache"
export STUB_MAIN="2026-11-20T23:00:00Z|12|failure|https://ci.invalid/12"
age_cache
st --brief
hook UserPromptSubmit
grep -qF "main red: https://ci.invalid/12" <<<"$(context UserPromptSubmit)" || fail "no main red reminder"
export STUB_MAIN=""

echo "hooks: gh gets a short budget and an unreachable main is cached 2 minutes"
export STUB_GH_DOWN=1
age_cache
hook SessionStart '{"session_id": "s3"}'
before=$(calls)
st --brief
hook SessionStart '{"session_id": "s3"}'
[[ $(calls) == "$before" ]] || fail "unknown main health wasn't cached"
export STUB_GH_DOWN=""
rm -f "$TEKY_LAND_DIR/cache/main-health.json"
t0=$SECONDS
STUB_GH_SLOW=4 TEKY_LAND_HOOK_GH_S=1 hook SessionStart '{"session_id": "s3"}'
((SECONDS - t0 < 4)) || fail "SessionStart waited $((SECONDS - t0)) s on a slow gh"

echo "--dismiss refuses a land that's still running"
hold_lock
entry lane-h running aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa '{"pid": '"$sleeper"'}'
st --dismiss lane-h
kill "$sleeper"
wait "$sleeper" 2>/dev/null || true
sleeper=""
expect 1 "still running"
[[ -e $TEKY_LAND_DIR/lane-h.json ]] || fail "dismissed a running land"

echo "--dismiss drops the entry and logs it"
st --dismiss lane-gone
expect 0 "dismissed"
[[ ! -e $TEKY_LAND_DIR/lane-gone.json ]] || fail "entry still there"
[[ $(tail -n 1 "$TEKY_LAND_DIR/events" | cut -d' ' -f1,3-) == "5 lane-gone dismissed 2222222222222222222222222222222222222222" ]] ||
  fail "events: $(tail -n 1 "$TEKY_LAND_DIR/events")"
st --dismiss lane-gone
expect 1 "no ledger entry"
st --dismiss
expect 2 "usage:"
st --bogus
expect 2 "usage:"

echo "PostToolUse with nothing new takes under 50 ms"
hook PostToolUse '{"session_id":"s1"}'
big="{\"session_id\": \"s1\", \"tool_response\": \"$(head -c 500000 /dev/zero | tr '\0' x)\"}"
best=999999
for _ in 1 2 3 4 5; do
  t0=${EPOCHREALTIME/[.,]/}
  "$dev/scripts/land-status.sh" --hook PostToolUse <<<"$big" >"$tmp/out"
  t1=${EPOCHREALTIME/[.,]/}
  ((t1 - t0 < best)) && best=$((t1 - t0))
done
[[ ! -s $tmp/out ]] || fail "PostToolUse printed with nothing new"
echo "  500 KB payload, best of 5: $((best / 1000)) ms"
if [[ -z ${TEKY_SKIP_TIMING:-} ]] && ((best >= 50000)); then
  fail "PostToolUse took $((best / 1000)) ms on a 500 KB payload"
fi
best=999999
for _ in 1 2 3 4 5; do
  t0=${EPOCHREALTIME/[.,]/}
  "$dev/scripts/land-status.sh" --hook PostToolUse <<<'{"session_id":"s1"}' >"$tmp/out"
  t1=${EPOCHREALTIME/[.,]/}
  ((t1 - t0 < best)) && best=$((t1 - t0))
done
[[ ! -s $tmp/out ]] || fail "PostToolUse printed with nothing new"
echo "  best of 5: $((best / 1000)) ms"
if [[ -z ${TEKY_SKIP_TIMING:-} ]] && ((best >= 50000)); then
  fail "PostToolUse took $((best / 1000)) ms"
fi

echo "land-status: all passed"
