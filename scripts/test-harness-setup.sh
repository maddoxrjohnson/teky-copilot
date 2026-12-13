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
export TEKY_DEPLOY_SSH=deploy-host STUB_HOSTED=$tmp/hosted STUB_DEPLOY_LOG=$tmp/deploy-calls
export PATH="$tmp/bin:$PATH"
mkdir -p "$tmp/bin"

# The deploy host answers with made-up hosted Tekys under $STUB_HOSTED/<stack>; any other host is
# the harness VM.
cat >"$tmp/bin/ssh" <<'EOF'
#!/usr/bin/env bash
if [[ " $* " == *[\ @]deploy-host\ * ]]; then
  cmd=${!#}
  echo "$cmd" >>"$STUB_DEPLOY_LOG"
  printf '%s\n' "${@: -2:1}" >>"$STUB_DEPLOY_LOG.hosts"
  case "$cmd" in
    *"-p teky-prod "*) dir=$STUB_HOSTED/quinn ;;
    *"-p teky-maddox "*) dir=$STUB_HOSTED/maddox ;;
    *) exit 1 ;;
  esac
  case "$cmd" in
    *"sed -n"*) sed -n 's/^email:[[:space:]]*//p' "$dir/profile.yaml" ;;
    *"sh -c '"*)
      # The real remote script, with /data pointed at the made-up stack.
      script=${cmd#*sh -c \'}
      script=${script%\'}
      sh -c "${script//\/data/$dir}"
      ;;
    *) exit 1 ;;
  esac
  exit
fi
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

echo "Quinn's persona takes his files from his hosted Teky and logs into ATS accounts as maddox+quinn"
mkdir -p "$STUB_HOSTED/quinn/resume" "$STUB_HOSTED/maddox/resume"
for f in profile.yaml preferences.yaml resume/master.yaml resume/original.pdf; do
  echo "hosted-quinn $f" >"$STUB_HOSTED/quinn/$f"
  echo "hosted-maddox $f" >"$STUB_HOSTED/maddox/$f"
done
printf 'name: Casey Example\nemail: "casey@example.com"  # login\n' >"$STUB_HOSTED/maddox/profile.yaml"
echo original >"$repo/resume/original.pdf"
export TEKY_HARNESS_REMOTE_URL=https://teky.example.com TEKY_HARNESS_CLIENT_ID=id.access
rm -rf "$STUB_SENT"
run --persona quinn --from-hosted
((status == 0)) || fail "exit $status"
for f in profile.yaml preferences.yaml resume/master.yaml resume/original.pdf; do
  [[ $(cat "$STUB_SENT/files/$f") == "hosted-quinn $f" ]] || fail "$f isn't Quinn's hosted one"
done
[[ $(cat "$STUB_SENT/persona.env") == "TEKY_ATS_ACCOUNT_EMAIL=casey+quinn@example.com" ]] ||
  fail "persona.env: $(cat "$STUB_SENT/persona.env")"
grep -qx -- "--persona quinn" "$STUB_SENT/args" || fail "no --persona quinn for the VM"
grep -q '^TEKY_SECRET_KEY=' "$STUB_SENT/env" || fail "no API keys sent"
grep -q '^TEKY_HARNESS_' "$STUB_SENT/env" && fail "sent the hosted sync settings to a checkout that never syncs"
grep -rq "casey+quinn" "$STUB_SENT/env" "$STUB_SENT/args" && fail "the login email went somewhere but persona.env"
not_sent teky_practice.dump
not_sent teky_practice_quinn.dump
grep -q 'teky-maddox.*sed -n' "$STUB_DEPLOY_LOG" || fail "didn't read the email from Maddox's hosted profile"
grep -q '^cd ~/teky && .*-p teky-prod .*sh -c' "$STUB_DEPLOY_LOG" || fail "didn't read Quinn's files from his stack"

echo "Quinn's original resume is optional"
rm "$STUB_HOSTED/quinn/resume/original.pdf"
run --persona quinn --from-hosted
((status == 0)) || fail "exit $status"
not_sent files/resume/original.pdf
grep -q "as-is applications will stop at the resume upload" "$tmp/out" || fail "no warning"
echo "hosted-quinn resume/original.pdf" >"$STUB_HOSTED/quinn/resume/original.pdf"

echo "Quinn's persona refuses before anything goes to the VM"
# refused MESSAGE ARGS...: exits 2 saying MESSAGE, and nothing reaches the VM.
refused() {
  local message=$1
  shift
  rm -rf "$STUB_SENT"
  run "$@"
  ((status == 2)) || fail "exit $status, not 2, for $*"
  grep -qF -- "$message" "$tmp/out" || fail "no '$message' for $*"
  not_sent harness-setup.sh
}
mv "$STUB_HOSTED/quinn/profile.yaml" "$tmp/quinn-profile"
refused "onboard first" --persona quinn --from-hosted
mv "$tmp/quinn-profile" "$STUB_HOSTED/quinn/profile.yaml"
printf 'email: casey+old@example.com\n' >"$STUB_HOSTED/maddox/profile.yaml"
refused "already has a +" --persona quinn --from-hosted
printf 'name: Casey Example\n' >"$STUB_HOSTED/maddox/profile.yaml"
refused "no email in Maddox's hosted profile" --persona quinn --from-hosted
rm "$STUB_HOSTED/maddox/profile.yaml"
refused "couldn't read Maddox's hosted profile" --persona quinn --from-hosted
printf 'email: casey@example.com\n' >"$STUB_HOSTED/maddox/profile.yaml"
refused "add --from-hosted" --persona quinn
refused "no --dump, --pdfs or --secret" --persona quinn --from-hosted --dump "$repo/teky_real.dump"
refused "drop --original" --persona quinn --from-hosted --original "$repo/resume/original.pdf"
refused "no --dump, --pdfs or --secret" --persona quinn --from-hosted --secret
refused "usage:" --persona someone --from-hosted

echo "Quinn's .env gets none of Maddox's own choices from this machine"
printf 'TEKY_SECRET_KEY=x\nTEKY_ANTHROPIC_API_KEY=k\nTEKY_RESUME_TEMPLATE=mine\nTEKY_APPLY_DEADLINE=09:00\n' >"$repo/.env"
run --persona quinn --from-hosted
((status == 0)) || fail "exit $status"
grep -q '^TEKY_ANTHROPIC_API_KEY=k$' "$STUB_SENT/env" || fail "no API key"
grep -q 'TEKY_RESUME_TEMPLATE\|TEKY_APPLY_DEADLINE' "$STUB_SENT/env" && fail "Maddox's resume template or deadline sent for Quinn"
run
grep -q '^TEKY_RESUME_TEMPLATE=mine$' "$STUB_SENT/env" || fail "Maddox's own setup lost his resume template"
echo 'TEKY_SECRET_KEY=x' >"$repo/.env"

echo "without TEKY_DEPLOY_SSH it reads the server from PROMOTE_SSH, never running the file"
cat >"$tmp/promote.env" <<CONFIG
# PROMOTE_SSH=commented@out.example.com
touch $tmp/pwned
\$(touch $tmp/pwned2)
export PROMOTE_SSH="deploy@deploy-host"
CONFIG
rm -f "$STUB_DEPLOY_LOG.hosts"
TEKY_DEPLOY_SSH="" TEKY_PROMOTE_CONFIG=$tmp/promote.env run --persona quinn --from-hosted
((status == 0)) || fail "exit $status"
[[ $(sort -u "$STUB_DEPLOY_LOG.hosts") == deploy@deploy-host ]] || fail "hosts: $(cat "$STUB_DEPLOY_LOG.hosts")"
[[ ! -e $tmp/pwned && ! -e $tmp/pwned2 ]] || fail "ran a line of the config"
TEKY_DEPLOY_SSH="" TEKY_PROMOTE_CONFIG=$tmp/none.env refused "set PROMOTE_SSH" --persona quinn --from-hosted

echo "Maddox's persona can take his files from his hosted Teky too"
run --from-hosted
((status == 0)) || fail "exit $status"
[[ $(cat "$STUB_SENT/files/preferences.yaml") == "hosted-maddox preferences.yaml" ]] || fail "not his hosted preferences"
[[ $(cat "$STUB_SENT/files/resume/original.pdf") == "hosted-maddox resume/original.pdf" ]] || fail "not his hosted original"
not_sent persona.env
grep -q -- "--persona" "$STUB_SENT/args" && fail "a persona for Maddox's checkout"
grep -q '^TEKY_HARNESS_REMOTE_URL=' "$STUB_SENT/env" || fail "no sync settings for Maddox's checkout"
unset TEKY_HARNESS_REMOTE_URL TEKY_HARNESS_CLIENT_ID

echo "the VM forces Quinn's persona settings, and none for Maddox's"
forced() {
  (
    db=$1 persona=$2
    # shellcheck disable=SC1090
    source <(sed -n '/^forced_env()/,/^}/p' "$src/scripts/harness-setup.sh")
    forced_env "$STUB_SENT/persona.env"
  )
}
printf 'TEKY_ATS_ACCOUNT_EMAIL=casey+quinn@example.com\n' >"$STUB_SENT/persona.env"
out=$(forced teky_practice_quinn quinn)
for line in TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice_quinn \
  TEKY_APPLY_DRY_RUN=true TEKY_GMAIL_READONLY=true TEKY_PRACTICE_PERSONA=quinn TEKY_HARNESS_PULL_ANSWERS=false \
  TEKY_ATS_ACCOUNT_EMAIL=casey+quinn@example.com TEKY_TALEO_ACCOUNTS=false; do
  grep -qxF "$line" <<<"$out" || fail "Quinn's forced env lacks $line"
done
out=$(forced teky_practice maddox)
grep -q 'PERSONA\|PULL_ANSWERS\|ATS_ACCOUNT_EMAIL' <<<"$out" && fail "persona settings forced on Maddox's checkout"
grep -qxF TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice <<<"$out" || fail "Maddox's database"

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

echo "the VM sets Quinn's checkout up without an ingest timer; Maddox's gets one"
vmbin=$tmp/vmbin
mkdir -p "$vmbin"
# git clones an empty checkout; docker's psql finds no database and no jobs.
cat >"$vmbin/git" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  clone) mkdir -p "${!#}/.git" "${!#}/backend" ;;
  rev-parse) echo abc1234 ;;
esac
EOF
cat >"$vmbin/docker" <<'EOF'
#!/usr/bin/env bash
cat >/dev/null
[[ "$*" != *"count(*)"* ]] || echo 0
EOF
printf '#!/usr/bin/env bash
' >"$vmbin/uv"
chmod +x "$vmbin/git" "$vmbin/docker" "$vmbin/uv"
in_vm_run() {
  local persona=$1 d=$tmp/incoming
  rm -rf "$d" "$tmp/units" "$tmp/vmhome"
  mkdir -p "$d" "$tmp/units" "$tmp/vmhome/.ssh"
  touch "$tmp/vmhome/.ssh/teky_practice_deploy" "$tmp/vmhome/.ssh/teky_practice_deploy.pub"
  echo "--repo someone/teky" >"$d/args"
  echo 'TEKY_SECRET_KEY=x' >"$d/env"
  if [[ $persona == quinn ]]; then
    echo "--persona quinn" >>"$d/args"
    echo 'TEKY_ATS_ACCOUNT_EMAIL=casey+quinn@example.com' >"$d/persona.env"
  fi
  cp "$src/scripts/harness-setup.sh" "$d/"
  status=0
  HOME=$tmp/vmhome STUB_UNITS=$tmp/units PATH="$vmbin:$PATH" bash "$d/harness-setup.sh" --in-vm "$d" </dev/null >"$tmp/out" 2>&1 || status=$?
}
in_vm_run quinn
((status == 0)) || fail "exit $status"
[[ -z $(ls "$tmp/units") ]] || fail "an ingest timer for Quinn's checkout: $(ls "$tmp/units")"
[[ ! -e $tmp/vmhome/teky-practice ]] || fail "touched Maddox's checkout"
for line in TEKY_PRACTICE_PERSONA=quinn TEKY_HARNESS_PULL_ANSWERS=false TEKY_ATS_ACCOUNT_EMAIL=casey+quinn@example.com \
  TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/teky_practice_quinn; do
  grep -qxF "$line" "$tmp/vmhome/teky-practice-quinn/.env" || fail "Quinn's .env lacks $line"
done
grep -q "TEKY_HARNESS_CLIENT" "$tmp/out" && fail "asked Quinn's checkout for the sync token"
in_vm_run maddox
((status == 0)) || fail "exit $status"
[[ -f $tmp/units/teky-harness-ingest.timer ]] || fail "no ingest timer for Maddox's checkout"
grep -q PERSONA "$tmp/vmhome/teky-practice/.env" && fail "a persona in Maddox's .env"

echo "harness-setup ok"
