from __future__ import annotations
import asyncio, argparse, logging
from datetime import datetime, timezone
import asyncpg
from common.config import load_config, require_dsn
from common.db import table as table_name
from common.notify import send_notify

log = logging.getLogger("replayer")


async def replay(dsn: str, schema: str, start: str, end: str, speed: int = 1):
    pool = await asyncpg.create_pool(dsn, min_size=2, max_size=5)
    start_dt = datetime.fromisoformat(start)
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    else:
        start_dt = start_dt.astimezone(timezone.utc)
    end_dt = datetime.fromisoformat(end)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    else:
        end_dt = end_dt.astimezone(timezone.utc)

    # Source always reads from default (production) schema; dst is the backtest schema
    raw_kline_src = table_name("raw.kline_5m")
    rows = await pool.fetch(f"""
        SELECT DISTINCT ts FROM {raw_kline_src}
        WHERE ts >= $1 AND ts <= $2 ORDER BY ts
    """, start_dt, end_dt)

    log.info(f"Replaying {len(rows)} ticks at {speed}x speed")
    for i, row in enumerate(rows):
        ts = row['ts']
        symbols = await pool.fetch(
            f"SELECT DISTINCT symbol FROM {raw_kline_src} WHERE ts=$1", ts)
        for sym_row in symbols:
            symbol = sym_row['symbol']
            for t in ['kline_5m', 'oi_5m', 'funding_5m', 'book_snap']:
                src = table_name(f"raw.{t}")
                dst = table_name(f"raw.{t}", schema)
                await pool.execute(f"""
                    INSERT INTO {dst} SELECT * FROM {src}
                    WHERE symbol=$1 AND ts=$2 ON CONFLICT DO NOTHING
                """, symbol, ts)
            await send_notify(pool, 'raw_in', {'symbol': symbol, 'ts': str(ts)})

        if speed > 0 and i < len(rows) - 1:
            next_ts = rows[i + 1]['ts']
            real_gap = (next_ts - ts).total_seconds()
            await asyncio.sleep(real_gap / speed)

    log.info("Replay complete")
    await pool.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--from', dest='start', required=True)
    parser.add_argument('--to', dest='end', required=True)
    parser.add_argument('--speed', type=int, default=10)
    parser.add_argument('--config', default='config.toml')
    args = parser.parse_args()
    cfg = load_config(args.config)
    schema = cfg['db'].get('schema', 'bt')
    logging.basicConfig(level=logging.INFO)
    asyncio.run(replay(require_dsn(cfg), schema, args.start, args.end, args.speed))


if __name__ == "__main__":
    main()
