#!/usr/bin/env bash
# Runs scripts/land-dependabot.sh in a throwaway clone of a throwaway origin, with a stub gh that
# answers `pr view` from $STUB_PR_* (headRefOid from origin unless set) and a stub scripts/land.sh,
# committed in that origin, that records where it ran, pushes to main and exits $STUB_LAND_EXIT.
set -euo pipefail

unset $(git rev-parse --local-env-vars)
cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_ASKPASS=/bin/false GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
export STUB_LOG=$tmp/calls
export PATH="$tmp/bin:$PATH"

mkdir -p "$tmp/bin"
cat >"$tmp/bin/gh" <<'EOF'
#!/usr/bin/env bash
echo "gh $*" >>"$STUB_LOG"
case "$1 $2" in
  "pr view")
    [[ -z ${STUB_GH_FAIL:-} ]] || exit 1
    head=${STUB_PR_HEAD:-dependabot/uv/backend/x-1.2}
    oid=${STUB_PR_OID:-$(git ls-remote origin "refs/heads/$head" | cut -f1)}
    printf '{"state":"%s","author":{"login":"%s"},"headRefName":"%s","headRefOid":"%s","isCrossRepository":%s,"baseRefName":"%s","title":"Bump things"}\n' \
      "${STUB_PR_STATE:-OPEN}" "${STUB_PR_AUTHOR:-app/dependabot}" "$head" "${oid:-0}" \
      "${STUB_PR_CROSS:-false}" "${STUB_PR_BASE:-main}"
    ;;
esac
EOF
chmod +x "$tmp/bin/gh"

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" >&2
  echo "--- calls:" >&2
  cat "$STUB_LOG" >&2 2>/dev/null || true
  exit 1
}

git init -q --bare -b main "$tmp/origin.git"
seed=$tmp/seed
git clone -q "file://$tmp/origin.git" "$seed" 2>/dev/null
mkdir -p "$seed/scripts"
cat >"$seed/scripts/land.sh" <<'EOF'
#!/usr/bin/env bash
echo "land cwd=$PWD branch=$(git symbolic-ref --short HEAD)" >>"$STUB_LOG"
[[ ${STUB_LAND_EXIT:-0} != 0 ]] || git push -q origin HEAD:main
[[ -z ${STUB_LAND_LITTER:-} ]] || touch litter.txt
exit "${STUB_LAND_EXIT:-0}"
EOF
chmod +x "$seed/scripts/land.sh"
echo base >"$seed/a.txt"
git -C "$seed" add -A
git -C "$seed" commit -q -m base
git -C "$seed" push -q origin main
# bot_commit <file> <content> <message>...: a commit as Dependabot makes them, signed off.
bot_commit() {
  local file=$1 content=$2
  shift 2
  echo "$content" >"$seed/$file"
  git -C "$seed" add -A
  local m=() line
  for line in "$@"; do m+=(-m "$line"); done
  GIT_AUTHOR_NAME="dependabot[bot]" GIT_AUTHOR_EMAIL="49699333+dependabot[bot]@users.noreply.github.com" \
    git -C "$seed" commit -q "${m[@]}" -m "Signed-off-by: dependabot[bot] <support@github.com>"
}
head=dependabot/uv/backend/x-1.2
git -C "$seed" checkout -q -b "$head"
bot_commit b.txt bumped "Bump x from 1.1 to 1.2" "Bumps x."
git -C "$seed" push -q origin "$head"
git -C "$seed" checkout -q main
echo moved >"$seed/c.txt"
git -C "$seed" add -A
git -C "$seed" commit -q -m "main moved"
git -C "$seed" push -q origin main
main_sha=$(git -C "$seed" rev-parse HEAD)

dev=$tmp/dev
git clone -q "file://$tmp/origin.git" "$dev" 2>/dev/null
git -C "$dev" config user.name "Main Person"
git -C "$dev" config user.email main@example.com
cp "$src/scripts/land-dependabot.sh" "$dev/scripts/"
printf 'scripts/land-dependabot.sh\nvar/\n' >"$dev/.git/info/exclude"
wt=$dev/var/worktrees/dependabot-7

run() {
  [[ $(git -C "$dev" remote get-url origin) == "file://$tmp/"* ]] || { echo "FAIL: not a throwaway clone" >&2; exit 1; }
  rm -f "$STUB_LOG"
  touch "$STUB_LOG"
  status=0
  (cd "$dev" && scripts/land-dependabot.sh "$@") 2>"$tmp/out.stderr" >"$tmp/out.stdout" || status=$?
  cat "$tmp/out.stdout" "$tmp/out.stderr" >"$tmp/out"
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  grep -q "$2" "$tmp/out" || fail "output doesn't say '$2'"
}
ran_nothing() {
  ! grep -q '^land ' "$STUB_LOG" || fail "land ran"
  ! grep -q 'pr close' "$STUB_LOG" || fail "the PR was closed"
  [[ ! -e $wt ]] || fail "a worktree was made"
}
cleanup() {
  git -C "$dev" worktree remove --force "$wt" 2>/dev/null || true
  git -C "$dev" branch -q -D dependabot-7 2>/dev/null || true
}

# --prepare-only rebases and re-authors but doesn't land or close.
run --prepare-only 7
expect 0 "$wt"
! grep -q '^land ' "$STUB_LOG" || fail "land ran"
! grep -q 'pr close' "$STUB_LOG" || fail "PR closed"
[[ $(git -C "$wt" rev-parse HEAD~1) == "$main_sha" ]] || fail "not rebased on origin/main"
[[ $(git -C "$wt" log -1 --format='%an <%ae>|%cn <%ce>') == "Main Person <main@example.com>|Main Person <main@example.com>" ]] ||
  fail "not re-authored: $(git -C "$wt" log -1 --format='%an <%ae>|%cn <%ce>')"
msg=$(git -C "$wt" log -1 --format=%B)
[[ $msg != *Signed-off-by* ]] || fail "sign-off kept: $msg"
[[ $msg == *"Bump x from 1.1 to 1.2"* && $msg == *"Bumps x."* ]] || fail "message lost: $msg"
echo "  ok  --prepare-only"

# Reuses the clean worktree; --author sets both identities.
run --prepare-only --author "Other One <other@example.com>" 7
expect 0 "$wt"
[[ $(git -C "$wt" log -1 --format='%an <%ae>|%cn <%ce>') == "Other One <other@example.com>|Other One <other@example.com>" ]] ||
  fail "--author ignored"
[[ $(git -C "$wt" rev-list --count HEAD) == 3 ]] || fail "reused worktree not reset"
echo "  ok  reuses a clean worktree, --author"

# A reused worktree with commits of its own (a fix after a failed land) is refused, not reset.
echo fix >"$wt/fix.txt"
git -C "$wt" add -A
git -C "$wt" commit -q -m "fix after CI"
before=$(git -C "$wt" rev-parse HEAD)
run 7
expect 4 "it has commits beyond the PR; run scripts/land.sh there"
! grep -q '^land ' "$STUB_LOG" || fail "land ran"
[[ $(git -C "$wt" rev-parse HEAD) == "$before" ]] || fail "worktree's commits dropped"
git -C "$wt" reset -q --hard HEAD~1
echo "  ok  reuse with commits of its own refused"

# A dirty worktree is refused.
echo dirt >"$wt/dirt.txt"
before=$(git -C "$wt" rev-parse HEAD)
run 7
expect 4 "dirty"
! grep -q '^land ' "$STUB_LOG" || fail "land ran"
[[ -e $wt/dirt.txt && $(git -C "$wt" rev-parse HEAD) == "$before" ]] || fail "dirty worktree touched"
cleanup
echo "  ok  dirty worktree refused"

# Land fails: its status comes back, the PR stays open, the worktree stays.
STUB_LAND_EXIT=3 run 7
[[ $status == 3 ]] || fail "exit status $status, expected 3"
grep -q '^land ' "$STUB_LOG" || fail "land didn't run"
! grep -q 'pr close' "$STUB_LOG" || fail "PR closed"
[[ -d $wt ]] || fail "worktree removed"
cleanup
echo "  ok  land failure"

# Refusals run nothing.
for c in "STUB_PR_AUTHOR=octocat|Dependabot" "STUB_PR_CROSS=true|fork" "STUB_PR_STATE=CLOSED|open" \
  "STUB_PR_HEAD=feature/x|dependabot/" "STUB_PR_BASE=dev|main"; do
  env_set=${c%%|*} says=${c#*|}
  export "${env_set?}"
  run 7
  unset "${env_set%%=*}"
  expect 2 "$says"
  ran_nothing
  echo "  ok  refuses $env_set"
done
STUB_PR_AUTHOR='dependabot[bot]' run --prepare-only 7
expect 0 "$wt"
cleanup
echo "  ok  accepts dependabot[bot]"

# Trouble that may pass (gh, fetch) exits 3, not as a refusal of the PR.
STUB_GH_FAIL=1 run 7
expect 3 "couldn't read PR 7"
ran_nothing
STUB_PR_HEAD=dependabot/uv/backend/gone STUB_PR_OID=0123456789012345678901234567890123456789 run 7
expect 3 "couldn't fetch"
ran_nothing
echo "  ok  gh or fetch trouble exits 3"
mkdir -p "$wt"
run 7
expect 4 "isn't a worktree"
rmdir "$wt"
echo "  ok  a directory that isn't a worktree exits 4"

# The PR branch moved since gh read it.
STUB_PR_OID=0123456789012345678901234567890123456789 run 7
expect 2 "moved"
ran_nothing
echo "  ok  refuses a moved PR branch"

# A commit in the PR that Dependabot didn't make.
git -C "$seed" checkout -q -b dependabot/npm_and_yarn/web/human "$head"
echo human >"$seed/h.txt"
git -C "$seed" add -A
git -C "$seed" commit -q -m "sneaky"
git -C "$seed" push -q origin HEAD
git -C "$seed" checkout -q main
STUB_PR_HEAD=dependabot/npm_and_yarn/web/human run 7
expect 2 "not by Dependabot"
ran_nothing
echo "  ok  refuses a commit not by Dependabot"

# Happy path: rebased on main, re-authored, sign-off dropped, landed from the worktree, PR closed.
run 7
expect 0 "Landed"
grep -q "^land cwd=$wt branch=dependabot-7$" "$STUB_LOG" || fail "land didn't run in the worktree"
grep -q "^gh pr close 7 --comment Landed on main as [0-9a-f]* through the merge queue. --delete-branch$" "$STUB_LOG" ||
  fail "PR not closed"
git -C "$dev" fetch -q origin
[[ $(git -C "$dev" rev-parse origin/main~1) == "$main_sha" ]] || fail "not landed on top of origin/main"
[[ $(git -C "$dev" log -1 --format='%an <%ae>|%cn <%ce>' origin/main) == "Main Person <main@example.com>|Main Person <main@example.com>" ]] ||
  fail "landed commit not re-authored"
[[ $(git -C "$dev" log -1 --format=%B origin/main) != *Signed-off-by* ]] || fail "sign-off landed"
[[ ! -e $wt ]] || fail "default worktree kept"
! git -C "$dev" rev-parse -q --verify refs/heads/dependabot-7 >/dev/null || fail "default branch kept"
! git -C "$dev" rev-parse -q --verify refs/land-dependabot/7 >/dev/null || fail "the PR's recorded tip kept"
echo "  ok  happy path"

# Run again once main has it: nothing lands, the PR is closed as already on main.
run 7
expect 0 "Already on main"
! grep -q '^land ' "$STUB_LOG" || fail "land ran"
grep -q "^gh pr close 7 --comment Already on main; nothing to land. --delete-branch$" "$STUB_LOG" || fail "PR not closed"
[[ ! -e $wt ]] || fail "default worktree kept"
echo "  ok  already on main"

# Several commits, already on top of origin/main (as after '@dependabot rebase').
git -C "$seed" pull -q --ff-only origin main
z=dependabot/npm_and_yarn/extension/z-3
git -C "$seed" checkout -q -b "$z"
bot_commit d.txt one "Bump z part one"
bot_commit e.txt two "Bump z part two"
git -C "$seed" push -q origin HEAD
git -C "$seed" checkout -q main
z_main=$(git -C "$seed" rev-parse HEAD)
STUB_PR_HEAD=$z run --prepare-only 7
expect 0 "$wt"
[[ $(<"$tmp/out.stdout") == "$wt" ]] || fail "--prepare-only's stdout isn't just the path: $(<"$tmp/out.stdout")"
[[ $(git -C "$wt" rev-parse HEAD~2) == "$z_main" ]] || fail "not two commits on origin/main"
[[ $(git -C "$wt" log --format='%an <%ae>|%cn <%ce>' "$z_main"..HEAD | sort -u) == "Main Person <main@example.com>|Main Person <main@example.com>" ]] ||
  fail "not every commit re-authored"
[[ $(git -C "$wt" log --format=%B "$z_main"..HEAD) != *Signed-off-by* ]] || fail "sign-off kept"
echo "  ok  several commits on top of main"

# Main gets part one some other way, so it turns empty and is dropped; a failed cleanup after
# landing only warns.
echo one >"$seed/d.txt"
echo other >"$seed/f.txt"
git -C "$seed" add -A
git -C "$seed" commit -q -m "part one and more"
git -C "$seed" push -q origin main
part_one=$(git -C "$seed" rev-parse HEAD)
STUB_PR_HEAD=$z STUB_LAND_LITTER=1 run 7
expect 0 "Landed"
grep -q "couldn't remove" "$tmp/out" || fail "no cleanup warning"
git -C "$dev" fetch -q origin
[[ $(git -C "$dev" log -1 --format=%s origin/main) == "Bump z part two" &&
  $(git -C "$dev" log -1 --format=%s origin/main~1) == "part one and more" ]] || fail "empty commit not dropped"
[[ $(git -C "$dev" rev-parse origin/main~1) == "$part_one" ]] || fail "main's own commit rewritten"
cleanup
echo "  ok  empty commit dropped, cleanup failure only warns"

# A rebase conflict aborts cleanly.
git -C "$seed" pull -q --ff-only origin main
git -C "$seed" checkout -q -b dependabot/npm_and_yarn/web/y-2
bot_commit a.txt bumped "Bump y"
git -C "$seed" push -q origin HEAD
git -C "$seed" checkout -q main
echo conflict >"$seed/a.txt"
git -C "$seed" commit -q -am "conflicting a"
git -C "$seed" push -q origin main
STUB_PR_HEAD=dependabot/npm_and_yarn/web/y-2 run 7
expect 1 "conflicts with origin/main in a.txt"
! grep -q '^land ' "$STUB_LOG" || fail "land ran"
[[ ! -d $(git -C "$wt" rev-parse --git-path rebase-merge) && ! -d $(git -C "$wt" rev-parse --git-path rebase-apply) ]] ||
  fail "rebase left in progress"
[[ -z $(git -C "$wt" status --porcelain) ]] || fail "worktree left dirty"
[[ -z $(git -C "$dev" rev-list origin/main..dependabot-7 2>&1) ]] || fail "branch left on the PR's own commits"
cleanup
echo "  ok  rebase conflict"

# Prepared again after main moved, when the rebase changed the PR's patch (main touched a line
# next to it): no false "commits beyond the PR". A commit of its own on top is still refused.
git -C "$seed" pull -q --ff-only origin main
printf '%s\n' 1 2 3 4 5 6 7 8 9 >"$seed/ctx.txt"
git -C "$seed" add -A
git -C "$seed" commit -q -m "ctx"
git -C "$seed" push -q origin main
c=dependabot/uv/backend/minor-and-patch-ctx
git -C "$seed" checkout -q -b "$c"
bot_commit ctx.txt $'1\nTWO\n3\n4\n5\n6\n7\n8\n9' "Bump ctx"
git -C "$seed" push -q origin HEAD
git -C "$seed" checkout -q main
printf '%s\n' 1 2 3 4 FIVE 6 7 8 9 >"$seed/ctx.txt"
git -C "$seed" commit -q -am "near ctx"
git -C "$seed" push -q origin main
STUB_PR_HEAD=$c run --prepare-only 7
expect 0 "$wt"
pid_of() { git -C "$dev" show "$1" | git patch-id | cut -d' ' -f1; }
[[ $(pid_of "origin/$c") != $(pid_of "$(git -C "$wt" rev-parse HEAD)") ]] || fail "the rebase left the patch as it was"
echo moved >"$seed/g.txt"
git -C "$seed" add -A
git -C "$seed" commit -q -m "main moved again"
git -C "$seed" push -q origin main
moved_again=$(git -C "$seed" rev-parse HEAD)
STUB_PR_HEAD=$c run --prepare-only 7
expect 0 "$wt"
[[ $(git -C "$wt" rev-parse HEAD~1) == "$moved_again" ]] || fail "not rebased on the moved main"
echo "  ok  prepared again after main moved"
echo fix >"$wt/fix.txt"
git -C "$wt" add -A
git -C "$wt" commit -q -m "fix after CI"
STUB_PR_HEAD=$c run --prepare-only 7
expect 4 "it has commits beyond the PR; run scripts/land.sh there, or remove the worktree to start over"
cleanup
echo "  ok  a commit of its own still refused"

echo "land-dependabot: all passed"
