from __future__ import annotations
import json
import re
import asyncpg

_CHANNEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


async def send_notify(pool: asyncpg.Pool, channel: str, payload: dict):
    if not _CHANNEL_RE.match(channel):
        raise ValueError(f"Invalid NOTIFY channel: {channel!r}")
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_notify($1, $2)", channel, json.dumps(payload, default=str))
