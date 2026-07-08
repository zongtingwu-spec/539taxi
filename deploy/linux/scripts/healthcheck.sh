#!/usr/bin/env bash
set -euo pipefail

DB_PATH="${DB_PATH:-/opt/539taxi/data/taxi.db}"

fail=0

check() {
  local name="$1"
  shift
  if "$@"; then
    echo "[OK] ${name}"
  else
    echo "[FAIL] ${name}"
    fail=1
  fi
}

check "taxi.service active" systemctl is-active --quiet taxi.service
check "app health" curl -fsS --max-time 3 http://127.0.0.1:8000/health
check "driver page" curl -fsSI --max-time 3 http://127.0.0.1:8000/driver_app.html
check "db exists" test -f "${DB_PATH}"
check "db integrity" sqlite3 "${DB_PATH}" "PRAGMA integrity_check;"

if systemctl list-unit-files | grep -q '^asterisk.service'; then
  check "asterisk active" systemctl is-active --quiet asterisk.service
fi

if command -v litestream >/dev/null 2>&1; then
  litestream status -config /etc/litestream.yml || true
fi

exit "${fail}"

