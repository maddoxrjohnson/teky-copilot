#!/usr/bin/env bash
# Runs scripts/harness-setup.sh's WSL half in a throwaway repo, with stub ssh (keeps what would go
# to the VM) and pg_restore (prints a resume_versions COPY), checking which resume files it sends.
set -euo pipefail

unset $(git rev-parse --local-env-vars)
cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export TEKY_HARNESS_SSH=stub-host STUB_SENT=$tmp/sent
export PATH="$tmp/bin:$PATH"
mkdir -p "$tmp/bin"

cat >"$tmp/bin/ssh" <<'EOF'
#!/usr/bin/env bash
rm -rf "$STUB_SENT"
mkdir -p "$STUB_SENT"
tar -xz -C "$STUB_SENT"
EOF
cat >"$tmp/bin/pg_restore" <<'EOF'
#!/usr/bin/env bash
[[ "$*" == "-a -t resume_versions -f -" ]] || { echo "pg_restore $*" >&2; exit 1; }
cat >/dev/null
[[ -z ${STUB_RESTORE_FAIL:-} ]] || { echo "pg_restore: input file is too short" >&2; exit 1; }
printf 'COPY public.resume_versions (id, tex_source, pdf_path) FROM stdin;\n'
printf '1\t\\href{https://example.com/decoy.pdf}\t/home/someone/teky/var/artifacts/resumes/aaa.pdf\n'
printf '2\t\t/data/artifacts/resumes/original-bbb.pdf\n'
printf '3\tx\t\\N\n'
printf '4\tx\t/home/someone/teky/var/artifacts/resumes/gone.pdf\n'
printf '\\.\n'
EOF
chmod +x "$tmp/bin/ssh" "$tmp/bin/pg_restore"

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" >&2
  echo "--- sent:" >&2
  (cd "$STUB_SENT" 2>/dev/null && find . -type f | sort) >&2
  exit 1
}

repo=$tmp/repo
git init -q -b main "$repo"
git -C "$repo" remote add origin https://github.com/someone/teky.git
mkdir -p "$repo/scripts" "$repo/resume" "$repo/var/artifacts/resumes" "$repo/elsewhere"
cp "$src/scripts/harness-setup.sh" "$repo/scripts/"
echo 'TEKY_SECRET_KEY=x' >"$repo/.env"
for f in profile.yaml preferences.yaml resume/master.yaml; do echo "$f" >"$repo/$f"; done
for f in aaa original-bbb unreferenced decoy; do echo "$f" >"$repo/var/artifacts/resumes/$f.pdf"; done
echo dump >"$repo/teky_real.dump"

run() {
  status=0
  "$repo/scripts/harness-setup.sh" "$@" >"$tmp/out" 2>&1 || status=$?
}
sent() { [[ -f $STUB_SENT/$1 ]] || fail "$1 not sent"; }
not_sent() { [[ ! -e $STUB_SENT/$1 ]] || fail "$1 sent"; }

echo "a dump takes the PDFs its resume versions name, and the original resume goes along"
echo original >"$repo/resume/original.pdf"
run --dump "$repo/teky_real.dump" --replace
((status == 0)) || fail "exit $status"
sent pdfs/aaa.pdf
sent pdfs/original-bbb.pdf
not_sent pdfs/unreferenced.pdf
not_sent pdfs/gone.pdf
not_sent pdfs/decoy.pdf
sent files/resume/original.pdf
sent teky_practice.dump
grep -q "sending 2 resume PDFs" "$tmp/out" || fail "no count of the PDFs sent"
grep -q "1 named in the dump aren't there" "$tmp/out" || fail "missing PDF not reported"

echo "--original and --pdfs pick other places"
echo mine >"$repo/elsewhere/mine.pdf"
echo other-aaa >"$repo/elsewhere/aaa.pdf"
# Relative to where it's run from, not the repo root the script moves to.
status=0
(cd "$repo/elsewhere" && "$repo/scripts/harness-setup.sh" --dump ../teky_real.dump --pdfs . --original mine.pdf) >"$tmp/out" 2>&1 || status=$?
((status == 0)) || fail "exit $status"
[[ $(cat "$STUB_SENT/files/resume/original.pdf") == mine ]] || fail "--original not used"
[[ $(cat "$STUB_SENT/pdfs/aaa.pdf") == other-aaa ]] || fail "--pdfs not used"

echo "a dump it can't read stops before anything goes to the VM"
rm -rf "$STUB_SENT"
STUB_RESTORE_FAIL=1 run --dump "$repo/teky_real.dump"
((status == 2)) || fail "exit $status, not 2"
grep -q "couldn't read resume_versions" "$tmp/out" || fail "no message"
not_sent harness-setup.sh

echo "no dump sends no PDFs; no original says what that costs"
rm "$repo/resume/original.pdf"
run
((status == 0)) || fail "exit $status"
not_sent pdfs
not_sent files/resume/original.pdf
grep -q "as-is applications will stop at the resume upload" "$tmp/out" || fail "no warning"

echo "the ingest timer's unit files are 0644"
mkdir -p "$tmp/units"
cat >"$tmp/bin/sudo" <<'EOF'
#!/usr/bin/env bash
args=()
for a in "$@"; do
  [[ $a == /etc/systemd/system/* ]] && a=$STUB_UNITS/${a##*/}
  args+=("$a")
done
exec "${args[@]}"
EOF
printf '#!/usr/bin/env bash\n' >"$tmp/bin/systemctl"
chmod +x "$tmp/bin/sudo" "$tmp/bin/systemctl"
(
  umask 077
  export STUB_UNITS=$tmp/units HOME=$tmp/home
  checkout=teky-practice
  # shellcheck disable=SC1090
  source <(sed -n '/^install_ingest_timer()/,/^}/p' "$src/scripts/harness-setup.sh")
  install_ingest_timer >"$tmp/out" 2>&1
) || fail "install_ingest_timer failed"
for f in teky-harness-ingest.service teky-harness-ingest.timer; do
  [[ $(stat -c %a "$tmp/units/$f") == 644 ]] || fail "$f is $(stat -c %a "$tmp/units/$f"), expected 644"
done
grep -q '^ExecStart=.*scripts/harness.sh ingest$' "$tmp/units/teky-harness-ingest.service" || fail "no ingest ExecStart"

echo "harness-setup ok"
