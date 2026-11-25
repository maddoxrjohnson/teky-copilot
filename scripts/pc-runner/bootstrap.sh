#!/usr/bin/env bash
# Sets up the teky-ci WSL distro behind the gaming PC's Actions runner. install.ps1 pipes it in as
# root twice: `system` before systemd is on, then `runner` after the distro restarts with it.
# Safe to run again.
set -euo pipefail

runner_version=2.338.2
runner_sha256=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
repo_url=https://github.com/maddoxrjohnson/teky
runner_name=gaming-pc
unit=actions.runner.maddoxrjohnson-teky.$runner_name.service
dir=/home/ci/actions-runner

die() {
  echo "bootstrap: $*" >&2
  exit 1
}

[[ $(id -u) == 0 ]] || die "run as root"

system() {
  cat >/etc/wsl.conf <<'EOF'
[boot]
systemd=true

[user]
default=ci

# Walls CI jobs off from Windows: they can't start Windows programs or read its drives.
# wsl.exe still runs commands in here, so install.ps1 pipes this script in on stdin.
[interop]
enabled=false
appendWindowsPath=false

[automount]
enabled=false
EOF

  id ci >/dev/null 2>&1 || useradd -m -s /bin/bash ci
  # ci-runner-setup.sh installs system packages with sudo, as on the Mac's VM.
  local sudoers
  sudoers=$(mktemp)
  echo 'ci ALL=(ALL) NOPASSWD:ALL' >"$sudoers"
  visudo -cf "$sudoers" >/dev/null
  install -m 0440 "$sudoers" /etc/sudoers.d/ci
  rm -f "$sudoers"

  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-buildx docker-compose-v2 curl git jq ca-certificates
  usermod -aG docker ci
  echo "bootstrap: system ready; restart the distro so systemd starts"
}

runner() {
  [[ $(ps -p 1 -o comm=) == systemd ]] || die "systemd isn't running; run 'wsl --terminate teky-ci' and try again"
  # "degraded" is normal under WSL; this only waits for boot to finish.
  systemctl is-system-running --wait >/dev/null || true
  systemctl enable --now docker

  if [[ ! -x $dir/config.sh ]]; then
    local tmp file
    tmp=$(mktemp -d)
    file=actions-runner-linux-x64-$runner_version.tar.gz
    curl -fsSL -o "$tmp/$file" \
      "https://github.com/actions/runner/releases/download/v$runner_version/$file"
    echo "$runner_sha256  $tmp/$file" | sha256sum -c --quiet -
    install -d -o ci -g ci "$dir"
    # mktemp -d is root-only, so ci reads the tarball on stdin.
    runuser -u ci -- tar -xzf - -C "$dir" <"$tmp/$file"
    rm -rf "$tmp"
  fi
  "$dir/bin/installdependencies.sh" >/dev/null

  if [[ ! -f $dir/.runner ]]; then
    [[ -n ${TEKY_RUNNER_TOKEN:-} ]] || die "no registration token (TEKY_RUNNER_TOKEN)"
    # The runner reads ACTIONS_RUNNER_INPUT_<arg> from the environment, which keeps the token
    # out of the process list.
    (cd "$dir" && HOME=/home/ci ACTIONS_RUNNER_INPUT_TOKEN=$TEKY_RUNNER_TOKEN runuser -u ci -- \
      ./config.sh --unattended --url "$repo_url" --name "$runner_name" --labels teky-setup --replace)
  fi

  grep -q '^TEKY_CI_WORKERS=' "$dir/.env" 2>/dev/null ||
    runuser -u ci -- sh -c "echo TEKY_CI_WORKERS=4 >>'$dir/.env'"

  [[ -f /etc/systemd/system/$unit ]] || (cd "$dir" && ./svc.sh install ci)
  # The desktop toggle starts it; after a reboot it stays off until he clicks.
  systemctl disable "$unit" 2>/dev/null || true
  echo "bootstrap: runner $runner_name registered, service installed and off"
}

# install.ps1 pipes this script into bash, so nothing below may read the rest of it as input.
case ${1:-} in
  system) system </dev/null ;;
  runner) runner </dev/null ;;
  *) die "usage: bootstrap.sh system|runner" ;;
esac
