#!/usr/bin/env bash
# One-time setup of the Linux machine behind a self-hosted Actions runner (Ubuntu 24.04 x86_64,
# with Docker and passwordless sudo: the Mac mini's Colima VM, or the gaming PC's WSL distro from
# scripts/pc-runner): the tools scripts/ci-local.sh expects, plus Postgres and Redis containers
# that stay up between runs. Safe to run again; .github/workflows/runner-setup.yml runs it.
set -euo pipefail

node_version=22.23.3
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$HOME/.local/bin"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

if ! command -v uv >/dev/null; then
  curl -fsSL https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
fi

if [[ "$(node --version 2>/dev/null)" != "v$node_version" ]]; then
  base=https://nodejs.org/dist/v$node_version
  file=node-v$node_version-linux-x64.tar.gz
  curl -fsSL -o "$tmp/$file" "$base/$file"
  curl -fsSL "$base/SHASUMS256.txt" | grep " $file\$" | (cd "$tmp" && sha256sum -c -)
  rm -rf "$HOME/.local/node"
  mkdir -p "$HOME/.local/node"
  tar -xzf "$tmp/$file" -C "$HOME/.local/node" --strip-components=1
  ln -sf "$HOME/.local/node/bin/"{node,npm,npx,corepack} "$HOME/.local/bin/"
fi
# pnpm comes from each package.json's packageManager field.
corepack enable --install-directory "$HOME/.local/bin"

command -v tectonic >/dev/null || "$(dirname "$0")/install-tectonic.sh"

# lima-guestagent already sets the clock from the Mac's whenever they drift apart (WSL does the
# same from Windows). Any NTP client in here fights it (chrony ran the clock 1.6% fast, the agent
# stepped it back 164 ms every 10 s), and those backward steps break tests comparing two timestamps.
for ntp in chrony systemd-timesyncd; do
  if systemctl list-unit-files "$ntp.service" --no-legend 2>/dev/null | grep -q .; then
    sudo systemctl disable --now "$ntp" 2>/dev/null || true
  fi
done
# A stopped chrony leaves its rate correction in the kernel.
dpkg -s adjtimex >/dev/null 2>&1 || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq adjtimex
sudo adjtimex --tick 10000 --frequency 0

# Playwright's own Node driver links libatomic, which install-deps doesn't bring.
dpkg -s libatomic1 >/dev/null 2>&1 || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq libatomic1

# Chromium's system libraries; the browsers themselves are fetched by each run's lockfile version.
sudo env PATH="$PATH" npx -y playwright@1 install-deps chromium >/dev/null

start() {
  local name=$1
  shift
  docker inspect "$name" >/dev/null 2>&1 || docker run -d --name "$name" --restart always "$@"
}
start teky-ci-postgres -p 5432:5432 -e POSTGRES_USER=teky -e POSTGRES_PASSWORD=teky \
  -e POSTGRES_DB=teky pgvector/pgvector:pg17
start teky-ci-redis -p 6379:6379 redis:7-alpine

echo "uv $(uv --version | cut -d' ' -f2), node $(node --version), $(tectonic --version | head -1)"
docker ps --format '{{.Names}} {{.Status}}' | grep teky-ci
