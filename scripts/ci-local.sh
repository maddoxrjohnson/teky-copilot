#!/usr/bin/env bash
# Runs the jobs in .github/workflows locally (Actions is off for this repo), picking them by
# what changed. Default: working tree and commits since origin/main. See docs/self-hosting.md "Local CI".
set -uo pipefail

usage() {
  cat <<'EOF'
usage: scripts/ci-local.sh [--fast | --full] [--plan] [--shard I/N] [<git range>]

  (default)  checks for the changed areas; scoped backend tests, or the full suite when a
             change can reach everything (conftest, migrations, config, unmapped files);
             both e2e suites when web/ or extension/ changed
  --fast     what the pre-push hook runs: lint, types and tests for the changed areas, minus
             browser and LaTeX tests (~2 min for all the rest); no builds, e2e or audits
  --full     every job: full backend suite, web and extension builds, both e2e suites,
             audits, image builds and gitleaks over all history
  --plan     print the plan and exit; a shard with no steps prints a "  nothing" line
  --shard I/N  run only shard I of N (CI's matrix): the backend tests are split item by item
             across all N; shard 1 also runs hygiene, lint, web, extension and e2e, shard N
             the script tests, audits and images
  <range>    e.g. origin/main..HEAD or HEAD~3 (anything `git diff --name-only` takes)

  TEKY_CI_DB  database name the tests derive <name>_test from (default teky_fix)
  TEKY_TEST_WORKERS  run the backend tests on this many pytest-xdist workers (default: one
             process; WSL keeps it that way for memory)
EOF
}

mode=default plan_only=0 range="" shard="" shard_i=1 shard_n=1
while (($#)); do
  case "$1" in
    --fast) mode=fast ;;
    --full) mode=full ;;
    --plan) plan_only=1 ;;
    --shard)
      shard=${2:--}
      shift
      ;;
    --shard=*) shard=${1#--shard=} ;;
    -h | --help) usage; exit 0 ;;
    -*) usage >&2; exit 2 ;;
    *) range=$1 ;;
  esac
  shift
done
if [[ -n $shard ]]; then
  if [[ ! $shard =~ ^([0-9]+)/([0-9]+)$ ]] || ((BASH_REMATCH[1] < 1 || BASH_REMATCH[1] > BASH_REMATCH[2])); then
    usage >&2
    exit 2
  fi
  shard_i=$((10#${BASH_REMATCH[1]})) shard_n=$((10#${BASH_REMATCH[2]}))
fi
# in_first: the steps shard 1 runs; in_last: the ones shard N runs. Without --shard both are this run's.
in_first() { ((shard_i == 1)); }
in_last() { ((shard_i == shard_n)); }

root=$(git rev-parse --show-toplevel)
cd "$root" || exit 2
export PATH="$HOME/.local/bin:$PATH"

# scripts/land.sh has CI test the exact sha before main moves to it; the hook needn't redo that.
# land.sh names its run, because GitHub's filtered run list lags a run's finish by a few seconds.
ci_passed() {
  local n
  if [[ ${TEKY_LAND_RUN:-} =~ ^[0-9]+$ ]]; then
    n=$(timeout 20 gh api "repos/{owner}/{repo}/actions/runs/$TEKY_LAND_RUN" \
      --jq '"\(.path) \(.head_sha) \(.conclusion)"' 2>/dev/null) || n=""
    [[ $n == ".github/workflows/ci.yml $1 success" ]] && return 0
  fi
  n=$(timeout 20 gh api "repos/{owner}/{repo}/actions/workflows/ci.yml/runs?head_sha=$1&status=success&per_page=1" \
    --jq .total_count 2>/dev/null) || return 1
  [[ $n =~ ^[0-9]+$ ]] && ((n > 0))
}
if [[ $mode == fast && -z "$range" && -n "${PRE_COMMIT_TO_REF:-}" ]] && ci_passed "$PRE_COMMIT_TO_REF"; then
  echo "ci-local: CI already passed on ${PRE_COMMIT_TO_REF:0:12}; nothing to rerun"
  exit 0
fi

# The two ends the change is measured between; an empty new_ref is the working tree.
if [[ -n "$range" ]]; then
  files=$(git diff --name-only "$range") || exit 2
  log_range=$range
  if [[ $range == *..* ]]; then
    old_ref=${range%%..*} new_ref=${range##*..}
    new_ref=${new_ref#.}
    new_ref=${new_ref:-HEAD}
  else
    old_ref=$range new_ref=""
  fi
elif [[ -n "${PRE_COMMIT_FROM_REF:-}" && -n "${PRE_COMMIT_TO_REF:-}" ]]; then
  # Set by pre-commit's pre-push stage: exactly what is being pushed.
  files=$(git diff --name-only "$PRE_COMMIT_FROM_REF" "$PRE_COMMIT_TO_REF") || exit 2
  log_range="$PRE_COMMIT_FROM_REF..$PRE_COMMIT_TO_REF"
  old_ref=$PRE_COMMIT_FROM_REF new_ref=$PRE_COMMIT_TO_REF
else
  upstream=origin/main
  git rev-parse -q --verify "$upstream" >/dev/null || upstream=main
  base=$(git merge-base "$upstream" HEAD) || exit 2
  files=$(git diff --name-only "$base"; git ls-files --others --exclude-standard)
  log_range="$base..HEAD"
  old_ref=$base new_ref=""
fi
files=$(sort -u <<<"$files" | sed '/^$/d')

declare -A why=()
declare -A tests=()
note() { [[ -n "${why[$1]:-}" ]] || why[$1]=$2; }
full_suite() { note backend_full "$1"; }

while IFS= read -r f; do
  [[ -n "$f" ]] || continue
  case "$f" in
    backend/src/teky/*)
      note backend_lint "$f"
      note openapi "$f"
      rel=${f#backend/src/teky/}
      case "$rel" in
        api/*) tests[tests/api]=1; tests[tests/security]=1 ;;
        # extension/test/parity.test.ts loads extract_fields.js and the scripts it injects with it
        apply/*.js) tests[tests/apply]=1; note extension "$f (parity with extension/src/page/extract.ts)" ;;
        apply/*) tests[tests/apply]=1 ;;
        ats/*) tests[tests/ats]=1 ;;
        domain/*) tests[tests/domain]=1; tests[tests/services]=1 ;;
        ingest/*) tests[tests/ingest]=1; tests[tests/worker]=1 ;;
        llm/*) tests[tests/llm]=1 ;;
        network/*) tests[tests/network]=1 ;;
        observability/*) tests[tests/observability]=1 ;;
        resume/*) tests[tests/resume]=1 ;;
        services/*) tests[tests/services]=1; tests[tests/api]=1 ;;
        worker/*) tests[tests/worker]=1 ;;
        redaction.py) tests[tests/security]=1 ;;
        preferences.py) tests[tests/test_preferences.py]=1 ;;
        cli.py) tests[tests/test_cli.py]=1 ;;
        http.py) tests[tests/ats]=1; tests[tests/network]=1 ;;
        *) full_suite "$f" ;;
      esac
      ;;
    backend/tests/conftest.py | backend/tests/fixtures/*) note backend_lint "$f"; full_suite "$f" ;;
    backend/tests/test_*.py) note backend_lint "$f"; tests[${f#backend/}]=1 ;;
    backend/tests/*/*)
      note backend_lint "$f"
      pkg=${f#backend/tests/}
      tests[tests/${pkg%%/*}]=1
      ;;
    backend/Dockerfile | backend/.dockerignore) note images "$f" ;;
    backend/pyproject.toml | backend/uv.lock) note backend_lint "$f"; note audit_python "$f"; full_suite "$f" ;;
    backend/*) note backend_lint "$f"; full_suite "$f" ;;
    resume/*) tests[tests/resume]=1; tests[tests/api]=1; note images "$f" ;;
    profile.example.yaml | preferences.example.yaml) full_suite "$f"; note e2e "$f" ;;
    web/openapi.json) note openapi "$f"; note web "$f"; note e2e "$f" ;;
    web/Dockerfile | web/.dockerignore) note images "$f" ;;
    web/e2e/* | web/playwright.config.ts) note web "$f"; note e2e "$f" ;;
    web/package.json | web/pnpm-lock.yaml | web/pnpm-workspace.yaml) note web "$f"; note e2e "$f"; note audit_node "$f" ;;
    web/*) note web "$f"; note e2e "$f" ;;
    extension/e2e/* | extension/playwright.config.ts) note extension "$f"; note e2e "$f" ;;
    extension/package.json | extension/pnpm-lock.yaml | extension/pnpm-workspace.yaml) note extension "$f"; note e2e "$f"; note audit_node "$f"; note images "$f" ;;
    extension/*) note extension "$f"; note e2e "$f"; note images "$f" ;;
    scripts/check-openapi.sh) note openapi "$f" ;;
    scripts/e2e-api.sh) note e2e "$f" ;;
    scripts/land.sh | scripts/ci-local.sh | scripts/land-ledger.py | scripts/test-land.sh | scripts/land-status.sh | scripts/land-status.py | scripts/test-land-status.sh | scripts/lane-next.py | scripts/lane-ledger.py | scripts/review-tier.py | scripts/ci-lost-jobs.py | scripts/test-ci-lost-jobs.sh | scripts/test-ci-local.sh) note land "$f" ;;
    scripts/harness.sh | scripts/test-harness.sh | scripts/practice.sh) note harness "$f" ;;
    scripts/land-dependabot.sh | scripts/test-land-dependabot.sh) note land_dependabot "$f" ;;
    scripts/harness-setup.sh | scripts/test-harness-setup.sh) note harness_setup "$f" ;;
    compose.prod.yaml | deploy/* | scripts/check-image-files.sh | scripts/test-backup.sh | scripts/test-auto-update.sh | scripts/promote-live.sh | scripts/test-promote-live.sh | scripts/hosted-stops.sh | scripts/test-hosted-stops.sh | scripts/soak-check.py | scripts/test-soak-check.sh | scripts/lane-digest.py | scripts/test-lane-digest.sh | scripts/test-fresh-start.sh | scripts/test-restore.sh) note images "$f" ;;
  esac
done <<<"$files"

[[ -n "${why[backend_full]:-}" ]] && tests=()

if [[ $mode == full ]]; then
  for job in backend_lint openapi backend_full web extension e2e audit_python audit_node land land_dependabot harness harness_setup images; do
    note "$job" "--full"
  done
  tests=()
fi

# Browser and LaTeX tests are ~140 of the suite's tests but nearly all of its 23 minutes, so
# without them even "everything" runs in about two.
skipped=()
if [[ $mode == fast ]]; then
  [[ -n "${why[backend_full]:-}${tests[*]}" ]] && skipped+=("browser and LaTeX tests")
  [[ -n "${why[e2e]:-}" ]] && skipped+=("e2e (${why[e2e]})")
  [[ -n "${why[images]:-}" ]] && skipped+=("image builds (${why[images]})")
  [[ -n "${why[audit_python]:-}${why[audit_node]:-}" ]] && skipped+=("dependency audits")
  unset 'why[e2e]' 'why[images]' 'why[audit_python]' 'why[audit_node]'
fi

if ! in_first; then
  unset 'why[backend_lint]' 'why[openapi]' 'why[web]' 'why[extension]' 'why[e2e]'
fi
if ! in_last; then
  unset 'why[audit_python]' 'why[audit_node]' 'why[land]' 'why[harness]' 'why[land_dependabot]' \
    'why[harness_setup]' 'why[images]'
fi

test_paths=$(printf '%s\n' "${!tests[@]}" | sed '/^$/d' | sort)
pytest_marks=()
[[ $mode == fast ]] && pytest_marks=(-m "not browser and not tectonic")

# Paired extensions learn of an update only from a new manifest version.
extension_shipped() {
  grep -qE '^extension/(src/|public/|build\.mjs$)' <<<"$files" && return 0
  grep -qE '^extension/(package\.json|pnpm-lock\.yaml)$' <<<"$files" || return 1
  # The bundle holds only src/ and runtime dependencies; dev tools (eslint, vitest) never ship.
  has_runtime_deps "$old_ref" || has_runtime_deps "$new_ref"
}
has_runtime_deps() {
  local package=extension/package.json json
  json=$(if [[ -n "$1" ]]; then git show "$1:$package" 2>/dev/null; else cat "$package"; fi | tr -d ' \t\r\n')
  [[ $json == *'"dependencies":{"'* ]]
}
manifest_version() {
  local manifest=extension/public/manifest.json
  { if [[ -n "$1" ]]; then git show "$1:$manifest" 2>/dev/null; else cat "$manifest"; fi; } |
    sed -n 's/^ *"version": *"\([^"]*\)".*/\1/p' | head -n 1
}
check_extension_version() {
  local old new
  old=$(manifest_version "$old_ref")
  new=$(manifest_version "$new_ref")
  # Higher, not just different: Chrome and the update notice both compare versions.
  if [[ "$old" != "$new" && $(printf '%s\n' "$old" "$new" | sort -V | tail -n 1) == "$new" ]]; then
    return 0
  fi
  echo "the extension changed: bump \"version\" in extension/public/manifest.json higher than ${old:-none} (now ${new:-none})" >&2
  return 1
}

n_files=$(grep -c . <<<"$files")
echo "ci-local ($mode${shard:+, shard $shard}): $n_files changed file(s) in ${range:-$log_range}"
echo "plan:"
in_first && echo "  hygiene        forbidden files, assistant trailers, gitleaks ($([[ $mode == full ]] && echo "all history" || echo "$log_range"))"
in_first && extension_shipped && echo "  hygiene        extension version bumped  <- the shipped extension changed"
[[ -n "${why[backend_lint]:-}" ]] && echo "  backend        ruff format --check, ruff check, mypy  <- ${why[backend_lint]}"
[[ -n "${why[openapi]:-}" ]] && echo "  openapi        scripts/check-openapi.sh  <- ${why[openapi]}"
part=${shard:+ (shard $shard)}
if [[ -n "${why[backend_full]:-}" && $mode == fast ]]; then
  echo "  pytest         all tests but browser/tectonic (~2 min)$part  <- ${why[backend_full]}"
elif [[ -n "${why[backend_full]:-}" ]]; then
  echo "  pytest         full suite (~23 min)$part  <- ${why[backend_full]}"
elif [[ -n "$test_paths" ]]; then
  echo "  pytest         $(tr '\n' ' ' <<<"$test_paths")${pytest_marks[*]:+(not browser/tectonic)}$part"
fi
[[ -n "${why[web]:-}" ]] && echo "  web            format:check, lint, typecheck, test$([[ $mode == full ]] && echo ", build")  <- ${why[web]}"
[[ -n "${why[extension]:-}" ]] && echo "  extension      format:check, lint, typecheck, test$([[ $mode == full ]] && echo ", build")  <- ${why[extension]}"
[[ -n "${why[e2e]:-}" ]] && echo "  e2e            web and extension Playwright suites  <- ${why[e2e]}"
[[ -n "${why[audit_python]:-}" ]] && echo "  audit          pip-audit on backend/uv.lock  <- ${why[audit_python]}"
[[ -n "${why[audit_node]:-}" ]] && echo "  audit          pnpm audit --audit-level high  <- ${why[audit_node]}"
[[ -n "${why[land]:-}" ]] && echo "  land           scripts/test-land.sh, scripts/test-land-status.sh, scripts/test-ci-lost-jobs.sh, scripts/test-ci-local.sh  <- ${why[land]}"
[[ -n "${why[harness]:-}" ]] && echo "  harness        scripts/test-harness.sh  <- ${why[harness]}"
[[ -n "${why[land_dependabot]:-}" ]] && echo "  dependabot     scripts/test-land-dependabot.sh  <- ${why[land_dependabot]}"
[[ -n "${why[harness_setup]:-}" ]] && echo "  harness setup  scripts/test-harness-setup.sh  <- ${why[harness_setup]}"
[[ -n "${why[images]:-}" ]] && echo "  images         compose.prod.yaml config, docker build backend and web, image file check, backup round trip, auto-update, promote-live, soak check, lane digest, fresh start, restore failures  <- ${why[images]}"
in_first && for s in "${skipped[@]}"; do echo "  skipped        $s"; done
in_first && [[ $mode == full ]] && echo "  not run        CodeQL (needs GitHub; run the codeql workflow by hand)"
# CI skips a shard's setup on this line. Only shard 1 always has a step (hygiene).
in_first || [[ -n "${!why[*]}$test_paths" ]] || echo "  nothing        no steps in this shard"
((plan_only)) && exit 0

# One local test run at a time across the checkout and every lane worktree (WSL memory). A pytest
# run on its own takes the same lock in conftest.py; under this script it sees the variable.
test_lock=$HOME/.cache/teky/test.lock
mkdir -p "${test_lock%/*}"
exec 9<>"$test_lock"
if ! flock -n 9; then
  echo "waiting for the local test lock ($test_lock), held by $(cat "$test_lock")"
  flock 9
fi
printf 'pid %s in %s since %s: ci-local.sh %s\n' "$$" "$root" "$(date +%T)" "$*" >"$test_lock"
export TEKY_TEST_LOCK_HELD=1

# A lane worktree (.claude/worktrees/<lane>) gets its own e2e databases; pytest names its own.
lane=""
if [[ $(basename "$(dirname "$root")") == worktrees && $(basename "$(dirname "$(dirname "$root")")") == .claude ]]; then
  lane=$(basename "$root" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/_/g; s/^_+|_+$//g')
fi

failed=()
summary=()
step() {
  local name=$1
  shift
  echo
  echo "==> $name"
  local start=$SECONDS
  # Steps don't inherit the lock, so a server one leaves running can't hold it.
  "$@" 9>&-
  local status=$?
  local took=$((SECONDS - start))
  if ((status == 0)); then
    summary+=("ok    ${took}s  $name")
  else
    summary+=("FAIL  ${took}s  $name (exit $status)")
    failed+=("$name")
  fi
}
in_dir() { (cd "$1" && shift && "$@"); }

env_file=$root/.env
if [[ ! -f "$env_file" ]]; then
  # A worktree has no .env of its own; the main checkout's sits beside the shared .git.
  env_file="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")/.env"
fi
db_base() {
  local url
  url=$(grep '^TEKY_DATABASE_URL=' "$env_file" 2>/dev/null | cut -d= -f2-)
  if [[ -z "$url" ]]; then
    echo "no TEKY_DATABASE_URL in $env_file" >&2
    return 1
  fi
  echo "${url%/*}"
}

gitleaks_run() {
  local args=(git --redact --no-banner)
  [[ $mode == full ]] || args+=(--log-opts="$log_range")
  if command -v gitleaks >/dev/null; then
    gitleaks "${args[@]}" .
  elif command -v docker >/dev/null; then
    # A worktree's .git points into the main checkout's, so that has to be mounted too.
    local common
    common=$(git rev-parse --path-format=absolute --git-common-dir)
    docker run --rm --user "$(id -u):$(id -g)" -v "$root:$root" -v "$common:$common" -w "$root" \
      ghcr.io/gitleaks/gitleaks:v8.28.0 "${args[@]}" "$root"
  else
    echo "gitleaks not found (install it or Docker)" >&2
    return 1
  fi
}

pytest_run() {
  local base
  base=$(db_base) || return 1
  (
    cd backend || exit 1
    export TEKY_DATABASE_URL="$base/${TEKY_CI_DB:-teky_fix}"
    export TEKY_TEST_DB=1
    if [[ $mode != fast ]]; then
      export TEKY_REQUIRE_BROWSER=1
      export LD_LIBRARY_PATH="$HOME/.cache/teky-libs/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    fi
    local workers=()
    [[ ${TEKY_TEST_WORKERS:-1} -gt 1 ]] && workers=(-n "$TEKY_TEST_WORKERS" --dist worksteal)
    local marker=""
    if [[ -n $shard ]]; then
      export TEKY_TEST_SHARD=$shard
      marker=$(mktemp)
      export TEKY_TEST_SHARD_DESELECTED=$marker
    fi
    uv run --frozen pytest -q "${workers[@]}" "${pytest_marks[@]}" "$@"
    local status=$?
    # A scoped run of a few tests can leave a shard none (pytest's exit 5). conftest.py marks when
    # the split left tests out; with no mark, nothing was selected at all, which stays a failure.
    if [[ $status == 5 && -n $marker && -s $marker ]]; then
      echo "ci-local: the other shard runs these tests"
      status=0
    fi
    [[ -z $marker ]] || rm -f "$marker"
    exit $status
  )
}

e2e_run() {
  local base
  base=$(db_base) || return 1
  (
    cd "$1" || exit 1
    export E2E_DATABASE_URL="$base/$2${lane:+_$lane}"
    export LD_LIBRARY_PATH="$HOME/.cache/teky-libs/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    pnpm e2e
  )
}

pip_audit() {
  local req
  req=$(mktemp)
  (cd backend && uv export --frozen --no-emit-project -o "$req" >/dev/null) &&
    uvx pip-audit --disable-pip --require-hashes -r "$req"
  local status=$?
  rm -f "$req"
  return $status
}

node_checks() {
  local dir=$1
  step "$dir: install" in_dir "$dir" pnpm install --frozen-lockfile --prefer-offline --reporter=silent
  step "$dir: format:check" in_dir "$dir" pnpm format:check
  step "$dir: lint" in_dir "$dir" pnpm lint
  step "$dir: typecheck" in_dir "$dir" pnpm typecheck
  # Two workers: with more, single tests time out at their 5 s limit after the backend run.
  step "$dir: test" in_dir "$dir" pnpm test --maxWorkers=2
  [[ $mode == full ]] && step "$dir: build" in_dir "$dir" pnpm build
}

started=$SECONDS

if in_first; then
  step "hygiene: forbidden files" scripts/check-forbidden-files.sh --all
  step "hygiene: gitleaks" gitleaks_run
  extension_shipped && step "hygiene: extension version" check_extension_version
fi

if [[ -n "${why[backend_lint]:-}${why[openapi]:-}${why[backend_full]:-}$test_paths" ]]; then
  step "backend: uv sync" in_dir backend uv sync --frozen --quiet
fi
if [[ -n "${why[backend_lint]:-}" ]]; then
  step "backend: ruff format --check" in_dir backend uv run --frozen ruff format --check .
  step "backend: ruff check" in_dir backend uv run --frozen ruff check .
  step "backend: mypy" in_dir backend uv run --frozen mypy
fi
[[ -n "${why[openapi]:-}" ]] && step "backend: check-openapi" scripts/check-openapi.sh
if [[ -n "${why[backend_full]:-}" ]]; then
  step "backend: pytest (all${pytest_marks[*]:+, $mode}${shard:+, shard $shard})" pytest_run
elif [[ -n "$test_paths" ]]; then
  mapfile -t paths <<<"$test_paths"
  step "backend: pytest ${paths[*]}${shard:+ (shard $shard)}" pytest_run "${paths[@]}"
fi

[[ -n "${why[web]:-}" ]] && node_checks web
[[ -n "${why[extension]:-}" ]] && node_checks extension

if [[ -n "${why[e2e]:-}" ]]; then
  [[ -n "${why[web]:-}" ]] || step "web: install" in_dir web pnpm install --frozen-lockfile --prefer-offline --reporter=silent
  [[ -n "${why[extension]:-}" ]] || step "extension: install" in_dir extension pnpm install --frozen-lockfile --prefer-offline --reporter=silent
  [[ $mode == full ]] || step "extension: build" in_dir extension pnpm build
  step "web: e2e" e2e_run web teky_e2e
  step "extension: e2e" e2e_run extension teky_extension_e2e
fi

[[ -n "${why[land]:-}" ]] && step "land: merge queue" scripts/test-land.sh
[[ -n "${why[land]:-}" ]] && step "land: status" scripts/test-land-status.sh
[[ -n "${why[land]:-}" ]] && step "land: lost CI runners" scripts/test-ci-lost-jobs.sh
[[ -n "${why[land]:-}" ]] && step "land: CI shards" scripts/test-ci-local.sh
[[ -n "${why[harness]:-}" ]] && step "harness: VM lock" scripts/test-harness.sh
[[ -n "${why[land_dependabot]:-}" ]] && step "land: dependabot PRs" scripts/test-land-dependabot.sh
[[ -n "${why[harness_setup]:-}" ]] && step "harness: setup staging" scripts/test-harness-setup.sh
[[ -n "${why[audit_python]:-}" ]] && step "audit: pip-audit" pip_audit
if [[ -n "${why[audit_node]:-}" ]]; then
  step "audit: web" in_dir web pnpm audit --audit-level high
  step "audit: extension" in_dir extension pnpm audit --audit-level high
fi

if [[ -n "${why[images]:-}" ]]; then
  step "images: compose.prod.yaml" docker compose --env-file deploy/env.example -f compose.prod.yaml config -q
  step "images: backend" docker buildx build --load -t teky-ci-backend --build-context resume=./resume --build-context extension=./extension backend
  step "images: web" docker buildx build --load -t teky-ci-web --build-context extension=./extension web
  step "images: no personal files" scripts/check-image-files.sh teky-ci-backend teky-ci-web
  step "images: backup round trip" scripts/test-backup.sh
  step "images: auto-update" scripts/test-auto-update.sh
  step "images: promote-live" scripts/test-promote-live.sh
  step "images: hosted-stops" scripts/test-hosted-stops.sh
  step "images: soak check" scripts/test-soak-check.sh
  step "images: lane digest" scripts/test-lane-digest.sh
  step "images: fresh start" scripts/test-fresh-start.sh
  step "images: restore failures" scripts/test-restore.sh
fi

echo
echo "summary ($((SECONDS - started))s):"
printf '  %s\n' "${summary[@]}"
if ((${#failed[@]})); then
  echo "ci-local: ${#failed[@]} failed" >&2
  exit 1
fi
echo "ci-local: all passed"
