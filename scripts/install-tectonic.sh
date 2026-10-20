#!/usr/bin/env bash
# Installs the official static Tectonic build into ~/.local/bin (Linux x86_64 or aarch64).
set -euo pipefail

if [ "$(uname -s)" != Linux ]; then
  echo "this installs the Linux build; on $(uname -s) use your package manager" >&2
  exit 1
fi

arch=$(uname -m)
case "$arch" in
  x86_64) default_sha256=8533d07f9ccbd7a65824b9e0459041bca34af1eb33daba48f59215593753a3b7 ;;
  aarch64)
    default_sha256=b10954a95404f3ab2328d2fa59a5ebab8e657f893fab096f98be8db7c0c979b8
    ;;
  *)
    echo "no static Tectonic build for $arch; install it another way (e.g. your package manager)" >&2
    exit 1
    ;;
esac

# Set both together to install another release; the digests are on its GitHub release page.
version="${TECTONIC_VERSION:-0.17.0}"
sha256="${TECTONIC_SHA256:-$default_sha256}"
dest="${HOME}/.local/bin"

if command -v tectonic >/dev/null; then
  tectonic --version
  exit 0
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
url="https://github.com/tectonic-typesetting/tectonic/releases/download/tectonic%40${version}/tectonic-${version}-${arch}-unknown-linux-musl.tar.gz"
curl -fsSL -o "$tmp/tectonic.tar.gz" "$url"
echo "${sha256}  $tmp/tectonic.tar.gz" | sha256sum --check --quiet
tar -xzf "$tmp/tectonic.tar.gz" -C "$tmp" tectonic
mkdir -p "$dest"
install -m 755 "$tmp/tectonic" "$dest/tectonic"
"$dest/tectonic" --version
