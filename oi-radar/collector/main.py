from __future__ import annotations
import asyncio, json, logging
from datetime import datetime, timezone, timedelta
import asyncpg
from common.config import ConfigLoader, require_dsn
from common.db import get_pool, table, write_alert
from common.notify import send_notify
from collector.binance import BinanceClient, RateLimitError
from collector.backfill import check_and_fill_gaps
from collector.pool_filter import PoolFilter

log = logging.getLogger("collector")


def resolve_symbols(c: dict, valid: set[str]) -> tuple[list[str], bool, set[str]]:
    configured = [s.upper() for s in c.get('collector', {}).get('symbols', [])]
    exclude = {s.upper() for s in c.get('collector', {}).get('symbols_exclude', [])}
    if not configured or configured == ['*']:
        return sorted(s for s in valid if s not in exclude), True, set()
    symbols = [s for s in configured if s in valid and s not in exclude]
    invalid = set(configured) - valid - {'*'}
    return symbols, False, invalid


class CollectorService:
    def __init__(self, cfg: ConfigLoader):
        self._cfg = cfg
        self._symbols: list[str] = []
        self._filter: PoolFilter | None = None

    async def run(self):
        c = self._cfg.get()
        dsn = require_dsn(c)
        pool = await get_pool(dsn)
        client = BinanceClient(c['binance']['base_url'],
                               timeout=c['collector']['http_timeout_seconds'])
        valid = set(await client.get_exchange_info())

        full_mode = await self._apply_symbol_config(pool, c, valid)
        if full_mode:
            self._filter = self._build_pool_filter(c)
            await self._restore_pool_filter(pool, c)
            log.info("Full mode: %d symbols, pool filter active", len(self._symbols))
        else:
            for sym in self._symbols:
                await check_and_fill_gaps(client, pool, sym,
                                          schema=c['db'].get('schema', 'default'))

        log.info(f"Collector started: {len(self._symbols)} symbols")
        while True:
            await self._wait_for_next_bar(c['collector']['poll_offset_seconds'])
            c = self._cfg.get()
            next_full_mode = await self._apply_symbol_config(pool, c, valid)
            if next_full_mode and self._filter is None:
                self._filter = self._build_pool_filter(c)
                await self._restore_pool_filter(pool, c)
            elif not next_full_mode:
                self._filter = None
            await self._collect_all(client, pool, c)

    async def _apply_symbol_config(self, pool: asyncpg.Pool, c: dict, valid: set[str]) -> bool:
        symbols, full_mode, invalid = resolve_symbols(c, valid)
        self._symbols = symbols
        if invalid:
            log.warning(f"Invalid symbols removed: {invalid}")
            await write_alert(pool, 'collector', 'warn', f"Invalid symbols: {invalid}",
                              c['db'].get('schema', 'default'))
        return full_mode

    def _build_pool_filter(self, c: dict) -> PoolFilter:
        pool_cfg = c.get('collector.pool', {})
        return PoolFilter(
            min_quote_volume=float(pool_cfg.get('min_quote_volume', 50000)),
            min_price_chg_pct=float(pool_cfg.get('min_price_chg_pct', 0.5)),
            min_oi_chg_pct=float(pool_cfg.get('min_oi_chg_pct', 2.0)),
            min_bars_in_pool=int(pool_cfg.get('min_bars_in_pool', 24)),
            exit_quiet_bars=int(pool_cfg.get('exit_quiet_bars', 6)),
        )

    async def _restore_pool_filter(self, pool: asyncpg.Pool, c: dict):
        if self._filter is None or not self._symbols:
            return
        schema = c['db'].get('schema', 'default')
        pool_cfg = c.get('collector.pool', {})
        limit = int(pool_cfg.get('min_bars_in_pool', 24)) + int(pool_cfg.get('exit_quiet_bars', 6)) + 2
        rows = await pool.fetch(f"""
            WITH joined AS (
                SELECT k.symbol, k.ts, k.quote_volume, k.close, oi.oi_value,
                       row_number() OVER (PARTITION BY k.symbol ORDER BY k.ts DESC) AS rn
                FROM {table("raw.kline_5m", schema)} k
                JOIN {table("raw.oi_5m", schema)} oi ON k.symbol=oi.symbol AND k.ts=oi.ts
                WHERE k.symbol = ANY($1::text[])
            )
            SELECT symbol, ts, quote_volume, close, oi_value
            FROM joined
            WHERE rn <= $2
            ORDER BY symbol, ts
        """, self._symbols, limit)
        for row in rows:
            self._filter.update(
                row['symbol'],
                float(row['quote_volume'] or 0),
                float(row['close'] or 0),
                float(row['oi_value'] or 0),
            )
        if rows:
            log.info("Restored pool filter from %d historical rows", len(rows))

    async def _wait_for_next_bar(self, offset: int):
        now = datetime.now(timezone.utc)
        current_bar = now.replace(second=0, microsecond=0)
        minutes = current_bar.minute
        next_5m = current_bar + timedelta(minutes=(5 - minutes % 5))
        target = next_5m + timedelta(seconds=offset)
        wait = (target - datetime.now(timezone.utc)).total_seconds()
        if wait > 0:
            await asyncio.sleep(wait)

    async def _collect_all(self, client: BinanceClient, pool: asyncpg.Pool, c: dict):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        now = now - timedelta(minutes=now.minute % 5)
        expected_ts = int(now.timestamp() * 1000)
        max_conc = c['collector']['max_concurrent_symbols']
        sem = asyncio.Semaphore(max_conc)
        schema = c['db'].get('schema', 'default')
        retry_delay = c['collector']['bar_retry_delay_seconds']

        if self._filter is not None:
            # ── 全量模式：两遍采集 ──
            # Pass 1: 所有币拉 K 线 + OI
            pool_symbols: set[str] = set()

            async def pass1(sym):
                async with sem:
                    try:
                        kline = await client.get_kline(sym, expected_ts, retry_delay=retry_delay)
                        oi_raw = await client.get_oi(sym)
                        if not kline or not oi_raw:
                            return
                        qv = float(kline['quote_volume'])
                        close = float(kline['close'])
                        oi_val = float(oi_raw['oi_coin']) * close
                        ts = kline['ts']

                        async with pool.acquire() as conn:
                            async with conn.transaction():
                                await conn.execute(f"""
                                    INSERT INTO {table("raw.kline_5m", schema)}
                                    (symbol,ts,open,high,low,close,volume,
                                     quote_volume,taker_buy_volume,taker_buy_quote,trade_count)
                                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                                    ON CONFLICT DO NOTHING
                                """, sym, ts,
                                    float(kline['open']), float(kline['high']),
                                    float(kline['low']), close, float(kline['volume']),
                                    qv, float(kline['taker_buy_volume']),
                                    float(kline['taker_buy_quote']), int(kline['trade_count']))

                                await conn.execute(f"""
                                    INSERT INTO {table("raw.oi_5m", schema)} (symbol,ts,oi_coin,oi_value)
                                    VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING
                                """, sym, ts, oi_raw['oi_coin'], oi_val)

                        # 池子筛选
                        if self._filter.update(sym, qv, close, oi_val):
                            pool_symbols.add(sym)

                    except RateLimitError as e:
                        log.critical(f"Rate limited: {e}")
                        await write_alert(pool, 'collector', 'critical', str(e), schema)
                    except Exception as e:
                        log.error(f"Error collecting {sym}: {e}")

            await asyncio.gather(*[pass1(s) for s in self._symbols])
            log.info("Pass 1 done: %d pool symbols", len(pool_symbols))

            # TODO: load carryover symbols from last cycle
            pool_symbols |= self._filter.pool

            # Pass 2: 仅池子币拉 Funding + 盘口 + 补写 NOTIFY
            bar_open_ts = datetime.fromtimestamp((expected_ts - 5 * 60 * 1000) / 1000, tz=timezone.utc)

            async def pass2(sym):
                async with sem:
                    try:
                        funding = await client.get_premium_index(sym)
                        book = await client.get_depth(sym, c['collector']['book_depth_limit'])
                        if not funding or not book:
                            return

                        async with pool.acquire() as conn:
                            async with conn.transaction():
                                await conn.execute(f"""
                                    INSERT INTO {table("raw.funding_5m", schema)}
                                    (symbol,ts,funding_rate,next_funding_time,mark_price,index_price)
                                    VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING
                                """, sym, bar_open_ts,
                                    funding['funding_rate'], funding['next_funding_time'],
                                    funding['mark_price'], funding['index_price'])

                                await conn.execute(f"""
                                    INSERT INTO {table("raw.book_snap", schema)} (symbol,ts,bids,asks)
                                    VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING
                                """, sym, bar_open_ts,
                                    json.dumps(book['bids']), json.dumps(book['asks']))

                        await send_notify(pool, 'raw_in', {'symbol': sym, 'ts': str(bar_open_ts)})

                    except RateLimitError as e:
                        log.critical(f"Rate limited: {e}")
                        await asyncio.sleep(60)
                    except Exception as e:
                        log.error(f"Error collecting {sym}: {e}")

            await asyncio.gather(*[pass2(s) for s in pool_symbols])
            log.info("Pass 2 done: %d pool symbols with full data and NOTIFY", len(pool_symbols))

            client._flush_traffic()

        else:
            # ── 特定列表模式：每个币 4 种数据全部拉 ──
            async def collect_one(sym):
                async with sem:
                    await self._collect_symbol(client, pool, sym, expected_ts, c)

            await asyncio.gather(*[collect_one(s) for s in self._symbols])

    async def _collect_symbol(self, client, pool, symbol, expected_ts, c):
        try:
            kline = await client.get_kline(symbol, expected_ts,
                                           retry_delay=c['collector']['bar_retry_delay_seconds'])
            oi_raw = await client.get_oi(symbol)
            funding = await client.get_premium_index(symbol)
            book = await client.get_depth(symbol, c['collector']['book_depth_limit'])

            if not all([kline, oi_raw, funding, book]):
                log.warning(f"Incomplete data for {symbol}")
                return

            oi_raw['oi_value'] = oi_raw['oi_coin'] * float(funding['mark_price'] or kline['close'])
            ts = kline['ts']
            schema = c['db'].get('schema', 'default')
            raw_kline = table("raw.kline_5m", schema)
            raw_oi = table("raw.oi_5m", schema)
            raw_funding = table("raw.funding_5m", schema)
            raw_book = table("raw.book_snap", schema)

            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(f"""
                        INSERT INTO {raw_kline} (symbol,ts,open,high,low,close,volume,
                            quote_volume,taker_buy_volume,taker_buy_quote,trade_count)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                        ON CONFLICT DO NOTHING
                    """, symbol, ts, float(kline['open']), float(kline['high']),
                        float(kline['low']), float(kline['close']), float(kline['volume']),
                        float(kline['quote_volume']), float(kline['taker_buy_volume']),
                        float(kline['taker_buy_quote']), int(kline['trade_count']))

                    await conn.execute(f"""
                        INSERT INTO {raw_oi} (symbol,ts,oi_coin,oi_value)
                        VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING
                    """, symbol, ts, oi_raw['oi_coin'], oi_raw['oi_value'])

                    await conn.execute(f"""
                        INSERT INTO {raw_funding} (symbol,ts,funding_rate,
                            next_funding_time,mark_price,index_price)
                        VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING
                    """, symbol, ts, funding['funding_rate'], funding['next_funding_time'],
                        funding['mark_price'], funding['index_price'])

                    await conn.execute(f"""
                        INSERT INTO {raw_book} (symbol,ts,bids,asks)
                        VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING
                    """, symbol, ts, json.dumps(book['bids']), json.dumps(book['asks']))

            await send_notify(pool, 'raw_in', {'symbol': symbol, 'ts': str(ts)})

        except RateLimitError as e:
            log.critical(f"Rate limited: {e}")
            await write_alert(pool, 'collector', 'critical', str(e),
                              c['db'].get('schema', 'default'))
            await asyncio.sleep(60)
        except Exception as e:
            log.error(f"Error collecting {symbol}: {e}")


def run():
    logging.basicConfig(level=logging.INFO)
    cfg = ConfigLoader("config.toml")
    asyncio.run(CollectorService(cfg).run())


if __name__ == "__main__":
    run()
