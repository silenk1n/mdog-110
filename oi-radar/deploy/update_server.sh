#!/usr/bin/env bash
# Pull latest code from GitHub master, sync to /opt/oi-radar, install deps,
# apply (idempotent) schema, restart services. Safe to run repeatedly.
set -euo pipefail

APP_USER="${APP_USER:-oi-radar}"
APP_DIR="${APP_DIR:-/opt/oi-radar}"
REPO_URL="${REPO_URL:-https://github.com/silenk1n/mdog-110.git}"
BRANCH="${BRANCH:-master}"
DB_NAME="${DB_NAME:-oi_radar}"
SERVICES=(oi-collector oi-cleaner oi-scorer oi-telegram oi-auto-trader)

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/update_server.sh" >&2
  exit 1
fi

if [[ ! -d "${APP_DIR}/.venv" ]]; then
  echo "ERROR: ${APP_DIR}/.venv missing. Run deploy/bootstrap_server.sh first." >&2
  exit 1
fi

tmp="$(mktemp -d)"
trap 'rm -rf "${tmp}"' EXIT

echo "==> Fetching ${REPO_URL}#${BRANCH}"
git clone --depth 1 --branch "${BRANCH}" "${REPO_URL}" "${tmp}/repo"

new_sha="$(git -C "${tmp}/repo" rev-parse HEAD)"
old_sha=""
if [[ -f "${APP_DIR}/.deployed_sha" ]]; then
  old_sha="$(cat "${APP_DIR}/.deployed_sha")"
fi

if [[ "${new_sha}" == "${old_sha}" ]]; then
  echo "==> Already up to date (${new_sha})"
  exit 0
fi

echo "==> Updating ${old_sha:-<none>} -> ${new_sha}"

# Drop Python test/runtime caches before rsync. Excluded cache directories can
# otherwise keep removed packages non-empty and block --delete from pruning them.
find "${APP_DIR}" -type d \( -name '__pycache__' -o -name '.pytest_cache' \) -prune -exec rm -rf {} +

# Sync code; preserve venv, runtime data, and secrets.
rsync -a --delete \
  --exclude 'config.toml' \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude '*.egg-info' \
  --exclude 'reports/' \
  --exclude 'data/' \
  --exclude '.deployed_sha' \
  "${tmp}/repo/oi-radar/" "${APP_DIR}/"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"

# Re-sync Python deps. Cheap if requirements unchanged.
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/python" -m pip install --upgrade pip --quiet
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/python" -m pip install -r "${APP_DIR}/requirements.txt" --quiet

# Apply schema (every CREATE in init.sql is idempotent).
if sudo -u postgres psql -d "${DB_NAME}" -tAc \
    "SELECT 1 FROM pg_available_extensions WHERE name='timescaledb'" | grep -q 1; then
  sudo -u postgres psql -d "${DB_NAME}" -f "${APP_DIR}/sql/init.sql" >/dev/null
else
  sudo -u postgres psql -d "${DB_NAME}" -f "${APP_DIR}/sql/init_dev.sql" >/dev/null
fi

# Refresh systemd units in case they changed.
install -m 0644 "${APP_DIR}/deploy/"*.service /etc/systemd/system/
install -m 0644 "${APP_DIR}/deploy/"*.timer /etc/systemd/system/ 2>/dev/null || true
install -m 0755 "${APP_DIR}/deploy/update_server.sh" /usr/local/bin/oi-update
systemctl daemon-reload

echo "==> Restarting services"
for svc in "${SERVICES[@]}"; do
  if systemctl is-enabled --quiet "${svc}" 2>/dev/null; then
    systemctl restart "${svc}" || echo "  WARN: ${svc} restart failed (see journalctl -u ${svc})"
  fi
done

echo "${new_sha}" > "${APP_DIR}/.deployed_sha"
chown "${APP_USER}:${APP_USER}" "${APP_DIR}/.deployed_sha"

echo "==> Update complete: ${new_sha}"
