#!/usr/bin/env bash
# Local agent notes are fine, but they never belong in history.
set -euo pipefail

pattern='(^|/)(AGENTS\.md|CLAUDE(\.local)?\.md|PROGRESS\.md|progress\.md|NOTES\.md|\.claude/)'

if [[ "${1:-}" == "--all" ]]; then
  files=$(git ls-files)
else
  files=$(git diff --cached --name-only --diff-filter=ACMR)
fi

if bad=$(grep -E "$pattern" <<<"$files"); then
  echo "refusing to commit local-only files:" >&2
  echo "$bad" >&2
  exit 1
fi

if [[ "${1:-}" == "--all" ]] && git log --format=%B | grep -qiE 'co-authored[-]by:.*(claude|anthropic)|generated with \[?claude'; then
  echo "history contains an assistant trailer" >&2
  exit 1
fi
