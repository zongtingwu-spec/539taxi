#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

install -d -m 0755 /usr/share/keyrings
curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg \
  | tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null

echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared noble main' \
  > /etc/apt/sources.list.d/cloudflared.list

apt-get update
apt-get install -y cloudflared

cloudflared --version
cat <<'EOF'

Next manual steps:
  cloudflared tunnel login
  cloudflared tunnel create 539taxi-pc
  install -d /etc/cloudflared
  cp deploy/linux/cloudflared-config.yml.example /etc/cloudflared/config.yml
  # edit tunnel UUID and credentials path
  cloudflared tunnel route dns 539taxi-pc 539taxi.jinti.studio
  cloudflared service install --config /etc/cloudflared/config.yml
  systemctl enable --now cloudflared

EOF

