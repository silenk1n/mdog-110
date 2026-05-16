from __future__ import annotations

import argparse
import os
import signal
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parents[1]
VENV_PYTHON = str(PROJECT_DIR / ".venv" / "bin" / "python")
ENV_FILE = PROJECT_DIR / "env.local"
PGDATA = os.path.expanduser("~/pgdata")
PG_BIN = "/usr/lib/postgresql/18/bin"
BEIJING_TZ = timezone(timedelta(hours=8), "BJT")

SERVICES = [
    ("collector", "collector.main"),
    ("cleaner", "cleaner.main"),
    ("scorer", "scorer.main"),
    ("telegram_bot", "telegram_bot.main"),
    ("auto_trader", "auto_trader.main"),
]

SERVICE_LABELS = {
    "collector": "采集器",
    "cleaner": "清洗器",
    "scorer": "评分器",
    "telegram_bot": "Telegram",
    "auto_trader": "自动交易",
}

_SHORT_NAMES = {
    "telegram_bot": "telegram",
    "auto_trader": "auto-trader",
}


def _short_name(name: str) -> str:
    return _SHORT_NAMES.get(name, name)


_processes: dict[str, subprocess.Popen | None] = {}


def _env() -> dict:
    env = os.environ.copy()
    env.update(_color_env(env))
    env["OI_RADAR_DSN"] = "postgresql://oi_radar@localhost:5433/oi_radar"
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("export ") and "=" in line:
                k, v = line.replace("export ", "", 1).split("=", 1)
                v = v.strip().strip('"').strip("'")
                if k in (
                    "OI_RADAR_TELEGRAM_BOT_TOKEN",
                    "OI_RADAR_TELEGRAM_CHAT_ID",
                    "OI_RADAR_TELEGRAM_PROXY_URL",
                ):
                    env[k] = v
    return env


def _color_env(base: dict | None = None) -> dict:
    env = base or {}
    return {
        "COLORTERM": env.get("COLORTERM") or "truecolor",
        "TERM": env.get("TERM") or "xterm-256color",
    }


def _ensure_pg():
    if subprocess.run(
        [f"{PG_BIN}/pg_isready", "-h", "localhost", "-p", "5433", "-q"],
        capture_output=True,
    ).returncode == 0:
        return True
    subprocess.run(
        [f"{PG_BIN}/pg_ctl", "-D", PGDATA, "-l", f"{PGDATA}/logfile", "start"],
        capture_output=True,
    )
    time.sleep(1)
    return subprocess.run(
        [f"{PG_BIN}/pg_isready", "-h", "localhost", "-p", "5433", "-q"],
        capture_output=True,
    ).returncode == 0


def _service_log_path(name: str) -> Path:
    return Path(f"/tmp/oi-{_short_name(name)}.log")


def _service_pid_path(name: str) -> Path:
    return Path(f"/tmp/oi-{_short_name(name)}.pid")


def _read_service_pid(name: str) -> int | None:
    try:
        return int(_service_pid_path(name).read_text(encoding="utf-8").strip())
    except (FileNotFoundError, ValueError):
        return None


def _pid_running(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _service_pids_from_pgrep(module: str) -> list[int]:
    pattern = f"python.*-m {module}"
    try:
        result = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    except FileNotFoundError:
        return []
    if result.returncode not in (0, 1):
        return []
    current = os.getpid()
    pids = []
    for line in result.stdout.splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid != current:
            pids.append(pid)
    return pids


def _terminate_pid(pid: int, process_group: bool = False):
    try:
        if process_group:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return


def _kill_pid(pid: int, process_group: bool = False):
    try:
        if process_group:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


def _wait_pid_exit(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while _pid_running(pid) and time.time() < deadline:
        time.sleep(0.1)
    return not _pid_running(pid)


def _service_pid(name: str) -> int | None:
    proc = _processes.get(name)
    if proc and proc.poll() is None:
        return proc.pid
    pid = _read_service_pid(name)
    return pid if _pid_running(pid) else None


def _module_for(name: str) -> str:
    for svc_name, module in SERVICES:
        if svc_name == name:
            return module
    raise KeyError(name)


def _is_running(name: str) -> bool:
    return _service_pid(name) is not None


def _start_service(name: str, module: str):
    global _processes
    if _is_running(name):
        return
    log_file = _service_log_path(name)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    out = open(log_file, "ab", buffering=0)
    proc = subprocess.Popen(
        [VENV_PYTHON, "-m", module],
        cwd=str(PROJECT_DIR),
        env=_env(),
        stdout=out,
        stderr=subprocess.STDOUT,
        preexec_fn=os.setsid,
    )
    proc._oi_log_file = out
    _processes[name] = proc
    _service_pid_path(name).write_text(str(proc.pid), encoding="utf-8")


def _stop_service(name: str):
    global _processes
    proc = _processes.get(name)
    managed_pids: list[int] = []
    orphan_pids: list[int] = []
    if proc and proc.poll() is None:
        managed_pids.append(proc.pid)
    pid_file_pid = _read_service_pid(name)
    if pid_file_pid:
        managed_pids.append(pid_file_pid)
    try:
        module = _module_for(name)
    except KeyError:
        module = ""
    if module:
        orphan_pids.extend(_service_pids_from_pgrep(module))
    managed_set = set(managed_pids)
    orphan_pids = [pid for pid in orphan_pids if pid not in managed_set]

    for pid in sorted(managed_set):
        _terminate_pid(pid, process_group=True)
    for pid in orphan_pids:
        _terminate_pid(pid, process_group=False)
    for pid in sorted(managed_set):
        if not _wait_pid_exit(pid):
            _kill_pid(pid, process_group=True)
    for pid in orphan_pids:
        if not _wait_pid_exit(pid):
            _kill_pid(pid, process_group=False)
    if proc and proc.poll() is None:
        try:
            proc.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            pass
    if proc and hasattr(proc, "_oi_log_file"):
        try:
            proc._oi_log_file.close()
        except Exception:
            pass
    try:
        _service_pid_path(name).unlink()
    except FileNotFoundError:
        pass
    _processes[name] = None


def _stop_all():
    for name, _ in SERVICES:
        _stop_service(name)
    subprocess.run([f"{PG_BIN}/pg_ctl", "-D", PGDATA, "stop"], capture_output=True)


def _stop_app_services():
    for name, _ in SERVICES:
        _stop_service(name)


def _start_all():
    _ensure_pg()
    _stop_app_services()
    for name, module in SERVICES:
        _start_service(name, module)


def _hot_restart_services(log: Callable[[str], None]):
    log("热重启开始，PostgreSQL 保持运行")
    if not _ensure_pg():
        log("PostgreSQL 未运行，热重启中止")
        return

    def restart(name: str):
        label = SERVICE_LABELS.get(name, name)
        log(f"停止 {label} ...")
        _stop_service(name)
        log(f"启动 {label} ...")
        _start_service(name, _module_for(name))
        proc = _processes.get(name)
        pid = proc.pid if proc and proc.poll() is None else "-"
        status = "运行中" if _is_running(name) else "未启动"
        log(f"{label} {status} PID {pid}")

    log("先暂停采集器，避免重启监听器时继续写入")
    _stop_service("collector")
    for name, _ in SERVICES:
        if name == "collector":
            continue
        restart(name)
    log("最后启动采集器")
    _start_service("collector", _module_for("collector"))
    proc = _processes.get("collector")
    pid = proc.pid if proc and proc.poll() is None else "-"
    status = "运行中" if _is_running("collector") else "未启动"
    log(f"采集器 {status} PID {pid}")
    log("热重启完成")


def _status_lines() -> list[str]:
    pg_ok = subprocess.run(
        [f"{PG_BIN}/pg_isready", "-h", "localhost", "-p", "5433", "-q"],
        capture_output=True,
    ).returncode == 0
    lines = [f"PostgreSQL: {'运行中' if pg_ok else '未启动'}"]
    for name, _ in SERVICES:
        label = SERVICE_LABELS.get(name, name)
        pid = _service_pid(name) or "-"
        status = "运行中" if _is_running(name) else "已停止"
        lines.append(f"{label}: {status} PID {pid} log={_service_log_path(name)}")
    return lines


def _write_status_log(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).astimezone(BEIJING_TZ)
    lines = [f"OI Radar status {now:%Y-%m-%d %H:%M:%S %Z}", ""]
    lines.extend(_status_lines())
    lines.append("")
    for name, _ in SERVICES:
        lines.append(f"--- {SERVICE_LABELS.get(name, name)} {_service_log_path(name)} ---")
        try:
            tail = _service_log_path(name).read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        except FileNotFoundError:
            tail = ["(no log file)"]
        lines.extend(tail)
        lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run():
    parser = argparse.ArgumentParser(description="OI Radar service controller")
    parser.add_argument(
        "action",
        nargs="?",
        default="start",
        choices=["start", "stop", "status", "restart", "logfile"],
        help="start services, stop services, print status, restart services, or write a status log",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_DIR / "reports" / "oi-radar.log",
        help="status log path for the logfile action",
    )
    args = parser.parse_args()

    if args.action == "stop":
        _stop_all()
        print("所有服务已停止")
        return
    if args.action == "restart":
        _hot_restart_services(print)
        return
    if args.action == "logfile":
        path = _write_status_log(args.output)
        print(f"写入 {path}")
        return
    if args.action == "start":
        _start_all()
        time.sleep(1)

    if args.action in ("start", "status"):
        if args.action == "status":
            _ensure_pg()
        print("\n".join(_status_lines()))


if __name__ == "__main__":
    run()
