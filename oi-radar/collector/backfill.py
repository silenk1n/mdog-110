from __future__ import annotations
import logging
from datetime import datetime, timezone, timedelta
import asyncpg
from common.db import table
from collector.binance import BinanceClient

log = logging.getLogger("collector.backfill")


async def backfill_symbol(client: BinanceClient, pool: asyncpg.Pool,
                          symbol: str, days: int = 5, schema: str = "default"):
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(now.timestamp() * 1000)
    bars = await client.get_klines_history(symbol, "5m", start_ms, end_ms)
    oi_rows = await client.get_oi_history(symbol, "5m", start_ms, end_ms)
    funding_rows = await client.get_funding_history(symbol, start_ms, end_ms)
    oi_by_ts = {r["ts"]: r for r in oi_rows}
    funding_rows.sort(key=lambda r: r["ts"])
    log.info(f"Backfill {symbol}: {len(bars)} bars, {len(oi_rows)} oi rows")
    raw_kline = table("raw.kline_5m", schema)
    raw_oi = table("raw.oi_5m", schema)
    raw_funding = table("raw.funding_5m", schema)
    async with pool.acquire() as conn:
        funding_idx = 0
        for bar in bars:
            await conn.execute(f"""
                INSERT INTO {raw_kline} (symbol,ts,open,high,low,close,volume,
                    quote_volume,taker_buy_volume,taker_buy_quote,trade_count)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                ON CONFLICT (symbol,ts) DO NOTHING
            """, bar['symbol'], bar['ts'], float(bar['open']), float(bar['high']),
                float(bar['low']), float(bar['close']), float(bar['volume']),
                float(bar['quote_volume']), float(bar['taker_buy_volume']),
                float(bar['taker_buy_quote']), int(bar['trade_count']))
            oi = oi_by_ts.get(bar['ts'])
            if oi:
                await conn.execute(f"""
                    INSERT INTO {raw_oi} (symbol,ts,oi_coin,oi_value)
                    VALUES ($1,$2,$3,$4) ON CONFLICT (symbol,ts) DO NOTHING
                """, symbol, bar['ts'], oi['oi_coin'], oi['oi_value'])
            while funding_idx + 1 < len(funding_rows) and funding_rows[funding_idx + 1]["ts"] <= bar["ts"]:
                funding_idx += 1
            if funding_rows and funding_rows[funding_idx]["ts"] <= bar["ts"]:
                funding_rate = funding_rows[funding_idx]["funding_rate"]
            else:
                funding_rate = 0.0
            funding_hours = {0, 8, 16}
            bar_hour = bar['ts'].hour
            next_funding = None
            for h in sorted(funding_hours):
                candidate = bar['ts'].replace(minute=0, second=0, microsecond=0, hour=h)
                if candidate > bar['ts']:
                    next_funding = candidate
                    break
            if next_funding is None:
                next_funding = bar['ts'].replace(minute=0, second=0, microsecond=0, hour=0) + timedelta(days=1)
            await conn.execute(f"""
                INSERT INTO {raw_funding} (symbol,ts,funding_rate,
                    next_funding_time,mark_price,index_price)
                VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (symbol,ts) DO NOTHING
            """, symbol, bar['ts'], funding_rate, next_funding,
                float(bar['close']), float(bar['close']))


async def check_and_fill_gaps(client: BinanceClient, pool: asyncpg.Pool,
                              symbol: str, max_gap_hours: int = 24,
                              schema: str = "default"):
    raw_kline = table("raw.kline_5m", schema)
    row = await pool.fetchrow(
        f"SELECT max(ts) as last_ts FROM {raw_kline} WHERE symbol=$1", symbol)
    if row and row['last_ts']:
        gap = datetime.now(timezone.utc) - row['last_ts'].astimezone(timezone.utc)
        gap_hours = gap.total_seconds() / 3600
        if gap_hours > 0.1:
            days = min(gap_hours / 24, 7)
            await backfill_symbol(client, pool, symbol, days=max(days, 1), schema=schema)
    else:
        await backfill_symbol(client, pool, symbol, days=5, schema=schema)
