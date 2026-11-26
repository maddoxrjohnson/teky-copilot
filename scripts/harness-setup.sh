#!/usr/bin/env bash
# Sets up the practice harness for scripts/harness.sh: a checkout at ~/teky-practice inside the
# Mac mini's VM (the CI runner's machine, scripts/ci-runner-setup.sh), a teky_practice database in
# CI's Postgres container, and a .env that keeps it in dry run with read-only Gmail. Safe to run
# again; it never replaces a database that has tables unless told to.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: scripts/harness-setup.sh [--dump FILE [--replace] [--pdfs DIR]] [--original FILE]   (on WSL)
       scripts/harness-setup.sh --secret                    (on WSL, in your own terminal)

The first form sends this machine's API keys, TEKY_SECRET_KEY (the dump's ATS passwords are
encrypted with it), profile, preferences and master resume to the VM and sets the harness up.
With --dump (pg_dump -Fc of teky_real) it restores teky_practice from it, then deletes the Gmail
token, extension pairings and outreach drafts; --replace drops a teky_practice that has tables.
The dump's tailored resume PDFs go along from DIR (default: this machine's var/artifacts/resumes)
and their paths are pointed at the VM's copies. --original is the resume PDF he uploaded (default
resume/original.pdf next to the master resume); without it every as-is application stops on upload.
--secret asks for the harness Access token's secret, stores it in the VM's .env, and checks it
against the hosted Teky.

  TEKY_HARNESS_SSH         the Mac (default host alias teky-harness, from ~/.ssh/config)
  TEKY_HARNESS_REMOTE_URL  the hosted Teky to sync with (needed on the first setup)
  TEKY_HARNESS_CLIENT_ID   the harness Access token's id (needed on the first setup)
EOF
}

self=$(realpath "$0")
checkout=teky-practice
db=teky_practice
pg=teky-ci-postgres
# What the harness needs from this machine's .env; never the Gmail client or anything else.
send_keys='TEKY_SECRET_KEY|TEKY_ANTHROPIC_API_KEY|TEKY_ADZUNA_APP_ID|TEKY_ADZUNA_APP_KEY|TEKY_BRAVE_API_KEY|TEKY_RESUME_TEMPLATE|TEKY_APPLY_DEADLINE'

# ---- On WSL: stage what the VM needs and run this script there. ----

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
  local dump="" replace=0 secret=0 pdfs="" original=""
  while (($#)); do
    case "$1" in
      --dump) [[ -f ${2:-} ]] || { echo "harness-setup: no dump at '${2:-}'" >&2; exit 2; }; dump=$(realpath "$2"); shift 2 ;;
      --replace) replace=1; shift ;;
      --pdfs) [[ -d ${2:-} ]] || { echo "harness-setup: no folder at '${2:-}'" >&2; exit 2; }; pdfs=$(realpath "$2"); shift 2 ;;
      --original) [[ -f ${2:-} ]] || { echo "harness-setup: no file at '${2:-}'" >&2; exit 2; }; original=$(realpath "$2"); shift 2 ;;
      --secret) secret=1; shift ;;
      -h | --help) usage; exit 0 ;;
      *) usage >&2; exit 2 ;;
    esac
  done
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

  grep -E "^($send_keys)=" .env >"$stage/env" || true
  local key
  for key in TEKY_HARNESS_REMOTE_URL TEKY_HARNESS_CLIENT_ID; do
    [[ -z ${!key:-} ]] || printf '%s=%s\n' "$key" "${!key}" >>"$stage/env"
  done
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
      *) echo "harness-setup: unknown $1" >&2; exit 2 ;;
    esac
  done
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
  # Every setup puts these back, whatever was edited by hand.
  cat >"$dir/forced" <<EOF
TEKY_DATABASE_URL=postgresql+asyncpg://teky:teky@localhost:5432/$db
TEKY_APPLY_DRY_RUN=true
TEKY_APPLY_HEADLESS=true
TEKY_GMAIL_READONLY=true
TEKY_OUTREACH_ENABLED=false
EOF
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

  install_ingest_timer

  echo "harness at ~/$checkout $(git rev-parse --short HEAD), $db $(psql_in -d "$db" -c 'select count(*) from jobs') jobs"
  local missing
  missing=$(for k in TEKY_SECRET_KEY TEKY_ANTHROPIC_API_KEY TEKY_HARNESS_REMOTE_URL TEKY_HARNESS_CLIENT_ID TEKY_HARNESS_CLIENT_SECRET; do
    grep -qE "^$k=.+" .env || echo "$k"
  done)
  if [[ -n $missing ]]; then
    echo "still unset in .env: $(echo $missing)"
    [[ $missing != *TEKY_HARNESS_CLIENT_SECRET* ]] || echo "  type the secret in with: scripts/harness-setup.sh --secret (on WSL)"
  else
    check_secret || true
  fi
}

if [[ ${1:-} == --in-vm ]]; then
  in_vm "$2"
else
  from_wsl "$@"
fi
