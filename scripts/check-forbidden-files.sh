#!/usr/bin/env bash
# Local notes and personal files are fine on disk, but they never belong in history, even
# through `git add -f` past .gitignore.
set -euo pipefail

notes='(^|/)(AGENTS\.md|CLAUDE(\.local)?\.md|PROGRESS\.md|progress\.md|NOTES\.md|\.claude/|\.notes/)'
personal='^(resume/master\.yaml|resume/original\.pdf|resume/import\.local\.yaml|resume/\.import\.lock|resume\.tex|profile\.yaml|preferences\.yaml|secrets/)|(^|/)\.env(\..+)?$|(^|/)\.teky-save-[^/]*\.tmp$|\.pem$'

if [[ "${1:-}" == "--all" ]]; then
  files=$(git ls-files)
else
  files=$(git diff --cached --name-only --diff-filter=ACMR)
fi

if bad=$(grep -E "$notes|$personal" <<<"$files" | grep -vE '(^|/)\.env\.example$'); then
  echo "refusing to commit local-only or personal files:" >&2
  echo "$bad" >&2
  exit 1
fi

if [[ "${1:-}" == "--all" ]] && git log --format=%B | grep -qiE 'co-authored[-]by:.*(claude|anthropic)|generated with \[?claude'; then
  echo "history contains an assistant trailer" >&2
  exit 1
fi
