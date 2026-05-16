from pathlib import Path

from tools import service_controller as ctl


def test_controller_env_forces_truecolor(monkeypatch):
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("TERM", raising=False)

    env = ctl._env()

    assert env["COLORTERM"] == "truecolor"
    assert env["TERM"] == "xterm-256color"


def test_hot_restart_keeps_postgres_and_restarts_collector_last(monkeypatch):
    calls = []
    logs = []

    monkeypatch.setattr(ctl, "_ensure_pg", lambda: True)
    monkeypatch.setattr(ctl, "_stop_service", lambda name: calls.append(("stop", name)))
    monkeypatch.setattr(ctl, "_start_service", lambda name, module: calls.append(("start", name)))
    monkeypatch.setattr(ctl, "_is_running", lambda name: True)

    ctl._hot_restart_services(logs.append)

    assert calls == [
        ("stop", "collector"),
        ("stop", "cleaner"),
        ("start", "cleaner"),
        ("stop", "scorer"),
        ("start", "scorer"),
        ("stop", "telegram_bot"),
        ("start", "telegram_bot"),
        ("stop", "auto_trader"),
        ("start", "auto_trader"),
        ("start", "collector"),
    ]
    assert any("PostgreSQL 保持运行" in line for line in logs)
    assert any("热重启完成" in line for line in logs)


def test_start_all_restarts_existing_app_services_without_stopping_postgres(monkeypatch):
    calls = []

    monkeypatch.setattr(ctl, "_ensure_pg", lambda: calls.append(("pg", "ensure")) or True)
    monkeypatch.setattr(ctl, "_stop_app_services", lambda: calls.append(("app", "stop")))
    monkeypatch.setattr(ctl, "_start_service", lambda name, module: calls.append(("start", name)))

    ctl._start_all()

    assert calls == [
        ("pg", "ensure"),
        ("app", "stop"),
        ("start", "collector"),
        ("start", "cleaner"),
        ("start", "scorer"),
        ("start", "telegram_bot"),
        ("start", "auto_trader"),
    ]


def test_stop_service_kills_orphan_pgrep_pids_when_pid_file_missing(monkeypatch):
    killed = []

    monkeypatch.setattr(ctl, "_processes", {})
    monkeypatch.setattr(ctl, "_read_service_pid", lambda name: None)
    monkeypatch.setattr(ctl, "_service_pids_from_pgrep", lambda module: [1234])
    monkeypatch.setattr(ctl, "_terminate_pid", lambda pid, process_group=False: killed.append((pid, process_group)))
    monkeypatch.setattr(ctl, "_wait_pid_exit", lambda pid, timeout=5: True)

    ctl._stop_service("collector")

    assert killed == [(1234, False)]


def test_service_log_path_is_stable_tmp_file():
    assert ctl._service_log_path("collector") == Path("/tmp/oi-collector.log")
    assert ctl._service_log_path("telegram_bot") == Path("/tmp/oi-telegram.log")
    assert ctl._service_log_path("auto_trader") == Path("/tmp/oi-auto-trader.log")


def test_service_pid_path_is_stable_tmp_file():
    assert ctl._service_pid_path("collector") == Path("/tmp/oi-collector.pid")
    assert ctl._service_pid_path("telegram_bot") == Path("/tmp/oi-telegram.pid")
    assert ctl._service_pid_path("auto_trader") == Path("/tmp/oi-auto-trader.pid")


def test_status_log_collects_service_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(ctl, "_status_lines", lambda: ["collector: 运行中 PID 12"])

    path = ctl._write_status_log(tmp_path / "oi-radar.log")

    text = path.read_text(encoding="utf-8")
    assert "OI Radar status" in text
    assert "collector: 运行中 PID 12" in text
