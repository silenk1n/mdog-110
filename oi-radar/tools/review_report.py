import asyncio, argparse, asyncpg
from common.config import load_config, require_dsn
from common.db import table


async def report(dsn: str, schema: str):
    pool = await asyncpg.create_pool(dsn)
    tbl = table("analytics.signals", schema)
    rows = await pool.fetch(f"SELECT signal_type, hit_outcome FROM {tbl} WHERE hit_outcome IS NOT NULL")
    total = len(rows)
    hits = sum(1 for r in rows if r['hit_outcome'] and r['hit_outcome'].endswith('hit'))
    print(f"Schema: {schema}")
    print(f"Total signals: {total}")
    print(f"Hits: {hits} ({hits/total*100:.0f}%)" if total > 0 else "No signals")
    for st in ['opportunity', 'hidden_short', 'control_risk']:
        sub = [r for r in rows if r['signal_type'] == st]
        sub_hits = sum(1 for r in sub if r['hit_outcome'] and r['hit_outcome'].endswith('hit'))
        if sub:
            print(f"  {st}: {sub_hits}/{len(sub)} ({sub_hits/len(sub)*100:.0f}%)")
    await pool.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--schema', default='bt')
    parser.add_argument('--config', default='config.toml')
    args = parser.parse_args()
    cfg = load_config(args.config)
    asyncio.run(report(require_dsn(cfg), args.schema))
