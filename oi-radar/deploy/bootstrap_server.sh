#!/usr/bin/env bash
set -euo pipefail

APP_USER="${APP_USER:-oi-radar}"
APP_DIR="${APP_DIR:-/opt/oi-radar}"
REPO_URL="${REPO_URL:-https://github.com/silenk1n/mdog-110.git}"
BRANCH="${BRANCH:-master}"
DB_NAME="${DB_NAME:-oi_radar}"
DB_USER="${DB_USER:-oi_radar}"
ENV_DIR="${ENV_DIR:-/etc/oi-radar}"
ENV_FILE="${ENV_FILE:-${ENV_DIR}/oi-radar.env}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/bootstrap_server.sh"
  exit 1
fi

echo "==> Installing system packages"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  ca-certificates curl git openssl postgresql postgresql-contrib \
  python3 python3-venv python3-pip rsync sudo

echo "==> Creating app user and directories"
id -u "${APP_USER}" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "${APP_USER}"
mkdir -p "${APP_DIR}" "${ENV_DIR}"

tmp="$(mktemp -d)"
trap 'rm -rf "${tmp}"' EXIT

echo "==> Fetching ${REPO_URL}#${BRANCH}"
git clone --depth 1 --branch "${BRANCH}" "${REPO_URL}" "${tmp}/repo"
rsync -a --delete "${tmp}/repo/oi-radar/" "${APP_DIR}/"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"

echo "==> Creating Python virtualenv"
sudo -u "${APP_USER}" python3 -m venv "${APP_DIR}/.venv"
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/python" -m pip install --upgrade pip
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/python" -m pip install -r "${APP_DIR}/requirements.txt"

first_run=0
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "==> Creating ${ENV_FILE}"
  db_password="$(openssl rand -base64 24 | tr -d '\n')"
  sed "s#postgresql://oi_radar:CHANGE_ME@localhost/oi_radar#postgresql://${DB_USER}:${db_password}@localhost/${DB_NAME}#" \
    "${APP_DIR}/deploy/oi-radar.env.example" > "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  first_run=1
else
  db_password="$(sed -n "s#^OI_RADAR_DSN=postgresql://${DB_USER}:\\([^@]*\\)@localhost/${DB_NAME}#\\1#p" "${ENV_FILE}" | head -n 1)"
  if [[ -z "${db_password}" ]]; then
    echo "ERROR: failed to extract DB password from ${ENV_FILE}." >&2
    echo "  Expected DSN of the form OI_RADAR_DSN=postgresql://${DB_USER}:<password>@localhost/${DB_NAME}" >&2
    echo "  Edit ${ENV_FILE} to match this format, or remove the file to regenerate from scratch." >&2
    exit 1
  fi
fi

echo "==> Configuring PostgreSQL"
systemctl enable --now postgresql
if [[ "${first_run}" -eq 1 ]]; then
  # Only set the password during first-run provisioning. Subsequent invocations
  # leave existing role passwords alone — silently rotating them would kick all
  # running services off the database.
  sudo -u postgres psql -v ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${DB_USER}') THEN
    CREATE ROLE ${DB_USER} LOGIN PASSWORD '${db_password}';
  ELSE
    ALTER ROLE ${DB_USER} WITH PASSWORD '${db_password}';
  END IF;
END
\$\$;
SELECT 'CREATE DATABASE ${DB_NAME} OWNER ${DB_USER}'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '${DB_NAME}')\\gexec
SQL
else
  echo "==> ${ENV_FILE} already present; skipping role password update."
  sudo -u postgres psql -v ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${DB_USER}') THEN
    CREATE ROLE ${DB_USER} LOGIN PASSWORD '${db_password}';
  END IF;
END
\$\$;
SELECT 'CREATE DATABASE ${DB_NAME} OWNER ${DB_USER}'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '${DB_NAME}')\\gexec
SQL
fi

echo "==> Initializing database schema"
if sudo -u postgres psql -d "${DB_NAME}" -tAc "SELECT 1 FROM pg_available_extensions WHERE name='timescaledb'" | grep -q 1; then
  sudo -u postgres psql -d "${DB_NAME}" -c "CREATE EXTENSION IF NOT EXISTS timescaledb;"
  sudo -u postgres psql -d "${DB_NAME}" -f "${APP_DIR}/sql/init.sql"
else
  sudo -u postgres psql -d "${DB_NAME}" -f "${APP_DIR}/sql/init_dev.sql"
fi

echo "==> Granting app database privileges"
sudo -u postgres psql -d "${DB_NAME}" -v app_user="${DB_USER}" <<'SQL'
GRANT USAGE ON SCHEMA raw, analytics TO :"app_user";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA raw, analytics TO :"app_user";
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA raw, analytics TO :"app_user";
ALTER DEFAULT PRIVILEGES IN SCHEMA raw GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_user";
ALTER DEFAULT PRIVILEGES IN SCHEMA analytics GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_user";
ALTER DEFAULT PRIVILEGES IN SCHEMA raw GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO :"app_user";
ALTER DEFAULT PRIVILEGES IN SCHEMA analytics GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO :"app_user";
SQL

echo "==> Installing systemd units"
install -m 0644 "${APP_DIR}/deploy/"*.service /etc/systemd/system/
install -m 0644 "${APP_DIR}/deploy/"*.timer /etc/systemd/system/ 2>/dev/null || true
systemctl daemon-reload
systemctl enable --now oi-collector oi-cleaner oi-scorer
if grep -q '^OI_RADAR_TELEGRAM_BOT_TOKEN=.' "${ENV_FILE}" && grep -q '^OI_RADAR_TELEGRAM_CHAT_ID=.' "${ENV_FILE}"; then
  systemctl enable --now oi-telegram
else
  echo "==> Telegram env is blank; oi-telegram installed but not started."
fi
if [[ -f /etc/systemd/system/oi-retention.timer ]]; then
  systemctl enable --now oi-retention.timer
fi
if [[ -f /etc/systemd/system/oi-judgment-records.timer ]]; then
  systemctl enable --now oi-judgment-records.timer
fi
# oi-update.timer is intentionally NOT auto-enabled.
# Update manually: sudo oi-update   (or: sudo serverctl.sh update)

# Install the global oi-update shortcut.
install -m 0755 "${APP_DIR}/deploy/update_server.sh" /usr/local/bin/oi-update

# Pin the deployed SHA so future `oi-update` runs can detect "nothing new".
deployed_sha="$(git -C "${tmp}/repo" rev-parse HEAD 2>/dev/null || echo "")"
if [[ -n "${deployed_sha}" ]]; then
  echo "${deployed_sha}" > "${APP_DIR}/.deployed_sha"
  chown "${APP_USER}:${APP_USER}" "${APP_DIR}/.deployed_sha"
fi

echo "==> Done"
echo "Edit secrets: ${ENV_FILE}"
echo "Pull updates anytime: sudo oi-update"
echo "Status: systemctl status oi-collector oi-cleaner oi-scorer oi-telegram oi-retention.timer oi-judgment-records.timer"
