#!/usr/bin/env bash
set -euo pipefail

LAN_SERVER="${AEROFUEL_LAN_SERVER:-}"
TUNNEL_SERVER="${AEROFUEL_TUNNEL_SERVER:-pi}"
HOST="${1:-${DEPLOY_SERVER:-}}"
REMOTE_DIR="${REMOTE_DIR:-/media/georgefahmy/SSD1/apps/avgas_map}"
PORT="${AEROFUEL_PORT:-5009}"
CONTAINER_NAME="aerofuel-iq"
PYTHON_BASE_IMAGE="python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"

if ! [[ "${PORT}" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "❌ Invalid AEROFUEL_PORT: '${PORT}' (must be an integer between 1 and 65535)" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ -z "${HOST}" ]; then
  if [ -n "${LAN_SERVER}" ] && ssh -o ConnectTimeout=2 -o BatchMode=yes "${LAN_SERVER}" true 2>/dev/null; then
    HOST="${LAN_SERVER}"
  else
    HOST="${TUNNEL_SERVER}"
  fi
fi

echo "🧪 [1/4] Running local verification tests..."
cd "${PROJECT_DIR}"
if [ -x "${HOME}/.virtualenvs/aerofuel/bin/python3" ]; then
  "${HOME}/.virtualenvs/aerofuel/bin/python3" -m pytest
  if [ -x "${HOME}/.virtualenvs/aerofuel/bin/pip-audit" ] && [ -f "requirements.lock" ]; then
    echo "🔍 Running pip-audit against requirements.lock..."
    "${HOME}/.virtualenvs/aerofuel/bin/pip-audit" -r requirements.lock
  fi
else
  python3 -m pytest
fi
if command -v node >/dev/null 2>&1; then
  for js_file in static/js/*.js; do
    [ -f "${js_file}" ] && node --check "${js_file}"
  done
fi

echo "📦 [2/4] Syncing AvGas Map code to ${HOST}:${REMOTE_DIR}..."
ssh "${HOST}" bash -s -- "${REMOTE_DIR}" <<'EOF'
set -euo pipefail
TARGET_DIR="${1}"
if [[ "${TARGET_DIR}" == "~/"* ]]; then
  TARGET_DIR="${HOME}/${TARGET_DIR#~/}"
elif [[ "${TARGET_DIR}" == "~" ]]; then
  TARGET_DIR="${HOME}"
fi
if [[ "${TARGET_DIR}" == "/media/georgefahmy/SSD1/"* || "${TARGET_DIR}" == "/media/georgefahmy/SSD1" ]]; then
  if ! mountpoint -q /media/georgefahmy/SSD1; then
    echo "❌ Refusing to deploy: /media/georgefahmy/SSD1 is NOT mounted (would write to SD card!)." >&2
    exit 1
  fi
fi
mkdir -p "${TARGET_DIR}/data" "${TARGET_DIR}/deploy"
NON_OWNER_COUNT="$(find "${TARGET_DIR}/data" -maxdepth 3 ! -user "$(id -u)" 2>/dev/null | wc -l | tr -d ' ')"
if [ "${NON_OWNER_COUNT}" != "0" ]; then
  echo "🔧 Migrating ${NON_OWNER_COUNT} root-owned file(s) in ${TARGET_DIR}/data to $(id -un) ($(id -u):$(id -g))..."
  if sudo -n chown -R "$(id -u):$(id -g)" "${TARGET_DIR}/data" 2>/dev/null; then
    echo "   Fixed ownership via sudo chown."
  elif docker run --rm -v "${TARGET_DIR}/data:/data" python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 chown -R "$(id -u):$(id -g)" /data 2>/dev/null; then
    echo "   Fixed ownership via Docker helper container."
  else
    echo "⚠️  Could not auto-chown ${TARGET_DIR}/data. Run on Pi: sudo chown -R $(id -u):$(id -g) ${TARGET_DIR}/data" >&2
  fi
fi
EOF

RSYNC_ITEMS=(
  "${PROJECT_DIR}/app.py"
  "${PROJECT_DIR}/admin_insights.py"
  "${PROJECT_DIR}/fbo_admin.py"
  "${PROJECT_DIR}/warmer_worker.py"
  "${PROJECT_DIR}/requirements.txt"
  "${PROJECT_DIR}/requirements.lock"
  "${PROJECT_DIR}/Dockerfile"
  "${PROJECT_DIR}/docker-compose.yml"
  "${PROJECT_DIR}/aerofuel"
  "${PROJECT_DIR}/templates"
  "${PROJECT_DIR}/static"
  "${PROJECT_DIR}/deploy"
)
if [ -f "${PROJECT_DIR}/.dockerignore" ]; then
  RSYNC_ITEMS+=("${PROJECT_DIR}/.dockerignore")
fi

rsync -avz --delete \
  --exclude '.git' \
  --exclude '/data' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude 'tests' \
  --exclude '.env' \
  --exclude '.env.*' \
  "${RSYNC_ITEMS[@]}" \
  "${HOST}:${REMOTE_DIR}/"

if [ -d "${PROJECT_DIR}/data/faa_nasr" ]; then
  echo "🛫 Syncing FAA 28-Day NASR CSVs..."
  rsync -avz "${PROJECT_DIR}/data/faa_nasr/" "${HOST}:${REMOTE_DIR}/data/faa_nasr/"
fi

if [ -f "${PROJECT_DIR}/data/faa_sua.json" ]; then
  echo "🛡️  Syncing FAA Special Use Airspace (SUA) polygons..."
  rsync -avz "${PROJECT_DIR}/data/faa_sua.json" "${HOST}:${REMOTE_DIR}/data/faa_sua.json"
fi

if [ -f "${PROJECT_DIR}/data/us_terrain_grid.bin.gz" ]; then
  echo "⛰️  Syncing offline US terrain DEM grid..."
  rsync -avz "${PROJECT_DIR}/data/us_terrain_grid.bin.gz" "${HOST}:${REMOTE_DIR}/data/us_terrain_grid.bin.gz"
fi

if [ -f "${PROJECT_DIR}/data/na_terrain_grid.bin.gz" ]; then
  echo "🏔️  Syncing offline North America + Alaska terrain DEM grid..."
  rsync -avz "${PROJECT_DIR}/data/na_terrain_grid.bin.gz" "${HOST}:${REMOTE_DIR}/data/na_terrain_grid.bin.gz"
fi

if [ -f "${PROJECT_DIR}/data/ca_sua.json" ]; then
  echo "🍁 Syncing Canadian Class F airspace (CYR/CYA/CYD) polygons..."
  rsync -avz "${PROJECT_DIR}/data/ca_sua.json" "${HOST}:${REMOTE_DIR}/data/ca_sua.json"
fi

if [ -f "${PROJECT_DIR}/data/customs_aoe.json" ]; then
  echo "🛂 Syncing CBSA & US CBP Customs AOE directory..."
  rsync -avz "${PROJECT_DIR}/data/customs_aoe.json" "${HOST}:${REMOTE_DIR}/data/customs_aoe.json"
fi

if [ -d "${PROJECT_DIR}/data" ]; then
  echo "🗂️  Seeding missing airport reference CSVs (preserving existing Pi database)..."
  rsync -avz --ignore-existing \
    --exclude '*.log' \
    --exclude '*.log.*' \
    --exclude '*.lock' \
    --exclude '.airnav_cache' \
    --exclude '.airnav_cache/' \
    --exclude '.airnav_guard.db*' \
    --exclude '.airnav_route_cache' \
    --exclude '.pilot_reports.db*' \
    --exclude '.secret_key' \
    --exclude 'aerofuel.db' \
    --exclude 'aerofuel.db*' \
    --exclude '*.db-wal' \
    --exclude '*.db-shm' \
    --exclude 'backup_pub.crt' \
    --exclude 'docker-compose.portal.yml' \
    --exclude 'docker-compose.local.yml' \
    "${PROJECT_DIR}/data/" \
    "${HOST}:${REMOTE_DIR}/data/"
fi

# Never copy local dev .env onto production; verify target .env exists on Pi instead
ssh "${HOST}" bash -s -- "${REMOTE_DIR}" <<'EOF'
set -euo pipefail
TARGET_DIR="${1}"
if [ ! -f "${TARGET_DIR}/.env" ]; then
  echo "⚠️  WARNING: ${TARGET_DIR}/.env does not exist on Pi. Provision production secrets directly on the Pi before exposing publicly." >&2
fi
EOF

echo "🐳 [3/4] Hardening permissions, building, and starting ${CONTAINER_NAME} on port ${PORT}..."
ssh "${HOST}" bash -s -- "${REMOTE_DIR}" "${PORT}" <<'EOF'
set -euo pipefail
TARGET_DIR="${1}"
PORT="${2}"
if [[ "${TARGET_DIR}" == "~/"* ]]; then
  TARGET_DIR="${HOME}/${TARGET_DIR#~/}"
elif [[ "${TARGET_DIR}" == "~" ]]; then
  TARGET_DIR="${HOME}"
fi
if [[ "${TARGET_DIR}" == "/media/georgefahmy/SSD1/"* || "${TARGET_DIR}" == "/media/georgefahmy/SSD1" ]]; then
  if ! mountpoint -q /media/georgefahmy/SSD1; then
    echo "❌ Refusing to start container: /media/georgefahmy/SSD1 is NOT mounted." >&2
    exit 1
  fi
fi

cd "${TARGET_DIR}"

# Always harden .env permissions and enforce secure session cookies on the Pi
if [ -f ".env" ]; then
  chmod 600 ".env"
  if ! grep -q '^AEROFUEL_COOKIE_SECURE=' ".env"; then
    printf '\nAEROFUEL_COOKIE_SECURE=true\n' >> ".env"
  fi
fi

# Tighten data/ directory and sensitive runtime file permissions (owned by Pi UID 1000 for non-root container)
mkdir -p "data"
NON_OWNER_COUNT="$(find data -maxdepth 3 ! -user "$(id -u)" 2>/dev/null | wc -l | tr -d ' ')"
if [ "${NON_OWNER_COUNT}" != "0" ]; then
  echo "⚠️  Found ${NON_OWNER_COUNT} file(s) in ${TARGET_DIR}/data not owned by $(id -un) (likely from an earlier root container)." >&2
  if sudo -n chown -R "$(id -u):$(id -g)" "data" 2>/dev/null; then
    echo "🔧 Fixed ownership on ${TARGET_DIR}/data for non-root container user."
  elif docker run --rm -v "${TARGET_DIR}/data:/data" python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 chown -R "$(id -u):$(id -g)" /data 2>/dev/null; then
    echo "🔧 Fixed ownership on ${TARGET_DIR}/data via Docker helper container."
  else
    echo "   Run once on the Pi: sudo chown -R $(id -u):$(id -g) ${TARGET_DIR}/data" >&2
  fi
fi
chmod 750 "data" 2>/dev/null || true
shopt -s nullglob
for sensitive_file in data/aerofuel.db data/aerofuel.db-wal data/aerofuel.db-shm data/aerofuel.log data/aerofuel.log.* data/warmer.log data/warmer.log.* data/*.lock data/.secret_key; do
  if [ -f "${sensitive_file}" ]; then
    chmod 600 "${sensitive_file}" 2>/dev/null || true
  fi
done
shopt -u nullglob

PORTAL_SECRET="${HOME}/Documents/n890gf-home/data/.proxy_secret"
if [ -f "${PORTAL_SECRET}" ]; then
  cat > data/docker-compose.portal.yml <<YAML
services:
  aerofuel-iq:
    volumes:
      - ${PORTAL_SECRET}:/app/.proxy_secret:ro
YAML
  chmod 600 data/docker-compose.portal.yml 2>/dev/null || true
fi

COMPOSE_FILES=(-f docker-compose.yml)
if [ -f data/docker-compose.portal.yml ]; then
  COMPOSE_FILES+=(-f data/docker-compose.portal.yml)
fi
if [ -f data/docker-compose.local.yml ]; then
  COMPOSE_FILES+=(-f data/docker-compose.local.yml)
fi

AEROFUEL_PORT="${PORT}" docker compose "${COMPOSE_FILES[@]}" up -d --build
EOF

echo "🩺 [4/4] Waiting for health check..."
ssh "${HOST}" bash -s -- "${PORT}" <<'EOF'
set -euo pipefail
PORT="${1}"
for _ in $(seq 1 20); do
  if curl -fsS "http://127.0.0.1:${PORT}/api/health"; then
    exit 0
  fi
  sleep 1
done
echo "Health check failed" >&2
exit 1
EOF

echo ""
echo "✅ AvGas Map is running on ${HOST} port ${PORT}."
echo "   Live URL: https://avgas-map.com"
