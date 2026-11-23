#!/usr/bin/env bash
# Lands a Dependabot PR through the merge queue (scripts/land.sh) instead of GitHub's Merge button:
# its commits are rebased onto origin/main in a worktree of their own and re-authored, so main's
# history shows only us, then land.sh runs from there and the PR is closed once main has them.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: scripts/land-dependabot.sh [--author "Name <email>"] [--worktree DIR] [--branch NAME] [--prepare-only] PR

Checks PR is an open Dependabot PR from a dependabot/ branch of this repo into main, rebases its
commits onto origin/main in worktree DIR (default var/worktrees/dependabot-PR) on branch NAME
(default dependabot-PR), re-authoring each and dropping Dependabot's sign-off, then runs that
worktree's scripts/land.sh in the foreground. Once it lands, closes the PR and removes the default
worktree and branch. On a failed land the worktree stays, the PR stays open, and this exits with
land.sh's status. Exits 2 on a refused PR, 1 on a rebase conflict, 3 on trouble that may pass
(gh or fetch failing), 4 on a worktree it won't touch (dirty, not a worktree, commits of its own).

  --author "Name <email>"  author and committer of the landed commits (default: git config
                           user.name and user.email)
  --prepare-only           stop after the rebase and print the worktree path
EOF
}

author="" dir="" branch="" prepare_only=0 pr=""
while (($#)); do
  case "$1" in
    --author) [[ -n ${2:-} ]] || { usage >&2; exit 2; }; author=$2; shift 2 ;;
    --worktree) [[ -n ${2:-} ]] || { usage >&2; exit 2; }; dir=$2; shift 2 ;;
    --branch) [[ -n ${2:-} ]] || { usage >&2; exit 2; }; branch=$2; shift 2 ;;
    --prepare-only) prepare_only=1; shift ;;
    -h | --help) usage; exit 0 ;;
    *)
      [[ -z $pr && $1 =~ ^[0-9]+$ ]] || { usage >&2; exit 2; }
      pr=$1
      shift
      ;;
  esac
done
[[ -n $pr ]] || { usage >&2; exit 2; }

cd "$(dirname "$0")/.."
root=$PWD
refuse() {
  echo "land-dependabot: $*" >&2
  exit 2
}
retry_later() {
  echo "land-dependabot: $*" >&2
  exit 3
}
bad_worktree() {
  echo "land-dependabot: $*" >&2
  exit 4
}

if [[ -z $author ]]; then
  name=$(git config user.name || true) email=$(git config user.email || true)
  [[ -n $name && -n $email ]] || refuse "no git user.name/user.email here; pass --author \"Name <email>\""
  author="$name <$email>"
fi
[[ $author =~ ^([^<>]*[^<> ])\ \<([^<>]+)\>$ ]] || refuse "--author must look like \"Name <email>\""
export GIT_AUTHOR_NAME=${BASH_REMATCH[1]} GIT_AUTHOR_EMAIL=${BASH_REMATCH[2]}
export GIT_COMMITTER_NAME=$GIT_AUTHOR_NAME GIT_COMMITTER_EMAIL=$GIT_AUTHOR_EMAIL

view=$(gh pr view "$pr" --json state,author,headRefName,headRefOid,isCrossRepository,baseRefName,title) ||
  retry_later "couldn't read PR $pr with gh"
IFS=$'\t' read -r state login head head_oid cross base title < <(python3 -I -c '
import json, sys
p = json.load(sys.stdin)
print("\t".join([p["state"], p["author"]["login"], p["headRefName"], p["headRefOid"],
                 str(p["isCrossRepository"]).lower(), p["baseRefName"], p["title"].replace("\t", " ")]))
' <<<"$view") || retry_later "couldn't parse gh's answer for PR $pr"
[[ $state == OPEN ]] || refuse "PR $pr is $state, not open"
[[ $login == app/dependabot || $login == "dependabot[bot]" ]] || refuse "PR $pr is by $login, not Dependabot"
[[ $head == dependabot/* ]] || refuse "PR $pr's branch $head doesn't start with dependabot/"
[[ $cross == false ]] || refuse "PR $pr comes from a fork"
[[ $base == main ]] || refuse "PR $pr targets $base, not main"
# stderr, so that --prepare-only's stdout is only the worktree path.
echo "land-dependabot: PR $pr: $title ($head)" >&2

default_dir=var/worktrees/dependabot-$pr default_branch=dependabot-$pr
dir=${dir:-$default_dir} branch=${branch:-$default_branch}
[[ $dir == /* ]] || dir=$root/$dir
clean_up() {
  [[ $dir == "$root/$default_dir" && $branch == "$default_branch" ]] || return 0
  if ! git worktree remove "$dir" || ! git branch -q -D "$branch"; then
    echo "land-dependabot: couldn't remove worktree $dir or branch $branch; remove them by hand" >&2
  fi
}

git fetch -q origin "+refs/heads/main:refs/remotes/origin/main" "+refs/heads/$head:refs/remotes/origin/$head" ||
  retry_later "couldn't fetch origin main and $head"
# Everything landed gets our name on it, so it has to be exactly what Dependabot pushed.
oid=$(git rev-parse "origin/$head")
[[ $oid == "$head_oid" ]] ||
  refuse "PR $pr's branch moved since gh read it (origin has ${oid:0:12}, the PR ${head_oid:0:12}); try again"
others=$(git log --format='%h %an <%ae>' "origin/main..origin/$head" |
  grep -Ev ' dependabot\[bot\] <[0-9]+\+dependabot\[bot\]@users\.noreply\.github\.com>$' || true)
[[ -z $others ]] || refuse "PR $pr has commits not by Dependabot: ${others//$'\n'/, }"

# refs/land-dependabot/<pr> is the tip this left in a worktree, so a re-run knows those commits are
# the PR's own even after a rebase changed their patches. A tip main has, or no branch still holds
# (land.sh rebased it), is done with.
tip_ref=refs/land-dependabot/$pr
while read -r ref tip; do
  if git merge-base --is-ancestor "$tip" origin/main || [[ -z $(git for-each-ref --contains "$tip" refs/heads) ]]; then
    git update-ref -d "$ref"
  fi
done < <(git for-each-ref --format='%(refname) %(objectname)' refs/land-dependabot/)

if [[ -e $dir ]]; then
  [[ $(git -C "$dir" rev-parse --show-toplevel 2>/dev/null) == "$(cd "$dir" && pwd -P)" ]] ||
    bad_worktree "$dir exists but isn't a worktree"
  [[ -z $(git -C "$dir" status --porcelain) ]] || bad_worktree "worktree $dir is dirty; commit or drop its changes first"
  extra=$(git -C "$dir" rev-list --cherry-pick --right-only "origin/$head...HEAD" ^origin/main \
    --not --glob='refs/land-dependabot/*')
  [[ -z $extra ]] ||
    bad_worktree "worktree $dir: it has commits beyond the PR; run scripts/land.sh there, or remove the worktree to start over"
  git -C "$dir" checkout -q --detach "origin/$head"
else
  mkdir -p "$(dirname "$dir")"
  git worktree add -q --detach "$dir" "origin/$head"
fi
# The work happens on a detached HEAD: the branch only ever gets the re-authored tip, so nothing
# landing from it (a reland of a branch with no land) can carry Dependabot's own commits.
give_up() {
  git -C "$dir" checkout -q -B "$branch" origin/main
  exit 1
}

if ! git -C "$dir" rebase -q --empty=drop origin/main; then
  conflicts=$(git -C "$dir" diff --name-only --diff-filter=U | paste -sd ' ' -)
  git -C "$dir" rebase --abort 2>/dev/null || true
  if [[ -n $conflicts ]]; then
    echo "land-dependabot: PR $pr conflicts with origin/main in $conflicts; Dependabot can rebase it (comment '@dependabot rebase'), then try again" >&2
  else
    echo "land-dependabot: rebasing PR $pr onto origin/main failed (see above)" >&2
  fi
  give_up
fi

# Rewritten with commit-tree rather than amended, so no hooks run and nothing touches a commit of
# main's when the rebase dropped every commit.
parent=$(git -C "$dir" rev-parse origin/main)
while read -r c; do
  parent=$(git -C "$dir" log -1 --format=%B "$c" | sed '/^Signed-off-by: dependabot\[bot\]/d' | git stripspace |
    git -C "$dir" commit-tree "$c^{tree}" -p "$parent" -F -)
done < <(git -C "$dir" rev-list --reverse origin/main..HEAD)
who="$GIT_AUTHOR_NAME <$GIT_AUTHOR_EMAIL>"
bad=$(git -C "$dir" log --format='%h %an <%ae>|%cn <%ce>' "origin/main..$parent" | grep -vF " $who|$who" || true)
if [[ -n $bad ]]; then
  echo "land-dependabot: re-authoring left commits not by $who: ${bad//$'\n'/, }" >&2
  give_up
fi
git -C "$dir" checkout -q -B "$branch" "$parent"
git update-ref "$tip_ref" "$parent"

if [[ $(git -C "$dir" rev-list --count origin/main..HEAD) == 0 ]]; then
  echo "land-dependabot: PR $pr is already on main" >&2
  if ((prepare_only)); then
    echo "$dir"
    exit 0
  fi
  gh pr close "$pr" --comment "Already on main; nothing to land." --delete-branch ||
    echo "land-dependabot: couldn't close PR $pr; close it by hand" >&2
  git update-ref -d "$tip_ref"
  clean_up
  echo "land-dependabot: Already on main, closed PR $pr"
  exit 0
fi

if ((prepare_only)); then
  echo "$dir"
  exit 0
fi

land_rc=0
(cd "$dir" && scripts/land.sh) || land_rc=$?
if ((land_rc != 0)); then
  echo "land-dependabot: land failed (exit $land_rc); PR $pr left open, worktree kept at $dir" >&2
  exit "$land_rc"
fi
sha=$(git -C "$dir" rev-parse --short HEAD)
gh pr close "$pr" --comment "Landed on main as $sha through the merge queue." --delete-branch ||
  echo "land-dependabot: landed, but couldn't close PR $pr; close it by hand" >&2
git update-ref -d "$tip_ref"
clean_up
echo "land-dependabot: Landed PR $pr on main as $sha"
