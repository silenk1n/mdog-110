import asyncio, argparse, asyncpg
from common.config import load_config, require_dsn
from common.db import table


async def compare(dsn: str, schema_a: str, schema_b: str):
    pool = await asyncpg.create_pool(dsn)
    results = {}
    for schema in [schema_a, schema_b]:
        tbl = table("analytics.signals", schema)
        rows = await pool.fetch(f"SELECT signal_type, hit_outcome FROM {tbl} WHERE hit_outcome IS NOT NULL")
        total = len(rows)
        hits = sum(1 for r in rows if r['hit_outcome'] and r['hit_outcome'].endswith('hit'))
        results[schema] = {'total': total, 'hits': hits, 'rate': hits/total*100 if total else 0}
    await pool.close()
    print(f"{'':20s} {schema_a:>12s} {schema_b:>12s}")
    print(f"{'Total signals':20s} {results[schema_a]['total']:>12d} {results[schema_b]['total']:>12d}")
    print(f"{'Hit rate':20s} {results[schema_a]['rate']:>11.0f}% {results[schema_b]['rate']:>11.0f}%")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('schema_a')
    parser.add_argument('schema_b')
    parser.add_argument('--config', default='config.toml')
    args = parser.parse_args()
    cfg = load_config(args.config)
    asyncio.run(compare(require_dsn(cfg), args.schema_a, args.schema_b))
