#!/usr/bin/env bash
# Runs scripts/land.sh in a throwaway clone of a throwaway origin, with a stub gh whose CI run is
# in progress once, then ends with $STUB_CONCLUSION (no run at all when it is empty).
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
export PATH="$tmp/bin:$PATH"

mkdir -p "$tmp/bin"
cat >"$tmp/bin/gh" <<'EOF'
#!/usr/bin/env bash
echo "gh $*" >>"$STUB_LOG"
[[ -n ${STUB_CONCLUSION:-} ]] || exit 0
case "$1 $2" in
  "run list") echo 42 ;;
  "run view")
    if [[ " $* " == *" --log-failed "* ]]; then echo "step x failed"; exit 0; fi
    n=$(cat "$STUB_LOG.views" 2>/dev/null || echo 0)
    echo $((n + 1)) >"$STUB_LOG.views"
    if ((n == 0)); then
      # Someone pushes to main past the queue while CI runs.
      if [[ -n ${STUB_MOVE:-} ]]; then
        (cd "$STUB_MOVE" && echo again >>d.txt && git add -A && git commit -qm again && git push -q origin main) >/dev/null 2>&1
      fi
      printf 'in_progress||https://ci.invalid/42\n'
    else
      printf 'completed|%s|https://ci.invalid/42\n' "$STUB_CONCLUSION"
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
cp "$src/scripts/land.sh" "$dev/scripts/"
echo "scripts/" >"$dev/.git/info/exclude"
commit() {
  echo "$2" >"$1/$3"
  git -C "$1" add -A
  git -C "$1" commit -q -m "$2"
  git -C "$1" rev-parse HEAD
}
# land.sh lands whatever checkout it runs in, so never let it run outside the throwaway ones.
run() {
  local dir=$1
  [[ $(git -C "$dir" remote get-url origin) == "file://$tmp/"* ]] || { echo "FAIL: $dir isn't a throwaway clone" >&2; exit 1; }
  rm -f "$STUB_LOG.views"
  status=0
  (cd "$dir" && STUB_CONCLUSION=${conclusion:-} STUB_MOVE=${move:-} "$dev/scripts/land.sh") >"$tmp/out" 2>&1 || status=$?
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  grep -q "$2" "$tmp/out" || fail "output doesn't say '$2'"
}
remote() { git -C "$dev" ls-remote origin "refs/heads/$1" | cut -f1; }

commit "$dev" base a.txt >/dev/null
git -C "$dev" push -q origin main
git -C "$tmp/other" pull -q origin main
git -C "$dev" checkout -q -b lane-x
commit "$dev" lane b.txt >/dev/null
# main moves on while the lane works, so landing has to rebase.
moved=$(commit "$tmp/other" moved c.txt)
git -C "$tmp/other" push -q origin main

echo "dirty tree is refused"
echo dirty >"$dev/b.txt"
conclusion=success run "$dev"
expect 2 "commit or drop"
[[ $(remote main) == "$moved" ]] || fail "main moved"
git -C "$dev" checkout -q b.txt

echo "no CI run: main stays"
conclusion="" run "$dev"
expect 1 "no CI run"
[[ $(remote main) == "$moved" ]] || fail "main moved without CI"

echo "failed CI: main stays, the log tail and a rerun hint are shown"
conclusion=failure run "$dev"
expect 1 "CI failure"
grep -q "step x failed" "$tmp/out" || fail "no failed-step log"
grep -q "gh run rerun 42" "$tmp/out" || fail "no rerun hint"
[[ $(remote main) == "$moved" ]] || fail "main moved after a failure"

echo "green CI after in_progress: main fast-forwards to the rebased sha, the queue branch goes"
conclusion=success run "$dev"
expect 0 "main is now"
grep -q "CI in_progress https://ci.invalid/42" "$tmp/out" || fail "in-progress line lost the run link"
sha=$(git -C "$dev" rev-parse HEAD)
[[ $(remote main) == "$sha" ]] || fail "main isn't the landed sha"
[[ $(git -C "$dev" rev-parse HEAD~1) == "$moved" ]] || fail "lane wasn't rebased on main"
[[ -z $(remote queue/lane-x) ]] || fail "queue branch left behind"
grep -q -- "--commit $sha" "$STUB_LOG" || fail "CI run not looked up by the landed sha"

echo "nothing left to land"
conclusion=success run "$dev"
expect 0 "nothing to land"

echo "main moving outside the queue during CI: main keeps the other push"
git -C "$tmp/other" pull -q origin main
commit "$dev" lane2 e.txt >/dev/null
conclusion=success move=$tmp/other run "$dev"
expect 1 "main moved outside the queue"
[[ $(remote main) == "$(git -C "$tmp/other" rev-parse HEAD)" ]] || fail "main isn't the other push"

echo "a conflict leaves no rebase in progress"
commit "$dev" mine c.txt >/dev/null
git -C "$tmp/other" pull -q origin main
commit "$tmp/other" theirs c.txt >/dev/null
git -C "$tmp/other" push -q origin main
before=$(remote main)
conclusion=success run "$dev"
expect 1 "doesn't rebase cleanly"
[[ ! -d $dev/.git/rebase-merge && ! -d $dev/.git/rebase-apply ]] || fail "rebase left in progress"
[[ $(remote main) == "$before" ]] || fail "main moved after a conflict"

echo "a lane worktree lands its own branch"
git -C "$dev" fetch -q origin main
git -C "$dev" worktree add -q -b lane-y "$tmp/wt" origin/main
wt_sha=$(commit "$tmp/wt" lane-y f.txt)
conclusion=success run "$tmp/wt"
expect 0 "main is now"
[[ $(remote main) == "$wt_sha" ]] || fail "main isn't the worktree's sha"
grep -q -- "--branch queue/lane-y" "$STUB_LOG" || fail "worktree didn't use its own queue branch"

echo "the lock makes a second landing wait"
exec 7<>"$TEKY_PUSH_LOCK"
flock 7
echo "held by test" >"$TEKY_PUSH_LOCK"
(cd "$tmp/wt" && STUB_CONCLUSION=success timeout 3 "$dev/scripts/land.sh") >"$tmp/out" 2>&1 && fail "landed while the lock was held"
grep -q "held by test" "$tmp/out" || fail "doesn't say who holds the lock"
exec 7>&-

echo "land: all passed"
