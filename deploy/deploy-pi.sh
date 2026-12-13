#!/usr/bin/env bash
set -euo pipefail

LAN_SERVER="georgefahmy@192.168.68.89"
TUNNEL_SERVER="pi"
HOST="${1:-${DEPLOY_SERVER:-}}"
REMOTE_DIR="${REMOTE_DIR:-~/aerofuel_iq}"
PORT="${AEROFUEL_PORT:-5009}"
CONTAINER_NAME="aerofuel-iq"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ -z "${HOST}" ]; then
  if ssh -o ConnectTimeout=2 -o BatchMode=yes "${LAN_SERVER}" true 2>/dev/null; then
    HOST="${LAN_SERVER}"
  else
    HOST="${TUNNEL_SERVER}"
  fi
fi

echo "🧪 [1/4] Running local verification tests..."
cd "${PROJECT_DIR}"
if [ -x "${HOME}/.virtualenvs/aerofuel/bin/python3" ]; then
  "${HOME}/.virtualenvs/aerofuel/bin/python3" -m pytest
else
  python3 -m pytest
fi
if command -v node >/dev/null 2>&1; then
  node --check static/js/app.js
  node --check static/js/duo_layout.js
fi

echo "📦 [2/4] Syncing AeroFuel IQ code to ${HOST}:${REMOTE_DIR}..."
ssh "${HOST}" "mkdir -p ${REMOTE_DIR}/data ${REMOTE_DIR}/deploy"
rsync -avz --delete \
  --exclude '.git' \
  --exclude 'data' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude 'tests' \
  --exclude '.env' \
  "${PROJECT_DIR}/app.py" \
  "${PROJECT_DIR}/admin_insights.py" \
  "${PROJECT_DIR}/fbo_admin.py" \
  "${PROJECT_DIR}/requirements.txt" \
  "${PROJECT_DIR}/Dockerfile" \
  "${PROJECT_DIR}/docker-compose.yml" \
  "${PROJECT_DIR}/aerofuel" \
  "${PROJECT_DIR}/templates" \
  "${PROJECT_DIR}/static" \
  "${PROJECT_DIR}/deploy" \
  "${HOST}:${REMOTE_DIR}/"

if [ -d "${PROJECT_DIR}/data/faa_nasr" ]; then
  echo "🛫 Syncing FAA 28-Day NASR CSVs..."
  rsync -avz "${PROJECT_DIR}/data/faa_nasr/" "${HOST}:${REMOTE_DIR}/data/faa_nasr/"
fi

if [ -d "${PROJECT_DIR}/data" ]; then
  echo "🗂️  Seeding missing airport data & unified DB (preserving existing Pi database)..."
  rsync -avz --ignore-existing \
    --exclude '*.log' \
    --exclude '.airnav_cache' \
    --exclude '.airnav_cache/' \
    --exclude '.airnav_guard.db*' \
    --exclude '.airnav_route_cache' \
    --exclude '.pilot_reports.db*' \
    --exclude '.secret_key' \
    --exclude '*.db-wal' \
    --exclude '*.db-shm' \
    --exclude 'docker-compose.portal.yml' \
    --exclude 'docker-compose.local.yml' \
    "${PROJECT_DIR}/data/" \
    "${HOST}:${REMOTE_DIR}/data/"
fi

if [ -f "${PROJECT_DIR}/.env" ]; then
  echo "✉️  Seeding missing .env configuration (preserving existing Pi .env)..."
  rsync -avz --ignore-existing "${PROJECT_DIR}/.env" "${HOST}:${REMOTE_DIR}/.env"
  ssh "${HOST}" "cd ${REMOTE_DIR} && chmod 600 .env && (grep -q '^AEROFUEL_COOKIE_SECURE=' .env || echo 'AEROFUEL_COOKIE_SECURE=true' >> .env)"
fi

echo "🐳 [3/4] Building and starting ${CONTAINER_NAME} on port ${PORT}..."
ssh "${HOST}" "bash -s" <<EOF
set -euo pipefail
cd ${REMOTE_DIR}

PORTAL_SECRET="\$HOME/Documents/n890gf-home/data/.proxy_secret"
if [ -f "\$PORTAL_SECRET" ]; then
  cat > data/docker-compose.portal.yml <<YAML
services:
  aerofuel-iq:
    volumes:
      - \${PORTAL_SECRET}:/app/.proxy_secret:ro
YAML
fi

COMPOSE_FILES=(-f docker-compose.yml)
if [ -f data/docker-compose.portal.yml ]; then
  COMPOSE_FILES+=(-f data/docker-compose.portal.yml)
fi
if [ -f data/docker-compose.local.yml ]; then
  COMPOSE_FILES+=(-f data/docker-compose.local.yml)
fi

AEROFUEL_PORT=${PORT} docker compose "\${COMPOSE_FILES[@]}" up -d --build
EOF

echo "🩺 [4/4] Waiting for health check..."
ssh "${HOST}" "for i in \$(seq 1 20); do curl -fsS http://127.0.0.1:${PORT}/api/health && exit 0; sleep 1; done; echo 'Health check failed' >&2; exit 1"

echo ""
echo "✅ AeroFuel IQ is running on ${HOST} port ${PORT}."
echo "   Live URL: https://fuel.n890gf.com"
