from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import asyncpg

from auto_trader.exchange import ExecutionResult
from auto_trader.risk import (
    AutoTraderConfig,
    ExitOutcome,
    SignalSnapshot,
    TradePlan,
    TradeState,
    signal_trade_side,
)
from common.db import table

_AVG_RANGE_REQUIRED_BARS = 12
_QUOTE_VOLUME_24H_REQUIRED_BARS = 288


def _float(value, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


async def fetch_signal_snapshot(
    pool: asyncpg.Pool,
    *,
    signal_id: int,
    symbol: str,
    transition: str,
    target_ts: datetime | None,
    cfg: AutoTraderConfig,
    schema: str = "default",
) -> SignalSnapshot | None:
    signals = table("analytics.signals", schema)
    scores = table("analytics.scores", schema)
    kline = table("analytics.kline_5m", schema)
    book = table("analytics.book_5m", schema)
    oi = table("analytics.oi_5m", schema)
    trades = table("analytics.auto_trades", schema)

    row = await pool.fetchrow(f"""
        SELECT sig.id AS signal_id, sig.symbol, sig.signal_type, sig.status,
               sig.first_seen_at, COALESCE($2, sig.first_seen_at) AS decision_ts,
               sig.entry_price,
               s.opportunity, s.short_build_risk, s.control_risk, s.position_safety,
               k.close AS latest_price, k.funding_rate, b.slippage_buy_100k,
               b.slippage_sell_100k, b.bid_depth_1,
               latest.latest_ts,
               vol.avg_bar_range_pct_1h, vol.avg_bar_range_bar_count,
               qv.quote_volume_24h, qv.quote_volume_24h_bar_count,
               oi_b.oi_now, oi_b.oi_1h_ago
        FROM {signals} sig
        LEFT JOIN LATERAL (
            SELECT *
            FROM {scores}
            WHERE symbol=sig.symbol AND ts <= COALESCE($2, sig.first_seen_at)
            ORDER BY ts DESC
            LIMIT 1
        ) s ON TRUE
        LEFT JOIN LATERAL (
            SELECT *
            FROM {kline}
            WHERE symbol=sig.symbol AND ts <= COALESCE($2, sig.first_seen_at)
            ORDER BY ts DESC
            LIMIT 1
        ) k ON TRUE
        LEFT JOIN LATERAL (
            SELECT *
            FROM {book}
            WHERE symbol=sig.symbol AND ts <= COALESCE($2, sig.first_seen_at)
            ORDER BY ts DESC
            LIMIT 1
        ) b ON TRUE
        LEFT JOIN LATERAL (
            SELECT max(ts) AS latest_ts FROM {kline}
        ) latest ON TRUE
        -- avg_bar_range_pct_1h = average of (high-low)/close * 100 inside
        -- the strict trailing 1h window at-or-before the signal time. Used
        -- by vol-adaptive sizing to derive a per-symbol SL distance.
        -- Skip bars with zero close or zero range so a single bad row
        -- can't poison the average; require 12 valid bars below before
        -- treating it as real 1h coverage.
        LEFT JOIN LATERAL (
            SELECT AVG((high - low) / NULLIF(close, 0) * 100)::float
                   AS avg_bar_range_pct_1h,
                   COUNT(*)::int AS avg_bar_range_bar_count
            FROM {kline}
            WHERE symbol=sig.symbol
              AND ts <= COALESCE($2, sig.first_seen_at)
              AND ts > COALESCE($2, sig.first_seen_at) - INTERVAL '1 hour'
              AND high IS NOT NULL AND low IS NOT NULL
              AND close IS NOT NULL AND close > 0
        ) vol ON TRUE
        -- Universe-filter inputs (Phase D). All optional; queries
        -- return NULL on cold-started symbols and partial windows are
        -- normalized to None below, so the gate code skips rather
        -- than treating a lower-bound partial sum as a real 24h total.
        LEFT JOIN LATERAL (
            SELECT SUM(quote_volume)::float AS quote_volume_24h,
                   COUNT(*)::int AS quote_volume_24h_bar_count
            FROM {kline}
            WHERE symbol=sig.symbol
              AND ts <= COALESCE($2, sig.first_seen_at)
              AND ts > COALESCE($2, sig.first_seen_at) - INTERVAL '24 hours'
              AND quote_volume IS NOT NULL
        ) qv ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                (SELECT oi_value FROM {oi}
                 WHERE symbol=sig.symbol
                   AND ts <= COALESCE($2, sig.first_seen_at)
                 ORDER BY ts DESC LIMIT 1) AS oi_now,
                (SELECT oi_value FROM {oi}
                 WHERE symbol=sig.symbol
                   AND ts <= COALESCE($2, sig.first_seen_at) - INTERVAL '1 hour'
                 ORDER BY ts DESC LIMIT 1) AS oi_1h_ago
        ) oi_b ON TRUE
        WHERE sig.id=$1 AND sig.symbol=$3
    """, signal_id, target_ts, symbol)
    if not row or row["latest_price"] is None or row["opportunity"] is None:
        return None

    active_risk = await pool.fetchval(f"""
        SELECT EXISTS(
            SELECT 1 FROM {signals}
            WHERE symbol=$1
              AND signal_type <> 'opportunity'
              AND status='risk_alert'
        )
    """, symbol)
    mode = "dry_run" if cfg.dry_run else "live"
    # entry_failed is a swept entry_unknown that did NOT fill — no fee, no
    # position, fine to re-trade the same symbol immediately.
    cooldown = await pool.fetchval(f"""
        SELECT EXISTS(
            SELECT 1 FROM {trades}
            WHERE symbol=$1
              AND mode=$3
              AND created_at >= now() - make_interval(hours => $2)
              AND status NOT IN ('rejected', 'entry_expired', 'entry_failed', 'error')
        )
    """, symbol, cfg.one_symbol_cooldown_hours, mode)
    # orphan_position is a swept entry_unknown whose Binance position is
    # still open; never reuse the symbol or burn another max_open_trades
    # slot until a human flattens.
    symbol_open = await pool.fetchval(f"""
        SELECT EXISTS(
            SELECT 1 FROM {trades}
            WHERE symbol=$1
              AND mode=$2
              AND status IN (
                'entry_submitting', 'entry_submitted', 'entry_unknown',
                'panic_failed', 'orphan_position', 'open', 'paper_open'
              )
        )
    """, symbol, mode)
    open_count = await pool.fetchval(f"""
        SELECT count(*) FROM {trades}
        WHERE mode=$1
          AND status IN (
            'entry_submitting', 'entry_submitted', 'entry_unknown',
            'panic_failed', 'orphan_position', 'open', 'paper_open'
          )
    """, mode)
    # Per-side open count for max_open_shorts (Phase A2 sandbox). Same
    # status set as the portfolio-wide guard above; only the side
    # predicate differs.
    open_short_count = await pool.fetchval(f"""
        SELECT count(*) FROM {trades}
        WHERE mode=$1 AND side='SELL'
          AND status IN (
            'entry_submitting', 'entry_submitted', 'entry_unknown',
            'panic_failed', 'orphan_position', 'open', 'paper_open'
          )
    """, mode)
    daily_pnl = await pool.fetchval(f"""
        SELECT COALESCE(sum(realized_pnl_usdt), 0)
        FROM {trades}
        WHERE mode=$1 AND closed_at >= now() - interval '24 hours'
    """, mode)
    # Per-side daily PnL for daily_loss_stop_usdt_short. Independent
    # from the portfolio breaker so a runaway short channel cannot
    # halt long trading and vice versa.
    daily_short_pnl = await pool.fetchval(f"""
        SELECT COALESCE(sum(realized_pnl_usdt), 0)
        FROM {trades}
        WHERE mode=$1 AND side='SELL'
          AND closed_at >= now() - interval '24 hours'
    """, mode)
    weekly_pnl = await pool.fetchval(f"""
        SELECT COALESCE(sum(realized_pnl_usdt), 0)
        FROM {trades}
        WHERE mode=$1 AND closed_at >= now() - interval '7 days'
    """, mode)
    # consecutive_loss measures strategy quality — "did the strategy whiff N
    # times in a row?" — so it should only consider exits that reflect the
    # strategy actually playing out (SL hit, TP hit, time exit). Infrastructure
    # failures like protect_failed / entry_unknown / panic_failed produce
    # tiny round-trip fee losses but say nothing about edge, and would
    # otherwise jam this breaker every time the exchange has a hiccup.
    # daily/weekly stops keep the broader pnl filter — those are real money.
    recent_pnls = await pool.fetch(f"""
        SELECT realized_pnl_usdt
        FROM {trades}
        WHERE mode=$1
          AND status IN ('sl_hit', 'tp_hit', 'time_exit')
          AND closed_at IS NOT NULL
          AND realized_pnl_usdt IS NOT NULL
        ORDER BY closed_at DESC
        LIMIT 20
    """, mode)
    consecutive_losses = 0
    for item in recent_pnls:
        if _float(item["realized_pnl_usdt"]) < 0:
            consecutive_losses += 1
        else:
            break

    latest_ts = row["latest_ts"]
    lag_minutes = 999.0
    if latest_ts:
        lag_minutes = (datetime.now(timezone.utc) - latest_ts.astimezone(timezone.utc)).total_seconds() / 60

    try:
        signal_ts = row["decision_ts"]
    except KeyError:
        signal_ts = row["first_seen_at"]
    signal_hour_utc = -1
    if signal_ts is not None:
        ts_utc = signal_ts.astimezone(timezone.utc) if signal_ts.tzinfo else signal_ts
        signal_hour_utc = int(ts_utc.hour)
    # Universe-filter inputs. Each is optional; pass None when the row
    # is missing so the gate code can distinguish "no data, skip filter"
    # from "data says 0, fail filter."
    avg_bar_range = _float(row["avg_bar_range_pct_1h"])
    if "avg_bar_range_bar_count" in row:
        avg_bar_count = int(row["avg_bar_range_bar_count"] or 0)
        if avg_bar_count < _AVG_RANGE_REQUIRED_BARS:
            avg_bar_range = 0.0

    qv24 = row["quote_volume_24h"] if "quote_volume_24h" in row else None
    if "quote_volume_24h_bar_count" in row:
        qv24_count = int(row["quote_volume_24h_bar_count"] or 0)
        if qv24_count < _QUOTE_VOLUME_24H_REQUIRED_BARS:
            qv24 = None
    bid_d1 = row["bid_depth_1"] if "bid_depth_1" in row else None
    funding = row["funding_rate"] if "funding_rate" in row else None
    oi_now = row["oi_now"] if "oi_now" in row else None
    oi_1h_ago = row["oi_1h_ago"] if "oi_1h_ago" in row else None
    oi_burst_pct: float | None = None
    if oi_now is not None and oi_1h_ago is not None:
        anchor = float(oi_1h_ago)
        if anchor > 0:
            oi_burst_pct = (float(oi_now) / anchor - 1) * 100

    return SignalSnapshot(
        signal_id=int(row["signal_id"]),
        symbol=row["symbol"],
        transition=transition,
        signal_type=row["signal_type"],
        status=row["status"],
        signal_ts=signal_ts,
        entry_price=_float(row["entry_price"], _float(row["latest_price"])),
        latest_price=_float(row["latest_price"]),
        opportunity=_float(row["opportunity"]),
        short_build_risk=_float(row["short_build_risk"]),
        control_risk=_float(row["control_risk"]),
        position_safety=_float(row["position_safety"]),
        slippage_buy_100k=_float(row["slippage_buy_100k"], 999.0),
        slippage_sell_100k=_float(row["slippage_sell_100k"], 999.0),
        has_active_risk_alert=bool(active_risk),
        symbol_cooldown_active=bool(cooldown),
        symbol_open_trade_active=bool(symbol_open),
        open_trade_count=int(open_count or 0),
        daily_realized_pnl=_float(daily_pnl),
        weekly_realized_pnl=_float(weekly_pnl),
        consecutive_losses=consecutive_losses,
        latest_bar_lag_minutes=lag_minutes,
        avg_bar_range_pct_1h=avg_bar_range,
        open_short_trade_count=int(open_short_count or 0),
        daily_short_realized_pnl=_float(daily_short_pnl),
        signal_hour_utc=signal_hour_utc,
        quote_volume_24h_usdt=(float(qv24) if qv24 is not None else None),
        bid_depth_1_usdt=(float(bid_d1) if bid_d1 is not None else None),
        funding_rate_pct=(float(funding) * 100 if funding is not None else None),
        oi_burst_pct_1h=oi_burst_pct,
    )


async def record_rejection(
    pool: asyncpg.Pool,
    *,
    signal: SignalSnapshot,
    reasons: list[str],
    dry_run: bool,
    schema: str = "default",
) -> None:
    trades = table("analytics.auto_trades", schema)
    mode = "dry_run" if dry_run else "live"
    side = signal_trade_side(signal) or "BUY"
    await pool.execute(f"""
        INSERT INTO {trades} (signal_id, symbol, mode, side, status, reject_reasons)
        VALUES ($1,$2,$3,$4,'rejected',$5)
        ON CONFLICT (signal_id, mode) WHERE signal_id IS NOT NULL
        DO NOTHING
    """, signal.signal_id, signal.symbol, mode, side, json.dumps(reasons))


async def record_pending_trade(
    pool: asyncpg.Pool,
    *,
    plan: TradePlan,
    mode: str,
    schema: str = "default",
) -> int:
    """Insert an audit row before sending the live order, so a DB outage
    after fill cannot leave the position completely off-record. Returns the
    trade row id; subsequent record_open_trade upserts onto the same row."""
    trades = table("analytics.auto_trades", schema)
    row = await pool.fetchrow(f"""
        INSERT INTO {trades} (
          signal_id, symbol, mode, side, status, entry_price, quantity,
          notional_usdt, margin_usdt, leverage, stop_loss_price,
          take_profit_price, max_loss_usdt, target_profit_usdt
        )
        VALUES ($1,$2,$3,$4,'entry_submitting',$5,$6,$7,$8,$9,$10,$11,$12,$13)
        ON CONFLICT (signal_id, mode) WHERE signal_id IS NOT NULL
        DO UPDATE SET updated_at=now(), status='entry_submitting',
          entry_price=$5, quantity=$6, notional_usdt=$7, margin_usdt=$8,
          leverage=$9, stop_loss_price=$10, take_profit_price=$11,
          max_loss_usdt=$12, target_profit_usdt=$13, error=NULL
        RETURNING id
    """, plan.signal_id, plan.symbol, mode, plan.side,
        plan.entry_price, plan.quantity, plan.notional_usdt, plan.margin_usdt,
        plan.leverage, plan.stop_loss_price, plan.take_profit_price,
        plan.max_loss_usdt, plan.target_profit_usdt)
    return int(row["id"])


async def record_open_trade(
    pool: asyncpg.Pool,
    *,
    plan: TradePlan,
    result: ExecutionResult,
    schema: str = "default",
) -> int:
    trades = table("analytics.auto_trades", schema)
    # protect_failed means the SL/TP attach failed and we already panic-closed
    # the position. We have a real fill price + qty from the panic close, so
    # we close the audit row here too — otherwise the loss never feeds the
    # daily / weekly / consecutive_loss circuit breakers.
    exit_price: float | None = None
    realized_pnl: float | None = None
    if result.status == "protect_failed" and result.panic_exit_price is not None:
        exit_qty = result.panic_exit_qty or result.quantity
        exit_price = float(result.panic_exit_price)
        if plan.side == "BUY":
            realized_pnl = (exit_price - float(result.entry_price)) * float(exit_qty)
        else:
            realized_pnl = (float(result.entry_price) - exit_price) * float(exit_qty)

    # Compute opened_at / closed_at in Python — keeping them in SQL via CASE
    # made $19 ambiguous to asyncpg's prepared-statement type inference
    # (`$19 IS NOT NULL` doesn't constrain the type), and the prepare step
    # crashed every protect_failed row with AmbiguousParameterError.
    now = datetime.now(timezone.utc)
    opened_at = now if result.status in ("open", "paper_open", "protect_failed") else None
    closed_at = now if (result.status == "protect_failed" and exit_price is not None) else None

    row = await pool.fetchrow(f"""
        INSERT INTO {trades} (
          signal_id, symbol, mode, side, status, entry_price, quantity,
          notional_usdt, margin_usdt, leverage, stop_loss_price,
          take_profit_price, max_loss_usdt, target_profit_usdt,
          exchange_order_id, stop_order_id, take_profit_order_id, error,
          opened_at, exit_price, realized_pnl_usdt, closed_at
        )
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,
                $19,$20,$21,$22)
        ON CONFLICT (signal_id, mode) WHERE signal_id IS NOT NULL
        DO UPDATE SET updated_at=now(), status=$5, entry_price=$6, quantity=$7,
          notional_usdt=$8, margin_usdt=$9, leverage=$10, stop_loss_price=$11,
          take_profit_price=$12, max_loss_usdt=$13, target_profit_usdt=$14,
          exchange_order_id=$15, stop_order_id=$16, take_profit_order_id=$17,
          error=$18,
          opened_at=COALESCE({trades}.opened_at, $19),
          exit_price=COALESCE($20, {trades}.exit_price),
          realized_pnl_usdt=COALESCE($21, {trades}.realized_pnl_usdt),
          closed_at=COALESCE({trades}.closed_at, $22)
        RETURNING id
    """, plan.signal_id, plan.symbol, result.mode, plan.side, result.status,
        result.entry_price, result.quantity, plan.notional_usdt, plan.margin_usdt,
        plan.leverage, plan.stop_loss_price, plan.take_profit_price, plan.max_loss_usdt,
        plan.target_profit_usdt, result.exchange_order_id, result.stop_order_id,
        result.take_profit_order_id, result.error,
        opened_at, exit_price, realized_pnl, closed_at)
    return int(row["id"])


_OPEN_TRADE_COLUMNS = """
        id, symbol, side, entry_price, stop_loss_price, take_profit_price,
        opened_at, quantity,
        COALESCE(breakeven_armed, false) AS breakeven_armed,
        COALESCE(trail_armed, false) AS trail_armed,
        COALESCE(trail_peak_pct, 0) AS trail_peak_pct,
        COALESCE(max_favorable_pct, 0) AS max_favorable_pct,
        COALESCE(max_adverse_pct, 0) AS max_adverse_pct,
        COALESCE(partial_closed, false) AS partial_closed
"""


def _row_to_trade_state(r) -> TradeState:
    return TradeState(
        trade_id=int(r["id"]),
        symbol=r["symbol"],
        side=r["side"],
        entry_price=_float(r["entry_price"]),
        stop_loss_price=_float(r["stop_loss_price"]),
        take_profit_price=_float(r["take_profit_price"]),
        opened_at=r["opened_at"],
        quantity=_float(r["quantity"]),
        breakeven_armed=bool(r["breakeven_armed"]),
        trail_armed=bool(r["trail_armed"]),
        trail_peak_pct=_float(r["trail_peak_pct"]),
        max_favorable_pct=_float(r["max_favorable_pct"]),
        max_adverse_pct=_float(r["max_adverse_pct"]),
        partial_closed=bool(r["partial_closed"]),
    )


async def fetch_open_paper_trades(pool: asyncpg.Pool, *, schema: str = "default") -> list[TradeState]:
    trades = table("analytics.auto_trades", schema)
    rows = await pool.fetch(f"""
        SELECT {_OPEN_TRADE_COLUMNS}
        FROM {trades}
        WHERE mode='dry_run' AND status='paper_open'
        ORDER BY opened_at
    """)
    return [_row_to_trade_state(r) for r in rows]


async def fetch_market_context_since_open(
    pool: asyncpg.Pool,
    *,
    symbol: str,
    opened_at: datetime,
    schema: str = "default",
) -> dict:
    """Look up the latest 5m bar + OI/CVD totals since `opened_at`.

    Returns a flat dict so the caller can blend it with TradeState; missing
    coverage (no OI rows, no CVD rows) yields None entries rather than zeros
    so the managed-exit evaluator can distinguish "OI is flat" from "we have
    no idea yet."
    """
    kline = table("analytics.kline_5m", schema)
    oi = table("analytics.oi_5m", schema)

    # Bar window MUST be strictly after opened_at. Without this filter we'd
    # feed pre-entry high/low into build_trade_context — a runup before
    # entry would inflate MFE to its peak on the very first poll, arming
    # trailing immediately and triggering a fake giveback exit. The existing
    # fetch_latest_bar_after_open already gates on ts > opened_at; this
    # function now matches that contract.
    bar = await pool.fetchrow(f"""
        SELECT ts, high, low, close
        FROM {kline}
        WHERE symbol=$1 AND ts > $2
        ORDER BY ts DESC
        LIMIT 1
    """, symbol, opened_at)
    if not bar:
        # No 5m bar has closed since entry yet. Caller will skip this round
        # rather than make decisions on stale data.
        return {"bar": None, "oi_pct_since_open": None, "cvd_since_open": None}
    bar_ts = bar["ts"]

    # OI since open: anchor on first row at-or-after opened_at, compare to
    # latest oi_value inside the same window as the selected kline bar. OI can
    # arrive ahead of kline, so bounding by bar_ts prevents future OI from
    # firing a managed-exit decision on older price context.
    oi_pct = None
    oi_anchor = await pool.fetchrow(f"""
        SELECT oi_value
        FROM {oi}
        WHERE symbol=$1 AND ts >= $2 AND ts <= $3
        ORDER BY ts ASC
        LIMIT 1
    """, symbol, opened_at, bar_ts)
    oi_latest = await pool.fetchrow(f"""
        SELECT oi_value
        FROM {oi}
        WHERE symbol=$1 AND ts >= $2 AND ts <= $3
        ORDER BY ts DESC
        LIMIT 1
    """, symbol, opened_at, bar_ts)
    if oi_anchor and oi_latest:
        anchor_v = _float(oi_anchor["oi_value"])
        latest_v = _float(oi_latest["oi_value"])
        if anchor_v > 0:
            oi_pct = (latest_v / anchor_v - 1) * 100

    # CVD: kline_5m.cvd_delta is the per-bar net. Filter to post-entry bars
    # only; the > guard matches the bar filter above so anchor windows are
    # consistent across price / OI / CVD.
    cvd_total = await pool.fetchval(f"""
        SELECT COALESCE(SUM(cvd_delta), 0)
        FROM {kline}
        WHERE symbol=$1 AND ts > $2 AND ts <= $3
    """, symbol, opened_at, bar_ts)
    cvd_since_open = float(cvd_total) if cvd_total is not None else None

    return {
        "bar": {
            "ts": bar["ts"],
            "high": _float(bar["high"]),
            "low": _float(bar["low"]),
            "close": _float(bar["close"]),
        },
        "oi_pct_since_open": oi_pct,
        "cvd_since_open": cvd_since_open,
    }


async def persist_managed_state(
    pool: asyncpg.Pool,
    *,
    trade_id: int,
    max_favorable_pct: float,
    max_adverse_pct: float,
    breakeven_armed: bool | None = None,
    trail_armed: bool | None = None,
    trail_peak_pct: float | None = None,
    partial_closed: bool | None = None,
    managed_reason: str | None = None,
    schema: str = "default",
) -> None:
    """COALESCE-merge new state onto the auto_trades row. Args that stay None
    are left untouched so multiple managers can update independently without
    clobbering each other."""
    trades = table("analytics.auto_trades", schema)
    # Compute managed_at in Python so the prepared statement has a typed
    # timestamptz parameter rather than an inferred-from-CASE one — mirrors
    # the asyncpg-AmbiguousParameter fix in record_open_trade.
    managed_at = datetime.now(timezone.utc) if managed_reason else None
    await pool.execute(f"""
        UPDATE {trades}
        SET updated_at=now(),
            max_favorable_pct=GREATEST(COALESCE(max_favorable_pct, $2), $2),
            max_adverse_pct=LEAST(COALESCE(max_adverse_pct, $3), $3),
            breakeven_armed=COALESCE($4, breakeven_armed),
            trail_armed=COALESCE($5, trail_armed),
            trail_peak_pct=COALESCE($6, trail_peak_pct),
            partial_closed=COALESCE($7, partial_closed),
            managed_reason=COALESCE($8, managed_reason),
            managed_at=COALESCE($9, managed_at)
        WHERE id=$1
    """, trade_id, max_favorable_pct, max_adverse_pct,
        breakeven_armed, trail_armed, trail_peak_pct, partial_closed,
        managed_reason, managed_at)


@dataclass(frozen=True)
class LiveTradeRow:
    trade_id: int
    signal_id: int | None
    symbol: str
    side: str
    entry_price: float
    quantity: float
    stop_order_id: str | None
    take_profit_order_id: str | None
    exchange_order_id: str | None
    opened_at: datetime | None = None
    stop_loss_price: float = 0.0
    take_profit_price: float = 0.0
    breakeven_armed: bool = False
    trail_armed: bool = False
    trail_peak_pct: float = 0.0
    max_favorable_pct: float = 0.0
    max_adverse_pct: float = 0.0
    partial_closed: bool = False


@dataclass(frozen=True)
class StaleEntryUnknown:
    """One stuck `entry_unknown` row that the reconcile sweep needs to
    classify. age_seconds is computed against `now()` at fetch time so
    callers can decide expire vs. positionRisk lookup without re-reading
    the row.
    """
    trade_id: int
    symbol: str
    side: str
    signal_id: int | None
    quantity: float
    error: str | None
    age_seconds: float


async def fetch_stale_entry_unknown_trades(
    pool: asyncpg.Pool,
    *,
    min_age_seconds: float,
    schema: str = "default",
) -> list[StaleEntryUnknown]:
    """Live `entry_unknown` rows older than `min_age_seconds`.

    The status was written by `_live_execution_error_status` after the
    MARKET entry call raised. We give Binance a moment to settle (a few
    minutes) before the sweep, so a transient timeout that actually
    filled doesn't get prematurely marked as no-fill.
    """
    trades = table("analytics.auto_trades", schema)
    rows = await pool.fetch(f"""
        SELECT id, symbol, side, signal_id, quantity, error,
               EXTRACT(EPOCH FROM (now() - created_at))::float AS age_seconds
        FROM {trades}
        WHERE mode='live' AND status='entry_unknown'
          AND now() - created_at >= make_interval(secs => $1)
        ORDER BY created_at ASC
    """, float(min_age_seconds))
    return [
        StaleEntryUnknown(
            trade_id=int(r["id"]),
            symbol=str(r["symbol"]),
            side=str(r["side"]),
            signal_id=int(r["signal_id"]) if r["signal_id"] is not None else None,
            quantity=_float(r["quantity"]),
            error=r["error"],
            age_seconds=float(r["age_seconds"]),
        )
        for r in rows
    ]


async def fetch_open_live_trades(pool: asyncpg.Pool, *, schema: str = "default") -> list[LiveTradeRow]:
    trades = table("analytics.auto_trades", schema)
    rows = await pool.fetch(f"""
        SELECT id, signal_id, symbol, side, entry_price, quantity,
               stop_order_id, take_profit_order_id, exchange_order_id,
               opened_at, stop_loss_price, take_profit_price,
               COALESCE(breakeven_armed, false) AS breakeven_armed,
               COALESCE(trail_armed, false) AS trail_armed,
               COALESCE(trail_peak_pct, 0) AS trail_peak_pct,
               COALESCE(max_favorable_pct, 0) AS max_favorable_pct,
               COALESCE(max_adverse_pct, 0) AS max_adverse_pct,
               COALESCE(partial_closed, false) AS partial_closed
        FROM {trades}
        WHERE mode='live' AND status='open'
        ORDER BY opened_at
    """)
    return [
        LiveTradeRow(
            trade_id=int(r["id"]),
            signal_id=int(r["signal_id"]) if r["signal_id"] is not None else None,
            symbol=r["symbol"],
            side=r["side"],
            entry_price=_float(r["entry_price"]),
            quantity=_float(r["quantity"]),
            stop_order_id=r["stop_order_id"] or None,
            take_profit_order_id=r["take_profit_order_id"] or None,
            exchange_order_id=r["exchange_order_id"] or None,
            opened_at=r["opened_at"],
            stop_loss_price=_float(r["stop_loss_price"]),
            take_profit_price=_float(r["take_profit_price"]),
            breakeven_armed=bool(r["breakeven_armed"]),
            trail_armed=bool(r["trail_armed"]),
            trail_peak_pct=_float(r["trail_peak_pct"]),
            max_favorable_pct=_float(r["max_favorable_pct"]),
            max_adverse_pct=_float(r["max_adverse_pct"]),
            partial_closed=bool(r["partial_closed"]),
        )
        for r in rows
    ]


async def fetch_latest_bar_after_open(
    pool: asyncpg.Pool,
    trade: TradeState,
    *,
    schema: str = "default",
):
    kline = table("analytics.kline_5m", schema)
    return await pool.fetchrow(f"""
        SELECT ts, high, low, close
        FROM {kline}
        WHERE symbol=$1 AND ts > $2
        ORDER BY ts DESC
        LIMIT 1
    """, trade.symbol, trade.opened_at)


async def close_trade(
    pool: asyncpg.Pool,
    *,
    trade_id: int,
    outcome: ExitOutcome,
    schema: str = "default",
) -> None:
    trades = table("analytics.auto_trades", schema)
    # Carry managed_reason from outcome.exit_reason when present so review
    # tools can attribute managed_exit closes (breakeven_stop, trail_giveback,
    # early_price_fail, aging_no_follow) without rejoining against state.
    managed_reason = outcome.exit_reason if outcome.status == "managed_exit" else None
    managed_at = datetime.now(timezone.utc) if managed_reason else None
    await pool.execute(f"""
        UPDATE {trades}
        SET updated_at=now(), status=$1, exit_price=$2, realized_pnl_usdt=$3,
            closed_at=now(), error=NULL,
            managed_reason=COALESCE($5, managed_reason),
            managed_at=COALESCE($6, managed_at)
        WHERE id=$4 AND status='paper_open'
    """, outcome.status, outcome.exit_price, outcome.realized_pnl_usdt, trade_id,
        managed_reason, managed_at)


async def close_live_trade(
    pool: asyncpg.Pool,
    *,
    trade_id: int,
    status: str,
    exit_price: float,
    realized_pnl_usdt: float,
    managed_reason: str | None = None,
    schema: str = "default",
) -> bool:
    """Atomically claim the close. Returns True iff the row was actually
    moved from 'open' to the new status.

    The manage loop and reconcile loop run in parallel and both compete to
    close the same row. Without atomic claim, both could think they closed
    it and double-emit `auto_trade_emit` to Telegram (one as sl_hit, one as
    managed_exit). Callers must gate their notify on the return value.
    """
    trades = table("analytics.auto_trades", schema)
    managed_at = datetime.now(timezone.utc) if managed_reason else None
    row = await pool.fetchrow(f"""
        UPDATE {trades}
        SET updated_at=now(), status=$1, exit_price=$2, realized_pnl_usdt=$3,
            closed_at=now(),
            managed_reason=COALESCE($5, managed_reason),
            managed_at=COALESCE($6, managed_at)
        WHERE id=$4 AND mode='live' AND status='open'
        RETURNING id
    """, status, exit_price, realized_pnl_usdt, trade_id,
        managed_reason, managed_at)
    return row is not None


async def update_trade_status(
    pool: asyncpg.Pool,
    *,
    trade_id: int,
    status: str,
    error: str | None = None,
    schema: str = "default",
) -> None:
    trades = table("analytics.auto_trades", schema)
    await pool.execute(f"""
        UPDATE {trades}
        SET updated_at=now(), status=$1, error=$2
        WHERE id=$3
    """, status, error, trade_id)
