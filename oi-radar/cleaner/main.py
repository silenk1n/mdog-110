from __future__ import annotations
import asyncio, json, logging
from datetime import datetime, timezone
import asyncpg
from common.config import ConfigLoader, require_dsn
from common.db import get_pool, table, write_alert
from common.notify import send_notify
from cleaner.depth import calc_depth, simulate_slippage
from cleaner.cvd import calc_cvd_delta
from cleaner.vol_stats import calc_vol_zscore
from cleaner.oi_build import OiBuildTracker

log = logging.getLogger("cleaner")


class CleanerService:
    def __init__(self, cfg: ConfigLoader):
        self._cfg = cfg
        self._trackers: dict[str, OiBuildTracker] = {}
        self._ring: dict[str, list[dict]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def run(self):
        c = self._cfg.get()
        dsn = require_dsn(c)
        pool = await get_pool(dsn)
        await self._restore_state(pool)
        log.info("Cleaner started")
        while True:
            try:
                await self._listen_loop(pool, dsn)
            except Exception as e:
                log.error(f"Cleaner LISTEN connection lost: {e}; reconnecting in 5s")
                await asyncio.sleep(5)

    async def _listen_loop(self, pool: asyncpg.Pool, dsn: str):
        conn = await asyncpg.connect(dsn)
        try:
            loop = asyncio.get_running_loop()
            await conn.add_listener('raw_in', lambda *a: loop.create_task(
                self._on_raw(pool, a[3])
            ))
            log.info("Cleaner listening on raw_in")
            while True:
                await asyncio.sleep(5)
                if conn.is_closed():
                    raise ConnectionError("LISTEN connection closed")
                await conn.execute("SELECT 1")
        finally:
            if not conn.is_closed():
                await conn.close()

    async def _on_raw(self, pool: asyncpg.Pool, payload: str):
        try:
            msg = json.loads(payload)
            symbol, ts = msg['symbol'], _parse_notify_ts(msg['ts'])
        except Exception as e:
            log.error(f"Cleaner error parsing payload: {e}")
            return
        lock = self._locks.setdefault(symbol, asyncio.Lock())
        async with lock:
            try:
                await self._process(pool, symbol, ts)
            except Exception as e:
                log.error(f"Cleaner error {symbol} {ts}: {e}")
                await write_alert(pool, 'cleaner', 'error', f"{symbol} {ts}: {e}",
                                  self._cfg.get()['db'].get('schema', 'default'))

    async def _process(self, pool, symbol, ts):
        c = self._cfg.get()
        schema = c['db'].get('schema', 'default')
        raw_kline = table("raw.kline_5m", schema)
        raw_oi = table("raw.oi_5m", schema)
        raw_funding = table("raw.funding_5m", schema)
        raw_book = table("raw.book_snap", schema)
        analytics_kline = table("analytics.kline_5m", schema)
        analytics_book = table("analytics.book_5m", schema)
        analytics_oi = table("analytics.oi_5m", schema)
        kline, oi, funding, book = await asyncio.gather(
            pool.fetchrow(f"SELECT * FROM {raw_kline} WHERE symbol=$1 AND ts=$2", symbol, ts),
            pool.fetchrow(f"SELECT * FROM {raw_oi} WHERE symbol=$1 AND ts=$2", symbol, ts),
            pool.fetchrow(f"SELECT * FROM {raw_funding} WHERE symbol=$1 AND ts=$2", symbol, ts),
            pool.fetchrow(f"SELECT * FROM {raw_book} WHERE symbol=$1 AND ts=$2", symbol, ts),
        )
        if not all([kline, oi, funding]):
            log.warning(f"Incomplete raw data for {symbol} {ts}")
            return

        if book:
            bids = json.loads(book['bids']) if isinstance(book['bids'], str) else book['bids']
            asks = json.loads(book['asks']) if isinstance(book['asks'], str) else book['asks']
        else:
            bids, asks = _synthetic_book(float(kline['close']), float(kline['quote_volume']),
                                         float(oi['oi_value']))
        bids_f = [[float(p), float(q)] for p, q in bids]
        asks_f = [[float(p), float(q)] for p, q in asks]
        mid = (bids_f[0][0] + asks_f[0][0]) / 2 if bids_f and asks_f else 0

        bd05 = calc_depth(bids_f, mid, 0.005, 'bid')
        ad05 = calc_depth(asks_f, mid, 0.005, 'ask')
        bd1 = calc_depth(bids_f, mid, 0.01, 'bid')
        ad1 = calc_depth(asks_f, mid, 0.01, 'ask')
        bd2 = calc_depth(bids_f, mid, 0.02, 'bid')
        ad2 = calc_depth(asks_f, mid, 0.02, 'ask')

        depth_total = bd1 + ad1
        notional_sell = min(100_000, max(1_000, bd1 * 0.3))
        notional_buy = min(100_000, max(1_000, ad1 * 0.3))

        slip_buy = simulate_slippage(asks_f, notional_buy, 'buy')
        slip_sell = simulate_slippage(bids_f, notional_sell, 'sell')

        cvd_d = calc_cvd_delta(float(kline['taker_buy_quote']), float(kline['quote_volume']))

        ring = self._ring.setdefault(symbol, [])
        ring.append({'qv': float(kline['quote_volume']), 'oi': float(oi['oi_value']),
                     'close': float(kline['close']), 'high': float(kline['high']),
                     'low': float(kline['low'])})
        windows = c['cleaner']['vol_zscore_windows']
        max_w = max(windows)
        if len(ring) > max_w + 10:
            ring[:] = ring[-(max_w + 10):]
        qv_hist = [r['qv'] for r in ring[:-1]]
        zscores = [calc_vol_zscore(float(kline['quote_volume']), qv_hist[-w:]) for w in windows]

        oi_val = float(oi['oi_value'])

        def oi_pct(n):
            if len(ring) <= n:
                return 0.0
            prev = ring[-(n+1)]['oi']
            return (oi_val - prev) / prev * 100 if prev > 0 else 0.0

        oi_5m = oi_pct(1)
        oi_15m = oi_pct(3)
        oi_1h = oi_pct(12)

        tracker = self._trackers.setdefault(symbol, OiBuildTracker(
            start_threshold_pct=c['cleaner']['oi_build_start_threshold_pct'],
            release_threshold_pct=c['cleaner']['oi_build_release_threshold_pct'],
            min_bars=c['cleaner']['oi_build_min_bars'],
        ))
        tracker.update(oi_val, float(kline['close']), float(kline['quote_volume']))
        oi_depth_ratio = oi_val / depth_total if depth_total > 0 else 9999

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"""
                    INSERT INTO {analytics_kline} (symbol,ts,open,high,low,close,volume,
                        quote_volume,cvd_delta,vol_zscore_6h,vol_zscore_12h,vol_zscore_24h,
                        funding_rate,mark_price)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
                    ON CONFLICT (symbol,ts) DO NOTHING
                """, symbol, ts, float(kline['open']), float(kline['high']),
                    float(kline['low']), float(kline['close']), float(kline['volume']),
                    float(kline['quote_volume']), cvd_d, zscores[0], zscores[1], zscores[2],
                    float(funding['funding_rate']), float(funding['mark_price']))

                await conn.execute(f"""
                    INSERT INTO {analytics_book} (symbol,ts,best_bid,best_ask,mid,
                        bid_depth_05,ask_depth_05,bid_depth_1,ask_depth_1,
                        bid_depth_2,ask_depth_2,slippage_buy_100k,slippage_sell_100k)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
                    ON CONFLICT (symbol,ts) DO NOTHING
                """, symbol, ts, bids_f[0][0], asks_f[0][0], mid,
                    bd05, ad05, bd1, ad1, bd2, ad2, slip_buy, slip_sell)

                await conn.execute(f"""
                    INSERT INTO {analytics_oi} (symbol,ts,oi_value,
                        oi_change_5m_pct,oi_change_15m_pct,oi_change_1h_pct,
                        oi_build_phase,oi_build_started_at,oi_build_vwap,
                        oi_build_cum_pv,oi_build_cum_v,oi_depth_ratio_1)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                    ON CONFLICT (symbol,ts) DO NOTHING
                """, symbol, ts, oi_val, oi_5m, oi_15m, oi_1h,
                    tracker.phase, tracker.started_at, tracker.vwap,
                    tracker.cum_pv, tracker.cum_v, oi_depth_ratio)

        await send_notify(pool, 'clean_in', {'symbol': symbol, 'ts': str(ts)})

    async def _restore_state(self, pool):
        c = self._cfg.get()
        schema = c['db'].get('schema', 'default')
        windows = c['cleaner']['vol_zscore_windows']
        max_w = max(windows)
        restore_limit = max(max_w + 10, c['cleaner']['oi_build_min_bars'] + 12)
        raw_kline = table("raw.kline_5m", schema)
        raw_oi = table("raw.oi_5m", schema)
        analytics_oi = table("analytics.oi_5m", schema)
        rows = await pool.fetch(f"""
            WITH symbols AS (
                SELECT DISTINCT symbol FROM {raw_kline}
            ),
            joined AS (
                SELECT r.symbol, r.ts, r.quote_volume, r.close, r.high, r.low,
                       r.oi_value, ao.oi_build_phase, ao.oi_build_started_at,
                       ao.oi_build_vwap, ao.oi_build_cum_pv, ao.oi_build_cum_v
                FROM symbols s
                CROSS JOIN LATERAL (
                    SELECT k.symbol, k.ts, k.quote_volume, k.close, k.high, k.low,
                           oi.oi_value
                    FROM {raw_kline} k
                    JOIN {raw_oi} oi ON k.symbol=oi.symbol AND k.ts=oi.ts
                    WHERE k.symbol=s.symbol
                    ORDER BY k.ts DESC
                    LIMIT $1
                ) r
                LEFT JOIN {analytics_oi} ao ON r.symbol=ao.symbol AND r.ts=ao.ts
            )
            SELECT symbol, ts, quote_volume, close, high, low, oi_value,
                   oi_build_phase, oi_build_started_at, oi_build_vwap,
                   oi_build_cum_pv, oi_build_cum_v
            FROM joined
            ORDER BY symbol, ts
        """, restore_limit)
        active_fallback_volume: dict[str, float] = {}
        for row in rows:
            symbol = row['symbol']
            quote_volume = float(row['quote_volume'] or 0)
            ring = self._ring.setdefault(symbol, [])
            ring.append({
                'qv': quote_volume,
                'oi': float(row['oi_value'] or 0),
                'close': float(row['close'] or 0),
                'high': float(row['high'] or row['close'] or 0),
                'low': float(row['low'] or row['close'] or 0),
            })
            if len(ring) > max_w + 10:
                ring[:] = ring[-(max_w + 10):]
            tracker = self._trackers.setdefault(symbol, OiBuildTracker(
                start_threshold_pct=c['cleaner']['oi_build_start_threshold_pct'],
                release_threshold_pct=c['cleaner']['oi_build_release_threshold_pct'],
                min_bars=c['cleaner']['oi_build_min_bars'],
            ))
            tracker.update(
                float(row['oi_value'] or 0),
                float(row['close'] or 0),
                quote_volume,
            )
            phase = _row_value(row, 'oi_build_phase')
            if phase:
                fallback_cum_v = None
                if phase == 'active':
                    fallback_cum_v = active_fallback_volume.get(symbol, 0.0) + quote_volume
                    active_fallback_volume[symbol] = fallback_cum_v
                else:
                    active_fallback_volume[symbol] = 0.0
                cum_pv_raw = _row_value(row, 'oi_build_cum_pv')
                cum_v_raw = _row_value(row, 'oi_build_cum_v')
                tracker.restore_state(
                    phase=phase,
                    started_at=_row_value(row, 'oi_build_started_at'),
                    vwap=float(_row_value(row, 'oi_build_vwap', 0) or 0),
                    released_bars=0,
                    cum_pv=float(cum_pv_raw) if cum_pv_raw is not None else None,
                    cum_v=float(cum_v_raw) if cum_v_raw is not None else None,
                    fallback_cum_v=fallback_cum_v,
                )
        if rows:
            log.info("Cleaner restored %d historical rows for %d symbols",
                     len(rows), len(self._ring))


def _synthetic_book(close: float, quote_volume: float, oi_value: float) -> tuple[list[list[float]], list[list[float]]]:
    if close <= 0:
        return [], []
    depth_total = max(quote_volume * 4, oi_value / 30, 1.0)
    levels = 10
    per_side_notional = depth_total / 2 / levels
    bids = []
    asks = []
    for i in range(levels):
        step = (i + 1) * 0.001
        bid_price = close * (1 - step)
        ask_price = close * (1 + step)
        bids.append([bid_price, per_side_notional / bid_price])
        asks.append([ask_price, per_side_notional / ask_price])
    return bids, asks


def _row_value(row, key: str, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _parse_notify_ts(value) -> datetime:
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str):
        ts = datetime.fromisoformat(value)
    else:
        raise TypeError(f"Unsupported timestamp payload type: {type(value)!r}")
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def run():
    logging.basicConfig(level=logging.INFO)
    cfg = ConfigLoader("config.toml")
    asyncio.run(CleanerService(cfg).run())


if __name__ == "__main__":
    run()
