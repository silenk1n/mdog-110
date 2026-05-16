"""Regression tests for cmd_add and cmd_remove.

The previous implementation used naive string substitution and broke on
multi-line TOML arrays. These tests assert structural correctness against
a realistic multi-line config fixture.
"""
import asyncio
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import pytest

import telegram_bot.commands as commands
from telegram_bot.commands import cmd_add, cmd_remove


CONFIG_FIXTURE = """\
[binance]
base_url = "https://fapi.binance.com"

[collector]
symbols = [
    "AAAUSDT",
    "BBBUSDT",
    "CCCUSDT",
]
poll_offset_seconds = 10

[db]
dsn = ""
schema = "default"
"""

FULL_MODE_FIXTURE = """\
[collector]
symbols = ["*"]
symbols_exclude = [
    "OLDUSDT",
]

[db]
dsn = ""
schema = "default"
"""


class StatusPool:
    def __init__(self, *, kline_rows=5280, score_rows=2224, latest_kline=None):
        self.kline_rows = kline_rows
        self.score_rows = score_rows
        self.latest_kline = latest_kline

    async def fetchrow(self, query, *args):
        if "kline_rows" in query and "score_rows" in query:
            return {
                "kline_rows": self.kline_rows,
                "score_rows": self.score_rows,
                "latest_kline": self.latest_kline,
            }
        return {"bytes": 1024, "approx_rows": 12}


async def fake_storage_status(pool, cfg, schema="default", path="/"):
    gib = 1024 ** 3
    mib = 1024 ** 2
    return {
        "disk": {"used": int(6.1 * gib), "total": 40 * gib, "free": int(33.9 * gib)},
        "db_size": int(82.4 * mib),
        "tables": [],
        "retention": {},
    }


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(CONFIG_FIXTURE, encoding="utf-8")
    return p


def _read_symbols(path: Path) -> list[str]:
    with open(path, "rb") as f:
        return tomllib.load(f)["collector"]["symbols"]


def test_cmd_add_appends_to_multiline_array(config_file):
    msg = asyncio.run(cmd_add(None, "newusdt", str(config_file)))
    assert "已加入" in msg
    assert _read_symbols(config_file) == ["AAAUSDT", "BBBUSDT", "CCCUSDT", "NEWUSDT"]


def test_cmd_add_idempotent_when_already_present(config_file):
    msg = asyncio.run(cmd_add(None, "aaausdt", str(config_file)))
    assert "已在监控列表" in msg
    # File unchanged
    assert _read_symbols(config_file) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]


def test_cmd_remove_drops_existing_symbol(config_file):
    msg = asyncio.run(cmd_remove(None, "bbbusdt", str(config_file)))
    assert "已移除" in msg
    assert _read_symbols(config_file) == ["AAAUSDT", "CCCUSDT"]


def test_cmd_remove_reports_missing_symbol(config_file):
    msg = asyncio.run(cmd_remove(None, "ZZZUSDT", str(config_file)))
    assert "不在监控列表" in msg
    # File unchanged
    assert _read_symbols(config_file) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]


def test_cmd_remove_last_symbol_keeps_valid_toml(config_file):
    asyncio.run(cmd_remove(None, "AAAUSDT", str(config_file)))
    asyncio.run(cmd_remove(None, "BBBUSDT", str(config_file)))
    asyncio.run(cmd_remove(None, "CCCUSDT", str(config_file)))
    assert _read_symbols(config_file) == []
    # Other sections still intact
    with open(config_file, "rb") as f:
        cfg = tomllib.load(f)
    assert cfg["db"]["schema"] == "default"
    assert cfg["binance"]["base_url"] == "https://fapi.binance.com"


def test_cmd_add_then_remove_round_trip(config_file):
    asyncio.run(cmd_add(None, "XYZUSDT", str(config_file)))
    asyncio.run(cmd_remove(None, "XYZUSDT", str(config_file)))
    assert _read_symbols(config_file) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]


def test_cmd_add_in_full_mode_unexcludes_symbol(tmp_path: Path):
    p = tmp_path / "config.toml"
    p.write_text(FULL_MODE_FIXTURE, encoding="utf-8")

    msg = asyncio.run(cmd_add(None, "oldusdt", str(p)))

    with open(p, "rb") as f:
        cfg = tomllib.load(f)
    assert cfg["collector"]["symbols"] == ["*"]
    assert cfg["collector"]["symbols_exclude"] == []
    assert "恢复监控" in msg


def test_cmd_add_in_full_mode_does_not_append_to_star(tmp_path: Path):
    p = tmp_path / "config.toml"
    p.write_text(FULL_MODE_FIXTURE, encoding="utf-8")

    msg = asyncio.run(cmd_add(None, "newusdt", str(p)))

    with open(p, "rb") as f:
        cfg = tomllib.load(f)
    assert cfg["collector"]["symbols"] == ["*"]
    assert cfg["collector"]["symbols_exclude"] == ["OLDUSDT"]
    assert "全量模式" in msg


def test_cmd_remove_in_full_mode_adds_to_exclude(tmp_path: Path):
    p = tmp_path / "config.toml"
    p.write_text(FULL_MODE_FIXTURE, encoding="utf-8")

    msg = asyncio.run(cmd_remove(None, "newusdt", str(p)))

    with open(p, "rb") as f:
        cfg = tomllib.load(f)
    assert cfg["collector"]["symbols"] == ["*"]
    assert cfg["collector"]["symbols_exclude"] == ["OLDUSDT", "NEWUSDT"]
    assert "已排除" in msg


@pytest.mark.asyncio
async def test_cmd_status_includes_services_data_and_storage(monkeypatch):
    async def active(_name):
        return "active"

    monkeypatch.setattr(commands, "_systemd_is_active", active, raising=False)
    monkeypatch.setattr(commands, "storage_status", fake_storage_status)
    pool = StatusPool(latest_kline=datetime(2026, 5, 7, 3, 20, tzinfo=timezone.utc))

    text = await commands.cmd_status(pool, {"retention": {}}, schema="default")

    assert "状态正常" in text
    assert "采集器 运行中" in text
    assert "Telegram 运行中" in text
    assert "K线 5280 行" in text
    assert "评分 2224 行" in text
    assert "最新K线 05-07 11:20 BJT" in text
    assert "磁盘 6.1GB/40.0GB 15%" in text
    assert "数据库 82.4MB" in text


@pytest.mark.asyncio
async def test_cmd_status_marks_failed_services_but_still_returns(monkeypatch):
    async def service_state(name):
        return "failed" if name == "oi-collector" else "active"

    monkeypatch.setattr(commands, "_systemd_is_active", service_state, raising=False)
    monkeypatch.setattr(commands, "storage_status", fake_storage_status)

    text = await commands.cmd_status(StatusPool(), {"retention": {}}, schema="default")

    assert "状态异常" in text
    assert "采集器 异常" in text
    assert "清洗器 运行中" in text
    assert "磁盘 6.1GB/40.0GB 15%" in text


@pytest.mark.asyncio
async def test_cmd_status_empty_tables_show_no_latest_kline(monkeypatch):
    async def active(_name):
        return "active"

    monkeypatch.setattr(commands, "_systemd_is_active", active, raising=False)
    monkeypatch.setattr(commands, "storage_status", fake_storage_status)

    text = await commands.cmd_status(
        StatusPool(kline_rows=0, score_rows=0, latest_kline=None),
        {"retention": {}},
        schema="default",
    )

    assert "K线 0 行" in text
    assert "评分 0 行" in text
    assert "最新K线 暂无" in text
