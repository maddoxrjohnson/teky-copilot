#!/usr/bin/env bash
# Sets up the practice harness for scripts/harness.sh: a checkout at ~/teky-practice inside the
# Mac mini's VM (the CI runner's machine, scripts/ci-runner-setup.sh), a teky_practice database in
# CI's Postgres container, and a .env that keeps it in dry run with read-only Gmail. Safe to run
# again; it never replaces a database that has tables unless told to.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: scripts/harness-setup.sh [--dump FILE [--replace] [--pdfs DIR]] [--original FILE | --from-hosted]   (on WSL)
       scripts/harness-setup.sh --persona quinn --from-hosted   (on WSL)
       scripts/harness-setup.sh --secret                    (on WSL, in your own terminal)

The first form sends this machine's API keys, TEKY_SECRET_KEY (the dump's ATS passwords are
encrypted with it), profile, preferences and master resume to the VM and sets the harness up.
With --dump (pg_dump -Fc of teky_real) it restores teky_practice from it, then deletes the Gmail
token, extension pairings and outreach drafts; --replace drops a teky_practice that has tables.
The dump's tailored resume PDFs go along from DIR (default: this machine's var/artifacts/resumes)
and their paths are pointed at the VM's copies. --original is the resume PDF he uploaded (default
resume/original.pdf next to the master resume); without it every as-is application stops on upload.
--from-hosted takes the profile, preferences and resumes from his hosted Teky instead.
--secret asks for the harness Access token's secret, stores it in the VM's .env, and checks it
against the hosted Teky.

--persona quinn sets up a second checkout, ~/teky-practice-quinn on a new empty teky_practice_quinn,
with Quinn's files from his hosted Teky (refused until he has onboarded). It never syncs with a
hosted Teky and reads no jobs of its own; its ATS accounts log in as Maddox's hosted email with
+quinn added, so practice runs never touch Maddox's real accounts or mail Quinn.

  TEKY_HARNESS_SSH         the Mac (default host alias teky-harness, from ~/.ssh/config)
  TEKY_HARNESS_REMOTE_URL  the hosted Teky to sync with (needed on the first setup)
  TEKY_HARNESS_CLIENT_ID   the harness Access token's id (needed on the first setup)
  TEKY_DEPLOY_SSH          the hosted Tekys' server (default PROMOTE_SSH in deploy/.env.promote)
EOF
}

self=$(realpath "$0")
checkout=teky-practice
db=teky_practice
persona=maddox
pg=teky-ci-postgres
# What the harness needs from this machine's .env; never the Gmail client or anything else.
send_keys='TEKY_SECRET_KEY|TEKY_ANTHROPIC_API_KEY|TEKY_ADZUNA_APP_ID|TEKY_ADZUNA_APP_KEY|TEKY_BRAVE_API_KEY|TEKY_RESUME_TEMPLATE|TEKY_APPLY_DEADLINE'

# ---- On WSL: stage what the VM needs and run this script there. ----

# The server both hosted Tekys run on, found as scripts/hosted-stops.sh finds it.
deploy_host() {
  local config=${TEKY_PROMOTE_CONFIG:-deploy/.env.promote} host=${TEKY_DEPLOY_SSH:-} line
  if [[ -z $host && -f "$config" ]]; then
    # Read, never sourced: a line in the file must not run.
    while IFS= read -r line || [[ -n $line ]]; do
      if [[ $line =~ ^[[:space:]]*(export[[:space:]]+)?PROMOTE_SSH=(.*)$ ]]; then
        host=${BASH_REMATCH[2]}
        host=${host%"${host##*[![:space:]]}"}
        host=${host//[\'\"]/}
      fi
    done <"$config"
  fi
  if [[ -z $host ]] || ! [[ $host =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$ || $host =~ ^[A-Za-z0-9._-]+$ ]] || [[ $host == -* ]]; then
    echo "harness-setup: set PROMOTE_SSH in $config or TEKY_DEPLOY_SSH to reach the hosted Tekys" >&2
    exit 2
  fi
  echo "$host"
}

# Runs a fixed command in a hosted Teky's api container: hosted quinn|maddox COMMAND.
hosted() {
  local dir=teky project=teky-prod
  [[ $1 == quinn ]] || { dir=teky-maddox; project=teky-maddox; }
  local host
  host=$(deploy_host) || return 2
  ssh -o BatchMode=yes -o ConnectTimeout=15 -- "$host" \
    "cd ~/$dir && timeout 120 docker compose -p $project --env-file deploy/.env -f compose.prod.yaml exec -T api $2" </dev/null
}

# Streams a persona's profile, preferences and resumes from its hosted Teky into $2.
stage_hosted() {
  local persona=$1 to=$2 status=0
  # Exits 3 when he hasn't onboarded: all three files are needed for any application.
  local pick='cd /data && for f in profile.yaml preferences.yaml resume/master.yaml; do [ -f "$f" ] || exit 3; done; set -- profile.yaml preferences.yaml resume/master.yaml; [ ! -f resume/original.pdf ] || set -- "$@" resume/original.pdf; tar -c "$@"'
  mkdir -p "$to"
  hosted "$persona" "sh -c '$pick'" >"$to.tar" || status=$?
  if ((status == 3)); then
    echo "harness-setup: $persona's hosted Teky has no profile, preferences or master resume yet; he has to onboard first" >&2
    exit 2
  fi
  ((status == 0)) || { echo "harness-setup: couldn't read $persona's files from his hosted Teky (exit $status)" >&2; exit 2; }
  tar -x -C "$to" -f "$to.tar"
  rm -f "$to.tar"
  [[ -f $to/resume/original.pdf ]] ||
    echo "harness-setup: $persona's hosted Teky has no resume/original.pdf; as-is applications will stop at the resume upload" >&2
}

# Maddox's hosted email with +quinn before the @, so the address is never written into the repo.
quinn_login_email() {
  local email
  email=$(hosted maddox "sed -n 's/^email:[[:space:]]*//p' /data/profile.yaml") ||
    { echo "harness-setup: couldn't read Maddox's hosted profile" >&2; exit 2; }
  email=$(head -1 <<<"$email" | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//; s/^"(.*)"$/\1/; s/^'"'"'(.*)'"'"'$/\1/')
  [[ -n $email ]] || { echo "harness-setup: no email in Maddox's hosted profile" >&2; exit 2; }
  [[ $email != *+* ]] || { echo "harness-setup: the email in Maddox's hosted profile already has a +" >&2; exit 2; }
  [[ $email =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || { echo "harness-setup: the email in Maddox's hosted profile doesn't look like one" >&2; exit 2; }
  echo "${email%@*}+quinn@${email#*@}"
}

send() {
  local stage=$1
  cp "$self" "$stage/harness-setup.sh"
  local host=${TEKY_HARNESS_SSH:-teky-harness}
  # The tarball (secrets included) goes over stdin; the commands themselves carry none. Lima's own
  # ssh, as in practice.sh: `colima ssh` hangs whenever the Mac folder shared into the VM does.
  tar -cz -C "$stage" . | ssh -o ServerAliveInterval=60 "$host" \
    'ssh -F $HOME/.colima/_lima/colima/ssh.config lima-colima '\''umask 077; d=$HOME/.cache/teky/harness-in; rm -rf "$d"; mkdir -p "$d"; tar -xz -C "$d"; exec bash "$d/harness-setup.sh" --in-vm "$d"'\'''
}

from_wsl() {
  local dump="" replace=0 secret=0 pdfs="" original="" from_hosted=0
  while (($#)); do
    case "$1" in
      --persona) [[ ${2:-} == quinn || ${2:-} == maddox ]] || { usage >&2; exit 2; }; persona=$2; shift 2 ;;
      --from-hosted) from_hosted=1; shift ;;
      --dump) [[ -f ${2:-} ]] || { echo "harness-setup: no dump at '${2:-}'" >&2; exit 2; }; dump=$(realpath "$2"); shift 2 ;;
      --replace) replace=1; shift ;;
      --pdfs) [[ -d ${2:-} ]] || { echo "harness-setup: no folder at '${2:-}'" >&2; exit 2; }; pdfs=$(realpath "$2"); shift 2 ;;
      --original) [[ -f ${2:-} ]] || { echo "harness-setup: no file at '${2:-}'" >&2; exit 2; }; original=$(realpath "$2"); shift 2 ;;
      --secret) secret=1; shift ;;
      -h | --help) usage; exit 0 ;;
      *) usage >&2; exit 2 ;;
    esac
  done
  if [[ $persona == quinn ]] && ! ((from_hosted)); then
    echo "harness-setup: Quinn's files come only from his hosted Teky; add --from-hosted" >&2
    exit 2
  fi
  if [[ $persona == quinn ]] && [[ -n $dump$pdfs || $secret == 1 ]]; then
    echo "harness-setup: Quinn's harness starts empty and never syncs; no --dump, --pdfs or --secret" >&2
    exit 2
  fi
  if ((from_hosted)) && [[ -n $original ]]; then
    echo "harness-setup: --from-hosted takes the original resume from the hosted Teky; drop --original" >&2
    exit 2
  fi
  cd "$(dirname "$self")/.."
  stage=$(mktemp -d)
  trap 'rm -rf "$stage"' EXIT
  chmod 700 "$stage"
  : >"$stage/args"

  if ((secret)); then
    local value
    read -rsp "Harness Access client secret (teky-harness, from your password manager): " value </dev/tty
    echo
    [[ -n $value ]] || { echo "harness-setup: nothing typed" >&2; exit 2; }
    printf 'TEKY_HARNESS_CLIENT_SECRET=%s\n' "$value" >"$stage/env"
    echo --env-only >>"$stage/args"
    send "$stage"
    return
  fi

  local keys=$send_keys key login
  # Maddox's own choices stay his; Quinn's checkout runs on the defaults.
  [[ $persona != quinn ]] || keys=$(tr '|' '\n' <<<"$send_keys" | grep -vxE 'TEKY_RESUME_TEMPLATE|TEKY_APPLY_DEADLINE' | paste -sd'|')
  grep -E "^($keys)=" .env >"$stage/env" || true
  if [[ $persona == quinn ]]; then
    login=$(quinn_login_email)
    # Quinn's checkout never syncs, so it gets no hosted Teky to sync with.
    printf 'TEKY_ATS_ACCOUNT_EMAIL=%s\n' "$login" >"$stage/persona.env"
    echo "--persona quinn" >>"$stage/args"
  else
    for key in TEKY_HARNESS_REMOTE_URL TEKY_HARNESS_CLIENT_ID; do
      [[ -z ${!key:-} ]] || printf '%s=%s\n' "$key" "${!key}" >>"$stage/env"
    done
  fi
  if ((from_hosted)); then
    stage_hosted "$persona" "$stage/files"
  else
    # Same paths and defaults as config.py; each lands at the same place in the VM's checkout.
    local name path
    for name in PROFILE_PATH:profile.yaml PREFERENCES_PATH:preferences.yaml RESUME_PATH:resume/master.yaml; do
      path=$(sed -n "s/^TEKY_${name%%:*}=//p" .env | tail -1)
      path=${path:-${name#*:}}
      [[ -f $path ]] || { echo "harness-setup: no $path" >&2; exit 2; }
      [[ $path != /* && $path != *..* ]] || { echo "harness-setup: $path is outside the repo" >&2; exit 2; }
      mkdir -p "$stage/files/$(dirname "$path")"
      cp "$path" "$stage/files/$path"
    done
    # The VM keeps it where config.py's original_pdf looks: beside the master resume.
    local resume_dir
    resume_dir=$(dirname "$path")
    original=${original:-$resume_dir/original.pdf}
    if [[ -f $original ]]; then
      cp "$original" "$stage/files/$resume_dir/original.pdf"
    else
      echo "harness-setup: no $original; as-is applications will stop at the resume upload" >&2
    fi
  fi
  local repo
  repo=$(git remote get-url origin | sed -E 's#^(https://github.com/|git@github.com:)##; s#\.git$##')
  echo "--repo $repo" >>"$stage/args"
  if [[ -n $dump ]]; then
    cp "$dump" "$stage/$db.dump"
    ((replace)) && echo --replace >>"$stage/args"
    stage_pdfs "$dump" "${pdfs:-$(artifacts_dir)/resumes}" "$stage/pdfs"
  fi
  send "$stage"
}

artifacts_dir() {
  local dir
  dir=$(sed -n 's/^TEKY_ARTIFACTS_DIR=//p' .env 2>/dev/null | tail -1)
  echo "${dir:-var/artifacts}"
}

# No Postgres client on WSL: the tests' container has one, and reading a dump needs no server.
dump_restore() {
  if command -v pg_restore >/dev/null; then
    pg_restore "$@"
  else
    docker exec -i "${TEKY_PG_CONTAINER:-teky-postgres-1}" pg_restore "$@"
  fi
}

# Copies the PDFs the dump's resume versions name, found by file name in $2, into $3.
stage_pdfs() {
  local dump=$1 from=$2 to=$3 rows named sent=0 missing=0 name
  mkdir -p "$to"
  rows=$(dump_restore -a -t resume_versions -f - <"$dump") ||
    { echo "harness-setup: couldn't read resume_versions from $dump" >&2; exit 2; }
  # Only the pdf_path column: other columns (the LaTeX source) can hold .pdf links too.
  named=$(awk -F'\t' '
    /^COPY / { n = split(substr($0, index($0, "(") + 1), cols, /[ ,)]+/); for (i = 1; i <= n; i++) if (cols[i] == "pdf_path") col = i; next }
    /^\\\.$/ { col = 0 }
    col && $col != "\\N" && $col != "" { print $col }' <<<"$rows" | sort -u)
  while read -r name; do
    [[ -n $name ]] || continue
    name=${name##*/}
    if [[ -f $from/$name ]]; then
      cp "$from/$name" "$to/$name"
      sent=$((sent + 1))
    else
      missing=$((missing + 1))
    fi
  done <<<"$named"
  local note=""
  ((missing == 0)) || note="; $missing named in the dump aren't there"
  echo "sending $sent resume PDFs from $from$note"
}

# ---- In the VM. ----

# Sets KEY=value lines from $1 in .env, replacing earlier values of those keys.
merge_env() {
  local incoming=$1 keys
  [[ -s $incoming ]] || return 0
  keys=$(cut -d= -f1 "$incoming" | paste -sd'|')
  { grep -vE "^($keys)=" .env || true; cat "$incoming"; } >.env.new
  chmod 600 .env.new
  mv .env.new .env
}

psql_in() { docker exec -i "$pg" psql -v ON_ERROR_STOP=1 -qtA -U teky "$@"; }

check_secret() {
  local url id
  url=$(sed -n 's/^TEKY_HARNESS_REMOTE_URL=//p' .env | tail -1)
  id=$(sed -n 's/^TEKY_HARNESS_CLIENT_ID=//p' .env | tail -1)
  [[ -n $url && -n $id ]] || { echo "harness-setup: set TEKY_HARNESS_REMOTE_URL and TEKY_HARNESS_CLIENT_ID first" >&2; return 1; }
  local code
  # The headers go in through curl's config on stdin, so the secret isn't on a command line.
  code=$(sed -n 's/^TEKY_HARNESS_CLIENT_SECRET=\(.*\)/header = "CF-Access-Client-Secret: \1"/p' .env |
    curl -sS -o /dev/null -w '%{http_code}' -H "CF-Access-Client-Id: $id" -K - "$url/api/harness/answers") || true
  if [[ $code == 200 ]]; then
    echo "harness token: $url/api/harness/answers answers 200"
  else
    echo "harness-setup: $url/api/harness/answers answered '$code' with the harness token" >&2
    return 1
  fi
}

# What every setup puts back in the VM's .env, whatever was edited by hand. $1: persona.env.
forced_env() {
  cat <<EOF
TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/$db
TEKY_APPLY_DRY_RUN=true
TEKY_APPLY_HEADLESS=true
TEKY_GMAIL_READONLY=true
TEKY_OUTREACH_ENABLED=false
EOF
  [[ $persona == quinn ]] || return 0
  # His answers stay his own: nothing pulls Maddox's answer bank into his checkout. No Taleo
  # account is ever made with his email.
  printf 'TEKY_PRACTICE_PERSONA=quinn\nTEKY_HARNESS_PULL_ANSWERS=false\nTEKY_TALEO_ACCOUNTS=false\n'
  grep '^TEKY_ATS_ACCOUNT_EMAIL=' "$1"
}

# A daily read of new jobs into teky_practice, so the Quinn-type pool doesn't go stale between
# practice runs. Adzuna's max_days_old=3 means a daily run misses nothing. 10:00 UTC is about
# 05:00 ET, before the morning digest. System units (passwordless sudo, like the runner's service);
# install -m because in_vm's umask 077 would leave them 0600.
install_ingest_timer() {
  local unit=teky-harness-ingest
  sudo install -m 0644 /dev/stdin /etc/systemd/system/$unit.service <<EOF
[Unit]
Description=Read new jobs into teky_practice
After=network-online.target docker.service
Wants=network-online.target docker.service

[Service]
Type=oneshot
User=$(id -un)
WorkingDirectory=$HOME/$checkout
ExecStart=$HOME/$checkout/scripts/harness.sh ingest
EOF
  sudo install -m 0644 /dev/stdin /etc/systemd/system/$unit.timer <<EOF
[Unit]
Description=Daily read of new jobs into teky_practice

[Timer]
OnCalendar=*-*-* 10:00:00 UTC
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now $unit.timer
  systemctl list-timers $unit.timer --no-pager
}

in_vm() {
  local dir=$1 repo="" replace=0 env_only=0
  # Global: the trap runs after this function returns. The folder holds the secrets and the dump.
  incoming=$dir
  trap 'rm -rf "$incoming"' EXIT
  # shellcheck disable=SC2046
  set -- $(cat "$dir/args")
  while (($#)); do
    case "$1" in
      --repo) repo=$2; shift 2 ;;
      --replace) replace=1; shift ;;
      --env-only) env_only=1; shift ;;
      --persona) persona=$2; shift 2 ;;
      *) echo "harness-setup: unknown $1" >&2; exit 2 ;;
    esac
  done
  if [[ $persona == quinn ]]; then
    checkout=teky-practice-quinn
    db=teky_practice_quinn
    grep -qE '^TEKY_ATS_ACCOUNT_EMAIL=[^@+[:space:]]+\+quinn@[^@[:space:]]+$' "$dir/persona.env" 2>/dev/null ||
      { echo "harness-setup: no +quinn login email came along" >&2; exit 2; }
    [[ ! -e $dir/$db.dump ]] || { echo "harness-setup: Quinn's database never comes from a dump" >&2; exit 2; }
  fi
  export PATH="$HOME/.local/bin:$PATH"
  umask 077

  if ((env_only)); then
    [[ -f ~/$checkout/.env ]] || { echo "harness-setup: no ~/$checkout/.env; run the full setup first" >&2; exit 2; }
    cd ~/"$checkout"
    merge_env "$dir/env"
    check_secret
    return
  fi

  # A read-only deploy key, for this checkout only.
  local key=~/.ssh/teky_practice_deploy alias=github-teky-practice
  [[ -f $key ]] || ssh-keygen -q -t ed25519 -N "" -C "teky practice harness" -f "$key"
  grep -q "^Host $alias\$" ~/.ssh/config 2>/dev/null ||
    printf '\nHost %s\n  HostName github.com\n  User git\n  IdentityFile %s\n  IdentitiesOnly yes\n  StrictHostKeyChecking accept-new\n' \
      "$alias" "$key" >>~/.ssh/config
  local url="$alias:$repo.git"
  if ! git ls-remote -q "$url" HEAD >/dev/null 2>&1; then
    echo "harness-setup: GitHub refuses the VM's key. Add it as a read-only deploy key, then run this again:" >&2
    echo "  gh repo deploy-key add - --repo $repo --title teky-harness <<'KEY'" >&2
    echo "  $(cat "$key.pub")" >&2
    echo "  KEY" >&2
    exit 3
  fi

  cd ~
  [[ -d $checkout/.git ]] || git clone -q "$url" "$checkout"
  cd "$checkout"
  git fetch -q origin main
  git checkout -q main
  git merge -q --ff-only origin/main
  (cd backend && uv sync --frozen --quiet && uv run --frozen playwright install chromium >/dev/null)

  if [[ -d $dir/files ]]; then
    (cd "$dir/files" && find . -type f) | while read -r f; do install -m 600 -D "$dir/files/$f" "$f"; done
  fi

  [[ -f .env ]] || touch .env
  chmod 600 .env
  merge_env "$dir/env"
  forced_env "$dir/persona.env" >"$dir/forced"
  merge_env "$dir/forced"

  local exists tables=0
  exists=$(psql_in -d teky -c "select 1 from pg_database where datname = '$db'")
  [[ -z $exists ]] || tables=$(psql_in -d "$db" -c "select count(*) from pg_tables where schemaname = 'public'")
  if [[ -f $dir/$db.dump ]]; then
    if ((tables > 0 && !replace)); then
      echo "harness-setup: $db already has $tables tables; --replace to restore the dump over it" >&2
      exit 2
    fi
    psql_in -d teky -c "drop database if exists $db with (force)"
    psql_in -d teky -c "create database $db"
    docker exec -i "$pg" pg_restore -U teky -d "$db" --no-owner --no-privileges --exit-on-error <"$dir/$db.dump"
    # The harness gets its own read-only Gmail consent; nothing here pairs or sends as Maddox.
    psql_in -d "$db" <<'SQL'
begin;
delete from oauth_credentials;
delete from copilot_pairings;
delete from review_items where subject_id in (select id from outreach_drafts);
delete from outreach_drafts;
commit;
SQL
    echo "restored $db from the dump; Gmail token, pairings and outreach drafts deleted"
    # The dump's paths are the old machine's; the PDFs sit in this checkout under the same names.
    local resumes
    resumes=$(realpath -m "$(artifacts_dir)/resumes")
    mkdir -p "$resumes"
    [[ ! -d $dir/pdfs ]] || find "$dir/pdfs" -name '*.pdf' -exec install -m 600 -t "$resumes" {} +
    psql_in -d "$db" -v dir="$resumes/" <<'SQL'
update resume_versions set pdf_path = :'dir' || regexp_replace(pdf_path, '^.*/', '')
where pdf_path is not null;
SQL
    echo "resume PDFs in $resumes: $(find "$resumes" -name '*.pdf' | wc -l)"
  elif [[ -z $exists ]]; then
    psql_in -d teky -c "create database $db"
    echo "created an empty $db (no dump given)"
  fi
  (cd backend && uv run --frozen alembic upgrade head)

  # Quinn's checkout works only on the jobs seeded into it.
  [[ $persona == quinn ]] || install_ingest_timer

  echo "harness at ~/$checkout $(git rev-parse --short HEAD), $db $(psql_in -d "$db" -c 'select count(*) from jobs') jobs"
  local missing keys="TEKY_SECRET_KEY TEKY_ANTHROPIC_API_KEY"
  [[ $persona == quinn ]] || keys+=" TEKY_HARNESS_REMOTE_URL TEKY_HARNESS_CLIENT_ID TEKY_HARNESS_CLIENT_SECRET"
  missing=$(for k in $keys; do
    grep -qE "^$k=.+" .env || echo "$k"
  done)
  if [[ -n $missing ]]; then
    echo "still unset in .env: $(echo $missing)"
    [[ $missing != *TEKY_HARNESS_CLIENT_SECRET* ]] || echo "  type the secret in with: scripts/harness-setup.sh --secret (on WSL)"
  elif [[ $persona != quinn ]]; then
    check_secret || true
  fi
}

if [[ ${1:-} == --in-vm ]]; then
  in_vm "$2"
else
  from_wsl "$@"
fi
