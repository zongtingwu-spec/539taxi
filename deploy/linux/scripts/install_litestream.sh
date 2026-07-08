#!/usr/bin/env bash
set -euo pipefail

VERSION="${LITESTREAM_VERSION:-0.5.8}"
ARCH="$(dpkg --print-architecture)"

case "${ARCH}" in
  amd64) PKG_ARCH="x86_64" ;;
  arm64) PKG_ARCH="arm64" ;;
  *) echo "Unsupported arch: ${ARCH}"; exit 1 ;;
esac

TMP="/tmp/litestream-${VERSION}-linux-${PKG_ARCH}.deb"
URL="https://github.com/benbjohnson/litestream/releases/download/v${VERSION}/litestream-${VERSION}-linux-${PKG_ARCH}.deb"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

curl -fsSL "${URL}" -o "${TMP}"
dpkg -i "${TMP}"
litestream version

cat <<'EOF'

Next:
  cp deploy/linux/litestream.yml.example /etc/litestream.yml
  # edit host/user/key/path
  systemctl daemon-reload
  systemctl enable --now litestream-539taxi.service
  journalctl -u litestream-539taxi.service -f

EOF

