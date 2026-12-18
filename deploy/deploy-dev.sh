#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_DIR="${DEPLOY_DIR:-/opt/dev/wcrs}"

mkdir -p "$DEPLOY_DIR"

rsync -a --delete \
  --exclude=".git" \
  --exclude=".git/" \
  --exclude=".venv" \
  --exclude=".venv/" \
  --exclude="__pycache__/" \
  --exclude=".pytest_cache/" \
  --exclude=".ruff_cache/" \
  --exclude=".env" \
  --exclude=".env.*" \
  --exclude="data/" \
  --exclude="notebooks/" \
  --exclude="docs/Brief.pdf" \
  "$SOURCE_DIR/" "$DEPLOY_DIR/"

BUILD_VERSION="${BUILD_VERSION:-$(git -C "$SOURCE_DIR" rev-parse --short HEAD 2>/dev/null || echo 0.1.0)}"
ENV_FILE="$DEPLOY_DIR/.env"

if [[ ! -f "$ENV_FILE" ]]; then
  (
    umask 077
    set -C
    cat > "$ENV_FILE" <<EOF
COMPOSE_PROJECT_NAME=dev-wcrs
COMPOSE_FILE=compose.yaml:compose.deploy.yaml
ENVIRONMENT=dev
BUILD_VERSION=${BUILD_VERSION}
API_PORT=8260
DB_PORT=15432
VM_PORT=18428
VL_PORT=19428
FLUENTBIT_PORT=12424
GRAFANA_PORT=13000
POSTGRES_PASSWORD=$(openssl rand -hex 24)
MIGRATOR_PASSWORD=$(openssl rand -hex 24)
APP_PASSWORD=$(openssl rand -hex 24)
MONITOR_PASSWORD=$(openssl rand -hex 24)
GRAFANA_ADMIN_USER=admin
GRAFANA_ADMIN_PASSWORD=$(openssl rand -hex 24)
EOF
  )
else
  (
    umask 077
    TMP_ENV="$(mktemp "${ENV_FILE}.tmp.XXXXXX")"
    if grep -q '^BUILD_VERSION=' "$ENV_FILE"; then
      awk -v ver="$BUILD_VERSION" '
        /^BUILD_VERSION=/ { print "BUILD_VERSION=" ver; next }
        { print }
      ' "$ENV_FILE" > "$TMP_ENV"
    else
      cat "$ENV_FILE" > "$TMP_ENV"
      printf 'BUILD_VERSION=%s\n' "$BUILD_VERSION" >> "$TMP_ENV"
    fi
    if ! grep -q '^MONITOR_PASSWORD=' "$TMP_ENV"; then
      printf 'MONITOR_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> "$TMP_ENV"
    fi
    chmod 600 "$TMP_ENV"
    mv "$TMP_ENV" "$ENV_FILE"
  )
fi

API_PORT="$(grep -E '^API_PORT=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
API_PORT="${API_PORT:-8260}"

cd "$DEPLOY_DIR"
docker compose up -d --build --remove-orphans

for _ in $(seq 1 30); do
  if curl -sf "http://127.0.0.1:${API_PORT}/health/ready" >/dev/null; then
    echo "dev-wcrs deployed cleanly on http://0.0.0.0:${API_PORT}"
    exit 0
  fi
  sleep 2
done

echo "dev-wcrs failed readiness check on http://127.0.0.1:${API_PORT}/health/ready" >&2
docker compose ps -a >&2 || true
docker compose logs --tail=50 migrate db >&2 || true
exit 1
