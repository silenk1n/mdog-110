from __future__ import annotations

import argparse
import asyncio
import re
import shutil
from datetime import datetime, timezone, timedelta

import asyncpg

from common.config import load_config, require_dsn
from common.db import table, write_alert


DEFAULT_RETENTION = {
    # Symbol must be absent from [collector].symbols for this many days before
    # auto-cleanup is willing to consider it. 30 days is conservative; bump
    # down only if you're sure you won't be cycling symbols in/out for
    # short-term experiments.
    "auto_symbol_grace_days": 30,
    "auto_symbol_delete_signals": False,
    "raw_book_snap_days": 7,
    "analytics_book_days": 14,
    "raw_market_days": 90,
    "analytics_market_days": 180,
    "scores_days": 180,
    "system_alerts_days": 30,
    # 0 means "keep forever" — applies to signals_days.
    "signals_days": 0,
    "vacuum_after_cleanup": False,
}

TABLE_POLICIES = [
    ("raw.book_snap", "ts", "raw_book_snap_days"),
    ("analytics.book_5m", "ts", "analytics_book_days"),
    ("raw.kline_5m", "ts", "raw_market_days"),
    ("raw.oi_5m", "ts", "raw_market_days"),
    ("raw.funding_5m", "ts", "raw_market_days"),
    ("analytics.kline_5m", "ts", "analytics_market_days"),
    ("analytics.oi_5m", "ts", "analytics_market_days"),
    ("analytics.scores", "ts", "scores_days"),
    ("raw.system_alerts", "ts", "system_alerts_days"),
    ("analytics.signals", "COALESCE(closed_at,last_updated_at,first_seen_at)", "signals_days"),
]

# Whitelist for `time_expr`: column names, COALESCE with column names, parens,
# commas, whitespace. Rejects anything that could carry SQL injection.
_TIME_EXPR_RE = re.compile(r"^[A-Za-z0-9_,\s()]+$")


def _validate_time_expr(expr: str) -> str:
    if not _TIME_EXPR_RE.match(expr):
        raise ValueError(f"Unsafe time_expr in TABLE_POLICIES: {expr!r}")
    return expr

SYMBOL_DATA_TABLES = [
    "raw.book_snap",
    "analytics.book_5m",
    "raw.kline_5m",
    "raw.oi_5m",
    "raw.funding_5m",
    "analytics.kline_5m",
    "analytics.oi_5m",
    "analytics.scores",
]

STATUS_TABLES = [
    "raw.book_snap",
    "analytics.book_5m",
    "raw.kline_5m",
    "raw.oi_5m",
    "raw.funding_5m",
    "analytics.kline_5m",
    "analytics.oi_5m",
    "analytics.scores",
    "analytics.signals",
    "raw.system_alerts",
]


def retention_config(cfg: dict) -> dict:
    out = DEFAULT_RETENTION.copy()
    out.update(cfg.get("retention", {}))
    return out


def human_bytes(value: int | float) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{size:.0f}B"
        size /= 1024
    return f"{size:.1f}TB"


def _rows_from_tag(tag: str | None) -> int:
    parts = tag.split() if tag else []
    return int(parts[-1]) if parts and parts[-1].isdigit() else 0


async def _ensure_cleanup_history(conn, schema: str = "default") -> None:
    audit = table("raw.cleanup_history", schema)
    await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {audit} (
          id            bigserial   PRIMARY KEY,
          ts            timestamptz NOT NULL DEFAULT now(),
          source        text        NOT NULL,
          action        text        NOT NULL,
          table_name    text,
          symbol        text,
          rows_affected bigint      NOT NULL DEFAULT 0
        )
    """)
    await conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_cleanup_history_ts ON {audit} (ts DESC)"
    )


async def storage_status(pool: asyncpg.Pool, cfg: dict, schema: str = "default",
                         path: str = "/") -> dict:
    disk = shutil.disk_usage(path)
    db_size = await pool.fetchval("SELECT pg_database_size(current_database())")
    tables = []
    for name in STATUS_TABLES:
        rel = table(name, schema)
        row = await pool.fetchrow("""
            SELECT
              COALESCE(pg_total_relation_size(to_regclass($1)), 0) AS bytes,
              COALESCE((SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass($1)), 0) AS approx_rows
        """, rel)
        tables.append({
            "table": rel,
            "bytes": int(row["bytes"] or 0),
            "approx_rows": int(row["approx_rows"] or 0),
        })
    tables.sort(key=lambda r: r["bytes"], reverse=True)
    return {
        "disk": {"total": disk.total, "used": disk.used, "free": disk.free},
        "db_size": int(db_size or 0),
        "tables": tables,
        "retention": retention_config(cfg),
    }


def format_storage_status(status: dict, top_n: int = 6) -> str:
    disk = status["disk"]
    used_pct = disk["used"] / disk["total"] * 100 if disk["total"] else 0
    lines = [
        "🖥 OI Radar 存储状态",
        "",
        f"磁盘: {human_bytes(disk['used'])}/{human_bytes(disk['total'])} ({used_pct:.0f}%)",
        f"可用: {human_bytes(disk['free'])}",
        f"Postgres: {human_bytes(status['db_size'])}",
        "",
        "最大表:",
    ]
    for row in status["tables"][:top_n]:
        lines.append(
            f"{row['table']}: {human_bytes(row['bytes'])} (~{row['approx_rows']:,} 行)"
        )
    r = status["retention"]
    lines += [
        "",
        "保留策略:",
        f"自动淘汰 symbol 宽限期: {r['auto_symbol_grace_days']} 天",
        f"手动按时间清理 raw.book_snap: {r['raw_book_snap_days']} 天",
        f"盘口特征 analytics.book_5m: {r['analytics_book_days']} 天",
        f"raw 5m 市场数据: {r['raw_market_days']} 天",
        f"analytics 5m/score: {r['analytics_market_days']}/{r['scores_days']} 天",
    ]
    return "\n".join(lines)


async def cleanup_symbol_candidates(pool: asyncpg.Pool, cfg: dict,
                                    schema: str = "default") -> list[dict]:
    collector = cfg.get("collector", {})
    configured = [s.upper() for s in collector.get("symbols", [])]
    excludes = sorted({s.upper() for s in collector.get("symbols_exclude", [])})
    active_symbols = sorted({s for s in configured if s != "*"})
    if not active_symbols:
        if configured == ["*"] and excludes:
            retention = retention_config(cfg)
            cutoff = datetime.now(timezone.utc) - timedelta(days=int(retention["auto_symbol_grace_days"]))
            raw_kline = table("raw.kline_5m", schema)
            rows = await pool.fetch(f"""
                SELECT symbol, max(ts) AS last_seen, count(*)::bigint AS rows_seen
                FROM {raw_kline}
                WHERE symbol = ANY($1::text[])
                GROUP BY symbol
                HAVING max(ts) < $2
                ORDER BY last_seen ASC
            """, excludes, cutoff)
            return [
                {
                    "symbol": r["symbol"],
                    "last_seen": r["last_seen"],
                    "rows_seen": int(r["rows_seen"] or 0),
                    "reason": "excluded_from_full_mode",
                }
                for r in rows
            ]
        return []
    retention = retention_config(cfg)
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(retention["auto_symbol_grace_days"]))
    raw_kline = table("raw.kline_5m", schema)
    rows = await pool.fetch(f"""
        SELECT symbol, max(ts) AS last_seen, count(*)::bigint AS rows_seen
        FROM {raw_kline}
        WHERE symbol != ALL($1::text[])
        GROUP BY symbol
        HAVING max(ts) < $2
        ORDER BY last_seen ASC
    """, active_symbols, cutoff)
    return [
        {
            "symbol": r["symbol"],
            "last_seen": r["last_seen"],
            "rows_seen": int(r["rows_seen"] or 0),
            "reason": "not_in_active_pool",
        }
        for r in rows
    ]


async def cleanup_retired_symbols(pool: asyncpg.Pool, cfg: dict, schema: str = "default",
                                  execute: bool = False, source: str = "cli") -> list[dict]:
    candidates = await cleanup_symbol_candidates(pool, cfg, schema=schema)
    retention = retention_config(cfg)
    data_tables = list(SYMBOL_DATA_TABLES)
    if retention.get("auto_symbol_delete_signals"):
        data_tables.append("analytics.signals")

    audit = table("raw.cleanup_history", schema)
    action = "symbol" if execute else "symbol_dry"

    results = []
    if execute and candidates:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await _ensure_cleanup_history(conn, schema)
                for candidate in candidates:
                    symbol = candidate["symbol"]
                    table_results = []
                    total = 0
                    for name in data_tables:
                        rel = table(name, schema)
                        tag = await conn.execute(f"DELETE FROM {rel} WHERE symbol=$1", symbol)
                        rows = _rows_from_tag(tag)
                        if rows:
                            await conn.execute(
                                f"INSERT INTO {audit} (source, action, table_name, symbol, rows_affected) "
                                "VALUES ($1, $2, $3, $4, $5)",
                                source, action, rel, symbol, rows,
                            )
                            table_results.append({"table": rel, "rows": rows})
                        total += rows
                    results.append({
                        **candidate,
                        "rows": total,
                        "tables": table_results,
                    })
    else:
        for candidate in candidates:
            symbol = candidate["symbol"]
            table_results = []
            total = 0
            for name in data_tables:
                rel = table(name, schema)
                rows = int(await pool.fetchval(f"SELECT count(*) FROM {rel} WHERE symbol=$1", symbol) or 0)
                total += rows
                if rows:
                    table_results.append({"table": rel, "rows": rows})
            results.append({
                **candidate,
                "rows": total,
                "tables": table_results,
            })

    # Dry-run from the systemd timer: surface the candidate list via system_alert
    # so the operator gets a Telegram nudge instead of silently rotting.
    if not execute and source == "timer" and results:
        msg = f"{len(results)} 个淘汰 symbol 待清理 (合计 {sum(r['rows'] for r in results):,} 行)。/cleanup 查看，/cleanup_run CONFIRM 执行。"
        try:
            await write_alert(pool, "storage_maintenance", "info", msg, schema=schema)
        except Exception:
            # Notify failure shouldn't fail the timer run.
            pass

    return results


def format_symbol_cleanup_result(results: list[dict], execute: bool = False) -> str:
    mode = "已执行淘汰 symbol 清理" if execute else "淘汰 symbol 清理预览"
    lines = [f"🧹 {mode}", ""]
    if not results:
        lines.append("当前没有满足自动清理条件的淘汰标的。")
    for row in results[:20]:
        last_seen = row["last_seen"].strftime("%Y-%m-%d %H:%M UTC") if row["last_seen"] else "unknown"
        lines.append(f"{row['symbol']}: {row['rows']:,} 行，last_seen={last_seen}，原因={row['reason']}")
    if len(results) > 20:
        lines.append(f"... 还有 {len(results) - 20} 个 symbol")
    lines.append("")
    lines.append(f"合计: {sum(r['rows'] for r in results):,} 行 / {len(results)} 个 symbol")
    if not execute:
        lines.append("执行: /cleanup_run CONFIRM")
    return "\n".join(lines)


async def cleanup_storage(pool: asyncpg.Pool, cfg: dict, schema: str = "default",
                          execute: bool = False, source: str = "cli") -> list[dict]:
    retention = retention_config(cfg)
    now = datetime.now(timezone.utc)
    audit = table("raw.cleanup_history", schema)
    action = "age" if execute else "age_dry"
    results = []
    plans = []
    for name, time_expr, key in TABLE_POLICIES:
        days = int(retention.get(key) or 0)
        if days <= 0:
            continue
        rel = table(name, schema)
        cutoff = now - timedelta(days=days)
        # Defense in depth: time_expr is a literal from TABLE_POLICIES, but
        # validate anyway to make injection via future edits a hard error.
        safe_expr = _validate_time_expr(time_expr)
        where = f"{safe_expr} < $1"
        plans.append({
            "rel": rel,
            "days": days,
            "cutoff": cutoff,
            "where": where,
        })

    if execute and plans:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await _ensure_cleanup_history(conn, schema)
                for plan in plans:
                    rel = plan["rel"]
                    tag = await conn.execute(f"DELETE FROM {rel} WHERE {plan['where']}", plan["cutoff"])
                    rows = _rows_from_tag(tag)
                    if rows:
                        await conn.execute(
                            f"INSERT INTO {audit} (source, action, table_name, rows_affected) "
                            "VALUES ($1, $2, $3, $4)",
                            source, action, rel, rows,
                        )
                    results.append({
                        "table": rel,
                        "retention_days": plan["days"],
                        "cutoff": plan["cutoff"],
                        "rows": rows,
                    })
    else:
        for plan in plans:
            rel = plan["rel"]
            rows = int(await pool.fetchval(
                f"SELECT count(*) FROM {rel} WHERE {plan['where']}",
                plan["cutoff"],
            ) or 0)
            results.append({
                "table": rel,
                "retention_days": plan["days"],
                "cutoff": plan["cutoff"],
                "rows": rows,
            })
    if execute and retention.get("vacuum_after_cleanup"):
        async with pool.acquire() as conn:
            for result in results:
                await conn.execute(f"VACUUM (ANALYZE) {result['table']}")
    return results


def format_cleanup_result(results: list[dict], execute: bool = False) -> str:
    mode = "已执行按时间清理" if execute else "按时间清理预览"
    lines = [f"🧹 {mode}", ""]
    total = 0
    for row in results:
        total += row["rows"]
        lines.append(
            f"{row['table']}: {row['rows']:,} 行，保留 {row['retention_days']} 天"
        )
    lines.append("")
    lines.append(f"合计: {total:,} 行")
    if not execute:
        lines.append("执行: /cleanup_age_run CONFIRM")
    return "\n".join(lines)


async def _run(args) -> int:
    cfg = load_config(args.config)
    schema = cfg.get("db", {}).get("schema", "default")
    pool = await asyncpg.create_pool(require_dsn(cfg), min_size=1, max_size=2)
    try:
        if args.status:
            print(format_storage_status(await storage_status(pool, cfg, schema=schema, path=args.path)))
        if args.auto_dry_run or args.auto_execute:
            result = await cleanup_retired_symbols(
                pool, cfg, schema=schema,
                execute=args.auto_execute, source=args.source,
            )
            print(format_symbol_cleanup_result(result, execute=args.auto_execute))
        if args.dry_run or args.execute:
            result = await cleanup_storage(
                pool, cfg, schema=schema,
                execute=args.execute, source=args.source,
            )
            print(format_cleanup_result(result, execute=args.execute))
    finally:
        await pool.close()
    return 0


def run() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--path", default="/")
    parser.add_argument("--source", default="cli",
                        help="Audit-log source label (cli|timer|telegram)")
    parser.add_argument("--status", action="store_true")
    auto_grp = parser.add_mutually_exclusive_group()
    auto_grp.add_argument("--auto-dry-run", action="store_true")
    auto_grp.add_argument("--auto-execute", action="store_true")
    age_grp = parser.add_mutually_exclusive_group()
    age_grp.add_argument("--dry-run", action="store_true")
    age_grp.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not (args.status or args.auto_dry_run or args.auto_execute or args.dry_run or args.execute):
        args.status = True
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    run()
