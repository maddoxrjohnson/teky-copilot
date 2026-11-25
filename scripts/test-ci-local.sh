#!/usr/bin/env bash
# Checks that ci-local.sh's two CI shards split a full plan between them: every step in exactly
# one shard, except the backend tests, which both run half of; and when it asks for an extension
# manifest bump.
set -euo pipefail

unset $(git rev-parse --local-env-vars)
cd "$(dirname "$0")/.."

fail() {
  echo "FAIL: $*" >&2
  exit 1
}
steps() { scripts/ci-local.sh --full --plan "$@" | grep '^  '; }

echo "two shards plan every step of a full run exactly once, and both run half the tests"
full=$(steps)
one=$(steps --shard 1/2)
two=$(steps --shard 2/2)
[[ $(grep -c '^  pytest ' <<<"$one") == 1 && $(grep -c '^  pytest ' <<<"$two") == 1 ]] ||
  fail "a shard has no pytest half"
grep -q '^  pytest .*(shard 1/2)' <<<"$one" || fail "shard 1's pytest isn't its half: $one"
grep -q '^  pytest .*(shard 2/2)' <<<"$two" || fail "shard 2's pytest isn't its half: $two"
diff <(grep -v '^  pytest ' <<<"$full" | sort) <(grep -hv '^  pytest ' <(echo "$one") <(echo "$two") | sort) ||
  fail "the shards together aren't the full plan"
dupes=$(grep -hv '^  pytest ' <(echo "$one") <(echo "$two") | sort | uniq -d)
[[ -z $dupes ]] || fail "in both shards: $dupes"
grep -q '^  hygiene ' <<<"$one" || fail "hygiene isn't in shard 1"
grep -q '^  images ' <<<"$two" || fail "images aren't in shard 2"

echo "one shard of one is the whole run"
[[ $(steps --shard 1/1 | grep -v '^  pytest ') == $(grep -v '^  pytest ' <<<"$full") ]] ||
  fail "--shard 1/1 isn't the full plan"

echo "no --shard plans as before"
scripts/ci-local.sh --full --plan | grep -q '(shard' && fail "an unsharded plan mentions a shard"

echo "a shard with nothing to run says so, and only then"
# A commit that changes only web/, made in a throwaway object store so the repo gets no objects.
objects=$(mktemp -d)
trap 'rm -rf "$objects"' EXIT
repo_objects=$(git rev-parse --path-format=absolute --git-path objects)
web_only=$(
  export GIT_ALTERNATE_OBJECT_DIRECTORIES=$repo_objects GIT_OBJECT_DIRECTORY=$objects GIT_INDEX_FILE=$objects/index
  # CI runners have no git identity.
  export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
  git read-tree HEAD
  blob=$(echo "export {};" | git hash-object -w --stdin)
  git update-index --add --cacheinfo "100644,$blob,web/src/test-ci-local.ts"
  echo test | git commit-tree "$(git write-tree)" -p HEAD
)
plan_of() {
  GIT_ALTERNATE_OBJECT_DIRECTORIES=$repo_objects GIT_OBJECT_DIRECTORY=$objects scripts/ci-local.sh --plan "$@" "HEAD..$web_only"
}
plan_of --shard 1/2 | grep -q '^  web ' || fail "a web change doesn't plan web checks in shard 1"
[[ $(plan_of --shard 2/2 | grep -c '^  ') == 1 ]] || fail "shard 2 of a web change: $(plan_of --shard 2/2)"
plan_of --shard 2/2 | grep -q '^  nothing ' || fail "shard 2 of a web change doesn't say it has nothing"
plan_of --shard 1/2 | grep -q '^  nothing ' && fail "shard 1 says it has nothing"
plan_of | grep -q '^  nothing ' && fail "an unsharded plan says it has nothing"
steps --shard 2/2 | grep -q '^  nothing ' && fail "a full shard 2 says it has nothing"

echo "only an extension change that ships asks for a manifest bump"
# A commit replacing one file, in the same throwaway object store.
commit_with() {
  export GIT_ALTERNATE_OBJECT_DIRECTORIES=$repo_objects GIT_OBJECT_DIRECTORY=$objects GIT_INDEX_FILE=$objects/index
  export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
  git read-tree HEAD
  blob=$(git hash-object -w --stdin)
  git update-index --add --cacheinfo "100644,$blob,$1"
  echo test | git commit-tree "$(git write-tree)" -p HEAD
}
bumps() {
  local plan
  # Captured first: grep -q stops reading early, and under pipefail that fails the pipe.
  plan=$(GIT_ALTERNATE_OBJECT_DIRECTORIES=$repo_objects GIT_OBJECT_DIRECTORY=$objects scripts/ci-local.sh --plan "HEAD..$1")
  grep -q 'extension version bumped' <<<"$plan"
}
dev_only=$(sed 's/"eslint": "[^"]*"/"eslint": "^99.0.0"/' extension/package.json | commit_with extension/package.json)
bumps "$dev_only" && fail "a devDependencies-only bump asks for a manifest bump"
lock_only=$( (cat extension/pnpm-lock.yaml; echo "# test") | commit_with extension/pnpm-lock.yaml)
bumps "$lock_only" && fail "a lockfile-only change with no runtime dependencies asks for a manifest bump"
runtime=$(sed 's/"devDependencies": {/"dependencies": {"left-pad": "^1.3.0"}, "devDependencies": {/' extension/package.json |
  commit_with extension/package.json)
bumps "$runtime" || fail "adding a runtime dependency doesn't ask for a manifest bump"
src=$( (cat extension/src/page/listing.ts; echo "// test") | commit_with extension/src/page/listing.ts)
bumps "$src" || fail "a source change doesn't ask for a manifest bump"

echo "bad shards are usage errors"
for bad in 0/2 3/2 1 x/2 1/0 ""; do
  status=0
  scripts/ci-local.sh --plan --shard "$bad" >/dev/null 2>&1 || status=$?
  [[ $status == 2 ]] || fail "--shard '$bad' exited $status"
done
status=0
scripts/ci-local.sh --plan --shard >/dev/null 2>&1 || status=$?
[[ $status == 2 ]] || fail "--shard without a value exited $status"

echo "ci-local plans: all passed"
