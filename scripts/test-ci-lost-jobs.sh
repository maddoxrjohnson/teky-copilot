#!/usr/bin/env bash
# Runs scripts/ci-lost-jobs.py on hand-written jobs JSON, shaped like GitHub's
# actions/runs/<id>/jobs answer, and with a stub gh for the API path.
set -euo pipefail

cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" >&2
  exit 1
}
check() {
  status=0
  python3 -I "$src/scripts/ci-lost-jobs.py" "$@" >"$tmp/out" 2>&1 || status=$?
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  [[ $(cat "$tmp/out") == "$2" ]] || fail "printed '$(cat "$tmp/out")', expected '$2'"
}
# job ID CONCLUSION RUNNER STEP_CONCLUSION...: one job, each step concluding as given ("null" for
# a step the runner never finished).
job() {
  local id=$1 conclusion=$2 runner=$3 steps="" n=0 c st
  shift 3
  for c in "$@"; do
    n=$((n + 1))
    [[ $c == null ]] && st=in_progress || st=completed
    [[ $c == null ]] || c="\"$c\""
    steps+="${steps:+,}{\"name\":\"step $n\",\"number\":$n,\"status\":\"$st\",\"conclusion\":$c}"
  done
  printf '{"id":%s,"name":"checks (%s)","status":"completed","conclusion":"%s","runner_name":"%s","steps":[%s]}' \
    "$id" "$id" "$conclusion" "$runner" "$steps"
}
jobs() {
  local IFS=,
  echo "{\"total_count\":$#,\"jobs\":[$*]}" >"$tmp/jobs.json"
}

echo "a lost runner: its job failed with a step left in progress, so it is rerun"
jobs "$(job 1 success mac-mini success success)" "$(job 2 failure gaming-pc success null)"
check --json "$tmp/jobs.json"
expect 0 "2 gaming-pc"

echo "a runner shut down mid-job: a cancelled step, no failed one"
jobs "$(job 1 failure gaming-pc success cancelled cancelled)" "$(job 2 success mac-mini success)"
check --json "$tmp/jobs.json"
expect 0 "1 gaming-pc"

echo "both shards lost"
jobs "$(job 1 failure gaming-pc success null)" "$(job 2 cancelled "" success cancelled)"
check --json "$tmp/jobs.json"
expect 0 $'1 gaming-pc\n2 unknown'

echo "a test failure is not a lost runner"
jobs "$(job 1 failure mac-mini success failure skipped)" "$(job 2 success gaming-pc success)"
check --json "$tmp/jobs.json"
expect 1 ""

echo "one shard lost and one failing a test: a real failure"
jobs "$(job 1 failure gaming-pc success null)" "$(job 2 failure mac-mini success failure)"
check --json "$tmp/jobs.json"
expect 1 "1 gaming-pc"

echo "a timed-out job is a real failure"
jobs "$(job 1 timed_out mac-mini success cancelled)"
check --json "$tmp/jobs.json"
expect 1 ""

echo "no red job: nothing to rerun"
jobs "$(job 1 success mac-mini success)" "$(job 2 skipped "" )"
check --json "$tmp/jobs.json"
expect 1 ""

echo "unreadable jobs and bad arguments exit 2"
echo '{"jobs": 3}' >"$tmp/jobs.json"
check --json "$tmp/jobs.json"
[[ $status == 2 ]] || fail "bad JSON exited $status"
check --json "$tmp/missing.json"
[[ $status == 2 ]] || fail "a missing file exited $status"
check not-a-run
[[ $status == 2 ]] || fail "a bad run id exited $status"

echo "a run id goes to gh's jobs API for the latest attempt"
mkdir -p "$tmp/bin"
jobs "$(job 7 failure gaming-pc null)"
cat >"$tmp/bin/gh" <<EOF
#!/usr/bin/env bash
echo "\$*" >"$tmp/gh-args"
[[ -z \${STUB_GH_DOWN:-} ]] || exit 1
cat "$tmp/jobs.json"
EOF
chmod +x "$tmp/bin/gh"
PATH="$tmp/bin:$PATH" check 42
expect 0 "7 gaming-pc"
[[ $(cat "$tmp/gh-args") == "api repos/{owner}/{repo}/actions/runs/42/jobs?filter=latest&per_page=100" ]] ||
  fail "gh asked for $(cat "$tmp/gh-args")"
STUB_GH_DOWN=1 PATH="$tmp/bin:$PATH" check 42
[[ $status == 2 ]] || fail "gh failing exited $status"

echo "ci-lost-jobs: all passed"
