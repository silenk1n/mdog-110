#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/oi-radar}"
ENV_FILE="${ENV_FILE:-/etc/oi-radar/oi-radar.env}"
LOG_FILE="${LOG_FILE:-${APP_DIR}/reports/oi-radar.log}"
LOG_LINES="${LOG_LINES:-300}"
SERVICES=(oi-collector oi-cleaner oi-scorer oi-telegram oi-auto-trader)
journal_args=()
for svc in "${SERVICES[@]}"; do
  journal_args+=("-u" "${svc}")
done

redact_log_stream() {
  sed -E 's/signature=[^"[:space:]&]+/signature=<redacted>/g'
}

# 加载 env 文件，让 Python 工具能读到 OI_RADAR_DSN 等变量。
# set -a 让后续 source 的变量自动导出给子进程。
if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "${ENV_FILE}"
  set +a
fi

usage() {
  cat <<'EOF'
Usage: serverctl.sh COMMAND

Commands:
  start           Start OI Radar services and retention timer
  stop            Stop OI Radar services
  restart         Restart OI Radar services
  status          Show systemd status
  logs            Follow service logs
  logfile         Write service status and recent logs to a file
  top             Print opportunity top scores
  risk            Print risk top scores
  storage         Print storage status
  cleanup         Dry-run retired-symbol cleanup
  cleanup-run     Execute retired-symbol cleanup
  cleanup-age     Dry-run broad age-based retention cleanup
  cleanup-age-run Execute broad age-based retention cleanup
  judgment-records Export recent judgment records and prune old exports
  update          Pull latest code from GitHub and restart services
  update-status   Show last deployed SHA and auto-update timer state
EOF
}

case "${1:-}" in
  start)
    sudo systemctl enable --now "${SERVICES[@]}"
    sudo systemctl enable --now oi-retention.timer 2>/dev/null || true
    sudo systemctl enable --now oi-judgment-records.timer 2>/dev/null || true
    sudo systemctl enable --now oi-update.timer 2>/dev/null || true
    ;;
  stop)
    sudo systemctl stop "${SERVICES[@]}"
    ;;
  restart)
    sudo systemctl restart "${SERVICES[@]}"
    ;;
  status)
    sudo systemctl status "${SERVICES[@]}" oi-retention.timer oi-judgment-records.timer oi-update.timer --no-pager
    ;;
  logs)
    sudo journalctl "${journal_args[@]}" -f
    ;;
  logfile)
    sudo mkdir -p "$(dirname "${LOG_FILE}")"
    {
      echo "OI Radar log snapshot"
      date -Is
      echo
      echo "== Services =="
      systemctl --no-pager --plain status "${SERVICES[@]}" || true
      echo
      echo "== Recent journal =="
      journalctl "${journal_args[@]}" -n "${LOG_LINES}" --no-pager | redact_log_stream
    } | sudo tee "${LOG_FILE}" >/dev/null
    echo "${LOG_FILE}"
    ;;
  top)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.score_cli top
    ;;
  risk)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.score_cli risk
    ;;
  storage)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.storage_maintenance --status
    ;;
  cleanup)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.storage_maintenance --auto-dry-run
    ;;
  cleanup-run)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.storage_maintenance --auto-execute
    ;;
  cleanup-age)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.storage_maintenance --dry-run
    ;;
  cleanup-age-run)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.storage_maintenance --execute
    ;;
  judgment-records)
    cd "${APP_DIR}"
    ./.venv/bin/python -m tools.judgment_records --output-dir "${APP_DIR}/reports/judgment-records" --lookback-hours 96 --retention-days 4
    ;;
  update)
    sudo bash "${APP_DIR}/deploy/update_server.sh"
    ;;
  update-status)
    if [[ -f "${APP_DIR}/.deployed_sha" ]]; then
      echo "Currently deployed: $(cat "${APP_DIR}/.deployed_sha")"
    else
      echo "No deployment SHA recorded yet."
    fi
    sudo systemctl status oi-update.timer --no-pager 2>/dev/null || \
      echo "oi-update.timer not installed"
    ;;
  *)
    usage
    exit 2
    ;;
esac
