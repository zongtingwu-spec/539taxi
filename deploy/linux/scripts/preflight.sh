#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="${APP_ROOT:-/opt/539taxi}"
APP_DIR="${APP_DIR:-${APP_ROOT}/app}"
DB_PATH="${DB_PATH:-${APP_ROOT}/data/taxi.db}"

echo "== identity =="
hostnamectl || true
id taxi || true

echo
echo "== network =="
ip -brief addr || true
tailscale ip -4 2>/dev/null || true
tailscale status 2>/dev/null || true

echo
echo "== services =="
systemctl --no-pager --full status taxi.service 2>/dev/null || true
systemctl --no-pager --full status taxi-asterisk-handler.service 2>/dev/null || true
systemctl --no-pager --full status taxi-radio-bridge.service 2>/dev/null || true
systemctl --no-pager --full status litestream-539taxi.service 2>/dev/null || true
systemctl --no-pager --full status asterisk.service 2>/dev/null || true
systemctl --no-pager --full status cloudflared.service 2>/dev/null || true

echo
echo "== app =="
test -d "${APP_DIR}" && cd "${APP_DIR}" && git status --short --branch || true
test -x "${APP_DIR}/.venv/bin/python" && "${APP_DIR}/.venv/bin/python" -V || true
test -x "${APP_DIR}/.venv/bin/python" && "${APP_DIR}/.venv/bin/python" -m py_compile main.py database.py dialogue.py asterisk_handler.py stt.py tts.py radio_bridge.py radio_tx.py || true

echo
echo "== db =="
ls -lah "${DB_PATH}"* 2>/dev/null || true
test -f "${DB_PATH}" && sqlite3 "${DB_PATH}" 'PRAGMA integrity_check;' || true

echo
echo "== audio / serial =="
aplay -l 2>/dev/null || true
arecord -l 2>/dev/null || true
ls -l /dev/ttyUSB* /dev/ttyACM* /dev/radio_ptt 2>/dev/null || true

echo
echo "== local health =="
curl -fsS --max-time 3 http://127.0.0.1:8000/health || true

