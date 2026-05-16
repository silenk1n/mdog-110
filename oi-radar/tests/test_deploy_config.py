from pathlib import Path


DEPLOY_DIR = Path(__file__).resolve().parents[1] / "deploy"
SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
ENV_FILE_LINE = "EnvironmentFile=/etc/oi-radar/oi-radar.env"

# Services that connect to Postgres as the app user need the shared env file
# for OI_RADAR_DSN. oi-update runs `git pull` + `psql -u postgres` as root and
# does not need it.
SERVICES_REQUIRING_ENV = {
    "oi-collector.service",
    "oi-cleaner.service",
    "oi-scorer.service",
    "oi-telegram.service",
    "oi-retention.service",
    "oi-auto-trader.service",
}


def test_systemd_units_load_shared_env_file():
    for service in DEPLOY_DIR.glob("*.service"):
        if service.name not in SERVICES_REQUIRING_ENV:
            continue
        assert ENV_FILE_LINE in service.read_text(encoding="utf-8"), service.name


def test_env_example_documents_required_dsn():
    env_example = DEPLOY_DIR / "oi-radar.env.example"
    text = env_example.read_text(encoding="utf-8")
    assert "OI_RADAR_DSN=" in text
    assert "CHANGE_ME" in text


def test_production_init_sql_is_idempotent_for_bootstrap_reruns():
    text = (SQL_DIR / "init.sql").read_text(encoding="utf-8")

    assert "CREATE TABLE raw." not in text
    assert "CREATE TABLE analytics." not in text
    assert "CREATE INDEX ON analytics.signals" not in text
    assert text.count("if_not_exists=>TRUE") == 8
    assert "CREATE TABLE IF NOT EXISTS raw.cleanup_history" in text
    assert "CREATE INDEX IF NOT EXISTS idx_cleanup_history_ts" in text


def test_auto_update_timer_and_service_present():
    timer = DEPLOY_DIR / "oi-update.timer"
    service = DEPLOY_DIR / "oi-update.service"
    update_script = DEPLOY_DIR / "update_server.sh"

    assert timer.exists()
    assert service.exists()
    assert update_script.exists()

    assert "OnUnitActiveSec=1h" in timer.read_text(encoding="utf-8")
    assert "ExecStart=/opt/oi-radar/deploy/update_server.sh" in service.read_text(encoding="utf-8")
    assert 'install -m 0755 "${APP_DIR}/deploy/update_server.sh" /usr/local/bin/oi-update' \
        in update_script.read_text(encoding="utf-8")
    # update_server.sh must be executable so systemd can run it directly.
    import os, stat
    mode = os.stat(update_script).st_mode
    assert mode & stat.S_IXUSR, "update_server.sh must be executable"


def test_update_script_is_idempotent_no_op_when_sha_matches():
    # The script's "already up to date" early-exit prevents needless restarts
    # every hour. This is a smoke check that the guard is wired up.
    text = (DEPLOY_DIR / "update_server.sh").read_text(encoding="utf-8")
    assert ".deployed_sha" in text
    assert "Already up to date" in text


def test_update_script_preserves_production_config_toml():
    text = (DEPLOY_DIR / "update_server.sh").read_text(encoding="utf-8")

    assert "--exclude 'config.toml'" in text


def test_update_script_prunes_python_caches_before_rsync_delete():
    text = (DEPLOY_DIR / "update_server.sh").read_text(encoding="utf-8")

    cleanup = 'find "${APP_DIR}" -type d'
    rsync = "rsync -a --delete"

    assert cleanup in text
    assert "__pycache__" in text
    assert ".pytest_cache" in text
    assert text.index(cleanup) < text.index(rsync)


def test_serverctl_exposes_lightweight_score_commands():
    text = (DEPLOY_DIR / "serverctl.sh").read_text(encoding="utf-8")

    assert "top             Print opportunity top scores" in text
    assert "risk            Print risk top scores" in text
    assert ".venv/bin/python -m tools.score_cli top" in text
    assert ".venv/bin/python -m tools.score_cli risk" in text


def test_serverctl_is_auto_trader_first_and_log_file_based():
    text = (DEPLOY_DIR / "serverctl.sh").read_text(encoding="utf-8")

    assert "SERVICES=(oi-collector oi-cleaner oi-scorer oi-telegram oi-auto-trader)" in text
    assert "logfile         Write service status and recent logs to a file" in text
    assert "journalctl \"${journal_args[@]}\" -f" in text
    assert "signature=<redacted>" in text


def test_judgment_records_exports_four_day_window():
    service_text = (DEPLOY_DIR / "oi-judgment-records.service").read_text(encoding="utf-8")
    serverctl_text = (DEPLOY_DIR / "serverctl.sh").read_text(encoding="utf-8")

    assert "--lookback-hours 96 --retention-days 4" in service_text
    assert "--lookback-hours 96 --retention-days 4" in serverctl_text


def test_sql_defines_telegram_push_audit_table():
    for sql_name in ("init.sql", "init_dev.sql"):
        text = (SQL_DIR / sql_name).read_text(encoding="utf-8")

        assert "CREATE TABLE IF NOT EXISTS analytics.telegram_pushes" in text
        assert "signal_id    bigint" in text
        assert "message_text text        NOT NULL" in text
        assert "telegram_pushes_sent_at_idx" in text
        assert "telegram_pushes_signal_idx" in text


def test_sql_defines_auto_trade_audit_table():
    for sql_name in ("init.sql", "init_dev.sql"):
        text = (SQL_DIR / sql_name).read_text(encoding="utf-8")

        assert "CREATE TABLE IF NOT EXISTS analytics.auto_trades" in text
        assert "signal_id        bigint" in text
        assert "mode             text        NOT NULL" in text
        assert "reject_reasons   jsonb" in text
        assert "auto_trades_signal_mode_idx" in text


def test_auto_trader_service_is_installed_but_not_bootstrap_enabled():
    service = DEPLOY_DIR / "oi-auto-trader.service"
    bootstrap = (DEPLOY_DIR / "bootstrap_server.sh").read_text(encoding="utf-8")
    update_script = (DEPLOY_DIR / "update_server.sh").read_text(encoding="utf-8")

    assert service.exists()
    text = service.read_text(encoding="utf-8")
    assert "EnvironmentFile=/etc/oi-radar/oi-radar.env" in text
    assert "ExecStart=/opt/oi-radar/.venv/bin/python -m auto_trader.main" in text
    assert "systemctl enable --now oi-auto-trader" not in bootstrap
    assert "oi-auto-trader" in update_script


def test_auto_trader_package_is_included():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert '"auto_trader*"' in text
    assert 'oi-auto-trader = "auto_trader.main:run"' in text
