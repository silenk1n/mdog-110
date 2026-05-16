from __future__ import annotations
from datetime import datetime, timezone, timedelta
import asyncpg
from common.db import table
from telegram_bot.formatter import format_daily_review


async def generate_daily_review(pool: asyncpg.Pool, schema: str = "default") -> str:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    signals = table("analytics.signals", schema)
    rows = await pool.fetch(
        f"SELECT * FROM {signals} WHERE first_seen_at > $1", since)
    stats = {
        'date': datetime.now(timezone.utc).strftime('%Y-%m-%d'),
        'total': len(rows),
        'candidates': sum(1 for r in rows if r['signal_type'] == 'opportunity'),
        'alerts': sum(1 for r in rows if r['signal_type'] != 'opportunity'),
    }
    for w in ['1h', '4h', '24h']:
        if w == '24h':
            # 24h includes early hits, but early misses are still unresolved.
            in_window = [
                r for r in rows
                if r['hit_outcome'] and (
                    r['hit_outcome'].startswith('24h_')
                    or 'hit' in r['hit_outcome']
                )
            ]
        else:
            prefix = f'{w}_'
            in_window = [r for r in rows if r['hit_outcome'] and r['hit_outcome'].startswith(prefix)]
        hits = sum(1 for r in in_window if 'hit' in r['hit_outcome'])
        stats[f'{w}_hits'] = hits
        stats[f'{w}_total'] = len(in_window)
    rets = [(r['symbol'], float(r['max_return_pct'] or 0)) for r in rows]
    if rets:
        best = max(rets, key=lambda x: x[1])
        worst = min(rets, key=lambda x: x[1])
        stats['best'] = f"{best[0]} +{best[1]:.1f}%"
        stats['worst'] = f"{worst[0]} {worst[1]:.1f}%"
    return format_daily_review(stats)
