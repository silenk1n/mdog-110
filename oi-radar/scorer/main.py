from __future__ import annotations
import asyncio, json, logging
from datetime import datetime, timezone, timedelta
import asyncpg
from common.config import ConfigLoader, require_dsn
from common.db import get_pool, table, write_alert
from common.notify import send_notify
from scorer.opportunity import calc_opportunity
from scorer.short_build import calc_short_build_risk
from scorer.control_risk import calc_control_risk
from scorer.position_safety import calc_position_safety
from scorer.state_machine import SignalStateMachine
from scorer.explainer import build_explanation
from scorer.hit_judge import judge_hit

log = logging.getLogger("scorer")


class ScorerService:
    def __init__(self, cfg: ConfigLoader):
        self._cfg = cfg
        c = cfg.get()
        self._sm = SignalStateMachine(c['scorer.state_machine'])
        self._history: dict[str, list[dict]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def run(self):
        c = self._cfg.get()
        dsn = require_dsn(c)
        pool = await get_pool(dsn)
        await self._restore_state(pool)
        asyncio.create_task(self._hit_loop(pool))
        log.info("Scorer started")
        while True:
            try:
                await self._listen_loop(pool, dsn)
            except Exception as e:
                log.error(f"Scorer LISTEN connection lost: {e}; reconnecting in 5s")
                await asyncio.sleep(5)

    async def _listen_loop(self, pool: asyncpg.Pool, dsn: str):
        conn = await asyncpg.connect(dsn)
        try:
            loop = asyncio.get_running_loop()
            await conn.add_listener('clean_in', lambda *a: loop.create_task(
                self._on_clean(pool, a[3])
            ))
            log.info("Scorer listening on clean_in")
            while True:
                await asyncio.sleep(5)
                if conn.is_closed():
                    raise ConnectionError("LISTEN connection closed")
                await conn.execute("SELECT 1")
        finally:
            if not conn.is_closed():
                await conn.close()

    async def _on_clean(self, pool: asyncpg.Pool, payload: str):
        try:
            msg = json.loads(payload)
            symbol = msg['symbol']
        except Exception as e:
            log.error(f"Scorer error parsing payload: {e}")
            return
        lock = self._locks.setdefault(symbol, asyncio.Lock())
        async with lock:
            try:
                await self._process(pool, symbol, msg.get('ts', ''))
            except Exception as e:
                log.exception("Scorer error")
                await write_alert(pool, 'scorer', 'error', str(e),
                                  self._cfg.get()['db'].get('schema', 'default'))

    async def _process(self, pool: asyncpg.Pool, symbol: str, ts_str: str):
        c = self._cfg.get()
        schema = c['db'].get('schema', 'default')
        analytics_kline = table("analytics.kline_5m", schema)
        analytics_book = table("analytics.book_5m", schema)
        analytics_oi = table("analytics.oi_5m", schema)
        analytics_scores = table("analytics.scores", schema)
        analytics_signals = table("analytics.signals", schema)
        ts = datetime.fromisoformat(ts_str).astimezone(timezone.utc)

        kline = await pool.fetchrow(
            f"SELECT * FROM {analytics_kline} WHERE symbol=$1 AND ts=$2", symbol, ts)
        book = await pool.fetchrow(
            f"SELECT * FROM {analytics_book} WHERE symbol=$1 AND ts=$2", symbol, ts)
        oi = await pool.fetchrow(
            f"SELECT * FROM {analytics_oi} WHERE symbol=$1 AND ts=$2", symbol, ts)
        if not all([kline, book, oi]):
            return

        hist = self._history.setdefault(symbol, [])
        prev_close = hist[-1]['close'] if hist else float(kline['close'] or 0)
        prev_close_15m = hist[-3]['close'] if len(hist) >= 3 else prev_close
        price_chg_15m = (float(kline['close'] or 0) - prev_close_15m) / prev_close_15m * 100 if prev_close_15m > 0 else 0
        cvd_mean = sum(abs(h['cvd_delta']) for h in hist[-288:]) / max(1, min(len(hist), 288))

        ask_depth_hist = [h['ask_depth_1'] for h in hist[-3:]]
        prev_funding_rates = [h['funding_rate'] for h in hist[-3:]]

        wick_history = [{'high': h['high'], 'low': h['low'],
                         'open': h.get('open', h['close']), 'close': h['close']}
                        for h in hist[-12:]]

        tick = {
            'oi_change_15m_pct': float(oi['oi_change_15m_pct'] or 0),
            'oi_change_5m_pct': float(oi['oi_change_5m_pct'] or 0),
            'oi_change_1h_pct': float(oi['oi_change_1h_pct'] or 0),
            'vol_zscore_6h': float(kline['vol_zscore_6h'] or 0),
            'vol_zscore_12h': float(kline['vol_zscore_12h'] or 0),
            'vol_zscore_24h': float(kline['vol_zscore_24h'] or 0),
            'cvd_delta': float(kline['cvd_delta'] or 0),
            'cvd_mean_24h': cvd_mean,
            'price_change_15m_pct': price_chg_15m,
            'price_change_5m_pct': (float(kline['close'] or 0) - prev_close) / prev_close * 100 if prev_close > 0 else 0,
            'funding_rate': float(kline['funding_rate'] or 0),
            'prev_funding_rates': prev_funding_rates,
            'close': float(kline['close'] or 0),
            'oi_build_vwap': float(oi['oi_build_vwap'] or 0),
            'high_24h': max((h['high'] for h in hist[-288:]), default=float(kline['close'] or 0)),
            'low_24h': min((h['low'] for h in hist[-288:]), default=float(kline['close'] or 0)),
            'oi_depth_ratio_1': float(oi['oi_depth_ratio_1'] or 0),
            'slippage_sell_100k': float(book['slippage_sell_100k'] or 0),
            'slippage_buy_100k': float(book['slippage_buy_100k'] or 0),
            'bid_depth_1': float(book['bid_depth_1'] or 0),
            'ask_depth_1': float(book['ask_depth_1'] or 0),
            'oi_value': float(oi['oi_value'] or 0),
            'ask_depth_1_history': ask_depth_hist,
            'wick_history': wick_history,
            'oi_change_after_wick_pct': float(oi['oi_change_5m_pct'] or 0),
            'quote_volume': float(kline['quote_volume'] or 0),
        }

        opp, opp_labels = calc_opportunity(tick, c['scorer.opportunity_weights'])
        sbr, sbr_labels = calc_short_build_risk(tick, c['scorer.short_build_weights'])
        ctl, ctl_labels = calc_control_risk(tick, c['scorer.control_risk_weights'])
        ps = calc_position_safety(sbr, ctl)
        labels = list(dict.fromkeys(opp_labels + sbr_labels + ctl_labels))
        explanation = build_explanation(tick, labels)

        await pool.execute(f"""
            INSERT INTO {analytics_scores} (symbol,ts,opportunity,short_build_risk,
                control_risk,position_safety,labels,explanation)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT (symbol,ts) DO UPDATE SET
                opportunity=$3, short_build_risk=$4, control_risk=$5,
                position_safety=$6, labels=$7, explanation=$8
        """, symbol, ts, opp, sbr, ctl, ps, json.dumps(labels), explanation)

        result = self._sm.step(symbol, opp, sbr, ctl, float(kline['close']), ts)

        if result.transition:
            await self._handle_transition(pool, symbol, ts, result, opp, sbr, ctl, labels)

        await self._update_active_signal(pool, symbol, ts, float(kline['close']))

        hist.append({
            'open': float(kline['open'] or kline['close'] or 0),
            'close': float(kline['close'] or 0),
            'high': float(kline['high'] or kline['close'] or 0),
            'low': float(kline['low'] or kline['close'] or 0),
            'cvd_delta': float(kline['cvd_delta'] or 0),
            'ask_depth_1': float(book['ask_depth_1'] or 0),
            'funding_rate': float(kline['funding_rate'] or 0),
            'quote_volume': float(kline['quote_volume'] or 0),
        })
        if len(hist) > 300:
            hist[:] = hist[-300:]

    async def _handle_transition(self, pool, symbol, ts, result, opp, sbr, ctl, labels):
        if result.new_status == 'watching':
            return

        if result.transition in ('watching->candidate', 'watching->risk_alert'):
            signals = table("analytics.signals", self._cfg.get()['db'].get('schema', 'default'))
            row = await pool.fetchrow(f"""
                INSERT INTO {signals} (symbol,signal_type,status,first_seen_at,
                    last_updated_at,entry_price,max_price_after,min_price_after,
                    max_return_pct,min_return_pct,trigger_reasons)
                VALUES ($1,$2,$3,$4,$4,$5,$5,$5,0,0,$6)
                RETURNING id
            """, symbol, result.signal_type, result.new_status, ts,
                result.entry_price,
                json.dumps({'opp': opp, 'sbr': sbr, 'ctl': ctl, 'labels': labels}))
            await send_notify(pool, 'signal_emit', {
                'symbol': symbol, 'transition': result.transition,
                'signal_id': row['id'], 'ts': str(ts),
            })
        else:
            signals = table("analytics.signals", self._cfg.get()['db'].get('schema', 'default'))
            row = await pool.fetchrow(
                f"SELECT id FROM {signals} WHERE symbol=$1 AND status NOT IN ('retired') "
                "ORDER BY first_seen_at DESC LIMIT 1", symbol)
            if row:
                lrc = self._sm.get_low_risk_count(symbol)
                await pool.execute(f"""
                    UPDATE {signals} SET status=$1, last_updated_at=$2,
                        closed_at=CASE WHEN $1='retired' THEN $2 ELSE closed_at END,
                        low_risk_count=$4
                    WHERE id=$3
                """, result.new_status, ts, row['id'], lrc)
                await send_notify(pool, 'signal_emit', {
                    'symbol': symbol, 'transition': result.transition,
                    'signal_id': row['id'], 'ts': str(ts),
                })

    async def _update_active_signal(self, pool, symbol, ts, price):
        signals = table("analytics.signals", self._cfg.get()['db'].get('schema', 'default'))
        rows = await pool.fetch(
            f"SELECT id, status, entry_price, max_price_after, min_price_after FROM {signals} "
            "WHERE symbol=$1 AND status NOT IN ('retired') AND status NOT IN ('idle','watching')",
            symbol)
        lrc = self._sm.get_low_risk_count(symbol)
        for r in rows:
            entry = float(r['entry_price'] or 0)
            if entry <= 0:
                continue
            new_max = max(float(r['max_price_after'] or entry), price)
            new_min = min(float(r['min_price_after'] or entry), price)
            max_ret = (new_max / entry - 1) * 100
            min_ret = (new_min / entry - 1) * 100
            await pool.execute(f"""
                UPDATE {signals} SET max_price_after=$1, min_price_after=$2,
                    max_return_pct=$3, min_return_pct=$4, last_updated_at=$5,
                    low_risk_count=$7
                WHERE id=$6
            """, new_max, new_min, max_ret, min_ret, ts, r['id'], lrc)

    async def _restore_state(self, pool: asyncpg.Pool):
        schema = self._cfg.get()['db'].get('schema', 'default')
        signals = table("analytics.signals", schema)
        kline = table("analytics.kline_5m", schema)
        book = table("analytics.book_5m", schema)
        active = await pool.fetch(f"""
            SELECT symbol, status, signal_type, first_seen_at, entry_price, low_risk_count
            FROM {signals}
            WHERE status NOT IN ('retired')
            ORDER BY first_seen_at
        """)
        for row in active:
            self._sm.restore(row['symbol'], row['status'], float(row['entry_price'] or 0),
                             row['first_seen_at'], row['signal_type'],
                             int(row['low_risk_count'] or 0))

        symbols = {r['symbol'] for r in active}
        if not symbols:
            rows = await pool.fetch(f"SELECT DISTINCT symbol FROM {kline}")
            symbols = {r['symbol'] for r in rows}
        for symbol in symbols:
            rows = await pool.fetch(f"""
                SELECT k.open, k.high, k.low, k.close, k.cvd_delta, k.funding_rate,
                       k.quote_volume, b.ask_depth_1
                FROM {kline} k
                LEFT JOIN {book} b ON k.symbol=b.symbol AND k.ts=b.ts
                WHERE k.symbol=$1
                ORDER BY k.ts DESC
                LIMIT 300
            """, symbol)
            self._history[symbol] = [
                {
                    'open': float(r['open'] or r['close'] or 0),
                    'high': float(r['high'] or r['close'] or 0),
                    'low': float(r['low'] or r['close'] or 0),
                    'close': float(r['close'] or 0),
                    'cvd_delta': float(r['cvd_delta'] or 0),
                    'quote_volume': float(r['quote_volume'] or 0),
                    'ask_depth_1': float(r['ask_depth_1'] or 0),
                    'funding_rate': float(r['funding_rate'] or 0),
                }
                for r in reversed(rows)
            ]
        log.info("Scorer restored %d active signals and %d history buffers",
                 len(active), len(self._history))

    async def _hit_loop(self, pool: asyncpg.Pool):
        while True:
            try:
                c = self._cfg.get()
                signals = table("analytics.signals", c['db'].get('schema', 'default'))
                opp_pct = c['scorer.thresholds']['opportunity_hit_pct']
                risk_pct = c['scorer.thresholds']['risk_hit_pct']
                early_pct = c['scorer.thresholds'].get('opportunity_early_hit_pct', 6.0)
                full_24h_pct = c['scorer.thresholds'].get('opportunity_24h_full_hit_pct', 12.0)
                rows = await pool.fetch(
                    f"SELECT id, signal_type, first_seen_at, max_return_pct, min_return_pct, "
                    f"hit_outcome FROM {signals} "
                    f"WHERE (hit_outcome IS NULL OR hit_outcome NOT LIKE '24h%%') "
                    f"AND status IN ('retired', 'launched', 'risk_alert', 'candidate')")
                now = datetime.now(timezone.utc)
                for r in rows:
                    age = (now - r['first_seen_at'].astimezone(timezone.utc)).total_seconds() / 3600
                    sig = {'signal_type': r['signal_type'],
                           'max_return_pct': float(r['max_return_pct'] or 0),
                           'min_return_pct': float(r['min_return_pct'] or 0)}
                    new_outcome = None
                    if age >= 24:
                        new_outcome = judge_hit(sig, '24h', opp_pct, risk_pct, early_pct, full_24h_pct)
                    elif age >= 4 and (not r['hit_outcome'] or '4h' not in r['hit_outcome']):
                        new_outcome = judge_hit(sig, '4h', opp_pct, risk_pct, early_pct, full_24h_pct)
                    elif age >= 1 and not r['hit_outcome']:
                        new_outcome = judge_hit(sig, '1h', opp_pct, risk_pct, early_pct, full_24h_pct)
                    if new_outcome:
                        await pool.execute(
                            f"UPDATE {signals} SET hit_outcome=$1 WHERE id=$2",
                            new_outcome, r['id'])
                await asyncio.sleep(300)
            except Exception as e:
                log.error(f"Hit loop error: {e}")
                await asyncio.sleep(60)


def run():
    logging.basicConfig(level=logging.INFO)
    cfg = ConfigLoader("config.toml")
    asyncio.run(ScorerService(cfg).run())


if __name__ == "__main__":
    run()
