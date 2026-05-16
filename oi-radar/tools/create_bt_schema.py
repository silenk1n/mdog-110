import asyncio, asyncpg, argparse, re
from common.config import load_config, require_dsn

TABLES_RAW = ['kline_5m', 'oi_5m', 'funding_5m', 'book_snap', 'system_alerts']
TABLES_ANALYTICS = ['kline_5m', 'book_5m', 'oi_5m', 'scores', 'signals']
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


async def create(dsn: str, schema: str):
    if not _IDENT_RE.match(schema):
        raise ValueError(f"Invalid schema name: {schema!r}")
    conn = await asyncpg.connect(dsn)
    await conn.execute(f"CREATE SCHEMA IF NOT EXISTS raw_{schema}")
    await conn.execute(f"CREATE SCHEMA IF NOT EXISTS analytics_{schema}")
    for t in TABLES_RAW:
        await conn.execute(f"CREATE TABLE IF NOT EXISTS raw_{schema}.{t} (LIKE raw.{t} INCLUDING ALL)")
    for t in TABLES_ANALYTICS:
        await conn.execute(f"CREATE TABLE IF NOT EXISTS analytics_{schema}.{t} (LIKE analytics.{t} INCLUDING ALL)")
    await conn.close()
    print(f"Backtest schemas raw_{schema} / analytics_{schema} created")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--schema', default='bt')
    parser.add_argument('--config', default='config.toml')
    args = parser.parse_args()
    cfg = load_config(args.config)
    asyncio.run(create(require_dsn(cfg), args.schema))
