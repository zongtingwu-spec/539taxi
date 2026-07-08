#!/usr/bin/env bash
set -euo pipefail

APP_USER="${APP_USER:-taxi}"
APP_ROOT="${APP_ROOT:-/opt/539taxi}"
HOSTNAME_TARGET="${HOSTNAME_TARGET:-539taxi}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

echo "[1/6] hostname -> ${HOSTNAME_TARGET}"
hostnamectl set-hostname "${HOSTNAME_TARGET}"

echo "[2/6] apt packages"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  asterisk \
  alsa-utils \
  build-essential \
  curl \
  ffmpeg \
  git \
  jq \
  libasound2-dev \
  pkg-config \
  python3-dev \
  python3-pip \
  python3-venv \
  rsync \
  sqlite3 \
  sox \
  ufw \
  unzip

echo "[3/6] service user"
if ! id "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --shell /bin/bash "${APP_USER}"
fi
usermod -aG audio,dialout "${APP_USER}" || true

echo "[4/6] directories"
install -d -o "${APP_USER}" -g "${APP_USER}" "${APP_ROOT}"
install -d -o "${APP_USER}" -g "${APP_USER}" "${APP_ROOT}/app"
install -d -o "${APP_USER}" -g "${APP_USER}" "${APP_ROOT}/data"
install -d -o "${APP_USER}" -g "${APP_USER}" "${APP_ROOT}/backups"
install -d -o "${APP_USER}" -g "${APP_USER}" "${APP_ROOT}/logs"

echo "[5/6] firewall baseline"
ufw allow OpenSSH >/dev/null || true
ufw allow in on tailscale0 to any port 8000 proto tcp >/dev/null 2>&1 || true

echo "[6/6] done"
cat <<EOF

Base install complete.

Next:
  1. Put repo at ${APP_ROOT}/app
  2. Create ${APP_ROOT}/.env from deploy/linux/env.production.example
  3. Install Tailscale, Cloudflared, Litestream from deploy/linux/scripts
  4. Copy systemd units after env/db are ready

EOF

