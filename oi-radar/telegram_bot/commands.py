from __future__ import annotations
import asyncio
import os
from datetime import datetime, timedelta, timezone
import asyncpg
import tomlkit
from common.db import table
from tools.storage_maintenance import (
    cleanup_storage,
    cleanup_retired_symbols,
    format_cleanup_result,
    format_symbol_cleanup_result,
    format_storage_status,
    human_bytes,
    storage_status,
)


BJT = timezone(timedelta(hours=8))
STATUS_SERVICES = [
    ("oi-collector", "采集器"),
    ("oi-cleaner", "清洗器"),
    ("oi-scorer", "评分器"),
    ("oi-telegram", "Telegram"),
    ("oi-retention.timer", "定时清理"),
]


def _atomic_write_toml(path: str, doc) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, 'w', encoding='utf-8') as f:
        tomlkit.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


async def _systemd_is_active(name: str) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            "is-active",
            name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        state = stdout.decode("utf-8", errors="replace").strip()
        if state:
            return state
        return "active" if proc.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


def _service_state_text(state: str) -> str:
    return {
        "active": "运行中",
        "inactive": "已停止",
        "failed": "异常",
        "activating": "启动中",
        "deactivating": "停止中",
    }.get(state, "未知")


def _format_bjt(ts: datetime | None) -> str:
    if ts is None:
        return "暂无"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(BJT).strftime("%m-%d %H:%M BJT")


def _row_count_text(value) -> str:
    return "未知" if value is None else f"{int(value)} 行"


async def _cmd_status_data(pool: asyncpg.Pool, schema: str) -> dict:
    raw_kline = table("raw.kline_5m", schema)
    scores = table("analytics.scores", schema)
    try:
        row = await pool.fetchrow(f"""
            SELECT
              (SELECT count(*)::bigint FROM {raw_kline}) AS kline_rows,
              (SELECT count(*)::bigint FROM {scores}) AS score_rows,
              (SELECT max(ts) FROM {raw_kline}) AS latest_kline
        """)
        return {
            "ok": True,
            "kline_rows": row["kline_rows"],
            "score_rows": row["score_rows"],
            "latest_kline": row["latest_kline"],
        }
    except Exception:
        return {
            "ok": False,
            "kline_rows": None,
            "score_rows": None,
            "latest_kline": None,
        }


async def _cmd_status_storage(pool: asyncpg.Pool, cfg: dict, schema: str) -> dict:
    try:
        status = await storage_status(pool, cfg, schema=schema)
        disk = status["disk"]
        used_pct = disk["used"] / disk["total"] * 100 if disk["total"] else 0
        return {
            "ok": True,
            "disk": f"{human_bytes(disk['used'])}/{human_bytes(disk['total'])} {used_pct:.0f}%",
            "free": human_bytes(disk["free"]),
            "db": human_bytes(status["db_size"]),
        }
    except Exception:
        return {
            "ok": False,
            "disk": "未知",
            "free": "未知",
            "db": "未知",
        }


async def cmd_top(pool: asyncpg.Pool, n: int = 5, schema: str = "default") -> str:
    scores = table("analytics.scores", schema)
    rows = await pool.fetch(f"""
        SELECT DISTINCT ON (symbol) symbol, opportunity, short_build_risk, control_risk
        FROM {scores} ORDER BY symbol, ts DESC
    """)
    rows = sorted(rows, key=lambda r: -float(r['opportunity']))[:n]
    lines = [f"📈 机会分 Top {n}\n"]
    for r in rows:
        lines.append(f"{r['symbol']}  OPP {float(r['opportunity']):.0f} | "
                     f"SBR {float(r['short_build_risk']):.0f} | CTL {float(r['control_risk']):.0f}")
    return '\n'.join(lines)


async def cmd_risk(pool: asyncpg.Pool, n: int = 5, schema: str = "default") -> str:
    scores = table("analytics.scores", schema)
    rows = await pool.fetch(f"""
        SELECT DISTINCT ON (symbol) symbol, opportunity, short_build_risk, control_risk
        FROM {scores} ORDER BY symbol, ts DESC
    """)
    rows = sorted(rows, key=lambda r: -max(float(r['short_build_risk']), float(r['control_risk'])))[:n]
    lines = [f"⚠️ 风险分 Top {n}\n"]
    for r in rows:
        lines.append(f"{r['symbol']}  SBR {float(r['short_build_risk']):.0f} | "
                     f"CTL {float(r['control_risk']):.0f}")
    return '\n'.join(lines)


async def cmd_status(pool: asyncpg.Pool, cfg: dict, schema: str = "default") -> str:
    service_states = []
    services_ok = True
    for name, label in STATUS_SERVICES:
        state = await _systemd_is_active(name)
        services_ok = services_ok and state == "active"
        service_states.append((label, _service_state_text(state)))

    data = await _cmd_status_data(pool, schema)
    storage = await _cmd_status_storage(pool, cfg, schema)
    healthy = services_ok and data["ok"] and storage["ok"]

    lines = [
        "🟢 OI Radar 状态正常" if healthy else "🔴 OI Radar 状态异常",
        "",
        "服务:",
    ]
    lines.extend(f"{label} {state}" for label, state in service_states)
    lines += [
        "",
        "数据:",
        f"K线 {_row_count_text(data['kline_rows'])}",
        f"评分 {_row_count_text(data['score_rows'])}",
        f"最新K线 {_format_bjt(data['latest_kline'])}",
        "",
        "存储:",
        f"磁盘 {storage['disk']}",
        f"可用 {storage['free']}",
        f"数据库 {storage['db']}",
    ]
    return "\n".join(lines)


async def cmd_symbol(pool: asyncpg.Pool, symbol: str, schema: str = "default") -> str:
    scores = table("analytics.scores", schema)
    r = await pool.fetchrow(f"""
        SELECT * FROM {scores} WHERE symbol=$1 ORDER BY ts DESC LIMIT 1
    """, symbol.upper())
    if not r:
        return f"未找到 {symbol}"
    return (f"📊 {r['symbol']}\n"
            f"机会 {float(r['opportunity']):.0f} | 建空 {float(r['short_build_risk']):.0f} | "
            f"控盘 {float(r['control_risk']):.0f} | 安全 {float(r['position_safety']):.0f}\n"
            f"标签: {r['labels']}\n{r['explanation']}")


async def cmd_signals(pool: asyncpg.Pool, schema: str = "default") -> str:
    signals = table("analytics.signals", schema)
    rows = await pool.fetch(
        "SELECT symbol, signal_type, status, entry_price, max_return_pct "
        f"FROM {signals} WHERE status NOT IN ('retired') ORDER BY first_seen_at DESC LIMIT 10")
    if not rows:
        return "当前无活跃信号"
    lines = ["📡 活跃信号\n"]
    for r in rows:
        lines.append(f"{r['symbol']} {r['signal_type']} [{r['status']}] "
                     f"入池 {float(r['entry_price'] or 0):.4f} 最大 +{float(r['max_return_pct'] or 0):.1f}%")
    return '\n'.join(lines)


async def cmd_add(pool: asyncpg.Pool, symbol: str, config_path: str) -> str:
    sym = symbol.upper()
    with open(config_path, 'r', encoding='utf-8') as f:
        doc = tomlkit.load(f)
    collector = doc['collector']
    symbols: list = collector['symbols']
    excludes: list = collector.setdefault('symbols_exclude', [])
    if symbols == ['*']:
        if sym in excludes:
            excludes.remove(sym)
            _atomic_write_toml(config_path, doc)
            return f"✅ {sym} 已从排除列表移除，恢复监控"
        return f"{sym} 已在全量模式中监控"
    if sym in symbols:
        return f"{sym} 已在监控列表中"
    symbols.append(sym)
    _atomic_write_toml(config_path, doc)
    return f"✅ {sym} 已加入监控列表，下次采集周期生效"


async def cmd_remove(pool: asyncpg.Pool, symbol: str, config_path: str) -> str:
    sym = symbol.upper()
    with open(config_path, 'r', encoding='utf-8') as f:
        doc = tomlkit.load(f)
    collector = doc['collector']
    symbols: list = collector['symbols']
    excludes: list = collector.setdefault('symbols_exclude', [])
    if symbols == ['*']:
        if sym in excludes:
            return f"{sym} 已在排除列表中"
        excludes.append(sym)
        _atomic_write_toml(config_path, doc)
        return f"🗑 {sym} 已排除，下次采集周期生效"
    if sym not in symbols:
        return f"{sym} 不在监控列表中"
    symbols.remove(sym)
    _atomic_write_toml(config_path, doc)
    return f"🗑 {sym} 已移除"


async def cmd_storage(pool: asyncpg.Pool, cfg: dict, schema: str = "default") -> str:
    return format_storage_status(await storage_status(pool, cfg, schema=schema))


async def cmd_cleanup(pool: asyncpg.Pool, cfg: dict, schema: str = "default",
                      execute: bool = False) -> str:
    result = await cleanup_retired_symbols(pool, cfg, schema=schema,
                                           execute=execute, source="telegram")
    return format_symbol_cleanup_result(result, execute=execute)


async def cmd_cleanup_age(pool: asyncpg.Pool, cfg: dict, schema: str = "default",
                          execute: bool = False) -> str:
    result = await cleanup_storage(pool, cfg, schema=schema,
                                   execute=execute, source="telegram")
    return format_cleanup_result(result, execute=execute)
