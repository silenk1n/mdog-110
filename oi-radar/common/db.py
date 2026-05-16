from __future__ import annotations
import asyncio
import json
import re
import asyncpg
from common.notify import send_notify

_pool: asyncpg.Pool | None = None
_pool_lock = asyncio.Lock()
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


async def get_pool(dsn: str) -> asyncpg.Pool:
    global _pool
    if _pool is None:
        async with _pool_lock:
            if _pool is None:
                _pool = await asyncpg.create_pool(dsn, min_size=2, max_size=10)
    return _pool


async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def table(name: str, schema: str = "default") -> str:
    if not _IDENT_RE.match(schema):
        raise ValueError(f"Invalid schema suffix: {schema!r}")
    parts = name.split(".", 1)
    if not all(_IDENT_RE.match(p) for p in parts):
        raise ValueError(f"Invalid table name: {name!r}")
    if schema == "default":
        return name
    if len(parts) == 2:
        return f"{parts[0]}_{schema}.{parts[1]}"
    return f"{name}_{schema}"


async def write_alert(pool: asyncpg.Pool, source: str, level: str, message: str,
                      schema: str = "default"):
    alerts_table = table("raw.system_alerts", schema)
    await pool.execute(
        f"INSERT INTO {alerts_table} (source, level, message) VALUES ($1, $2, $3)",
        source, level, message
    )
    await send_notify(pool, 'system_alert', {
        'source': source,
        'level': level,
        'message': message,
    })
