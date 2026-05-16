import asyncio, argparse, asyncpg
from common.config import load_config, require_dsn
from collector.binance import BinanceClient
from collector.backfill import backfill_symbol


async def fetch(dsn: str, base_url: str, symbol: str, days: int):
    pool = await asyncpg.create_pool(dsn)
    client = BinanceClient(base_url)
    try:
        await backfill_symbol(client, pool, symbol, days=days)
    finally:
        await client.close()
        await pool.close()
    print(f"Fetched {days} days of history for {symbol}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--symbol', required=True)
    parser.add_argument('--days', type=int, default=10)
    parser.add_argument('--config', default='config.toml')
    args = parser.parse_args()
    cfg = load_config(args.config)
    asyncio.run(fetch(require_dsn(cfg), cfg.get('binance', {}).get('base_url', 'https://fapi.binance.com'),
                      args.symbol, args.days))
