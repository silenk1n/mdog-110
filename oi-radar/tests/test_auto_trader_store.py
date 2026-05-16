"""Lock in record_open_trade's parameter shape.

These guard against the asyncpg AmbiguousParameterError that broke
every protect_failed audit row in production: the original SQL had
`$N IS NOT NULL` clauses that left the parameter type unconstrained
during prepare, so any path that passed exit_price=None crashed.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from auto_trader.exchange import ExecutionResult
from auto_trader.risk import AutoTraderConfig, TradePlan
from auto_trader.store import (
    close_live_trade,
    fetch_market_context_since_open,
    fetch_signal_snapshot,
    record_open_trade,
)


class CapturingPool:
    def __init__(self, returned_id: int = 7):
        self.queries: list[tuple[str, tuple]] = []
        self._returned_id = returned_id

    async def fetchrow(self, query, *args):
        self.queries.append((query, args))
        return {"id": self._returned_id}


def _plan() -> TradePlan:
    return TradePlan(
        signal_id=42,
        symbol="NILUSDT",
        side="BUY",
        entry_price=0.05,
        notional_usdt=60.0,
        margin_usdt=20.0,
        quantity=1200.0,
        stop_loss_price=0.048,
        take_profit_price=0.053,
        max_loss_usdt=2.4,
        target_profit_usdt=3.6,
        leverage=3,
    )


def _short_plan() -> TradePlan:
    plan = _plan()
    return TradePlan(
        signal_id=43,
        symbol=plan.symbol,
        side="SELL",
        entry_price=plan.entry_price,
        notional_usdt=plan.notional_usdt,
        margin_usdt=plan.margin_usdt,
        quantity=plan.quantity,
        stop_loss_price=0.052,
        take_profit_price=0.047,
        max_loss_usdt=plan.max_loss_usdt,
        target_profit_usdt=plan.target_profit_usdt,
        leverage=plan.leverage,
    )


def _open_result() -> ExecutionResult:
    return ExecutionResult(
        mode="live", status="open",
        entry_price=0.05, quantity=1200.0,
        exchange_order_id="entry-1",
        stop_order_id="stop-1",
        take_profit_order_id="tp-1",
    )


def _protect_failed_result(*, panic_price=0.0498, panic_qty=1200.0) -> ExecutionResult:
    return ExecutionResult(
        mode="live", status="protect_failed",
        entry_price=0.05, quantity=1200.0,
        exchange_order_id="entry-1",
        stop_order_id="stop-1",
        take_profit_order_id="",
        error="sl/tp submission failed: -2021",
        panic_exit_price=panic_price,
        panic_exit_qty=panic_qty,
    )


@pytest.mark.asyncio
async def test_open_path_passes_typed_params_with_no_exit_data():
    pool = CapturingPool()
    await record_open_trade(pool, plan=_plan(), result=_open_result(), schema="default")

    query, args = pool.queries[0]
    # 22 positional params. $19=opened_at, $20=exit_price, $21=pnl, $22=closed_at.
    assert len(args) == 22
    opened_at, exit_price, realized_pnl, closed_at = args[18], args[19], args[20], args[21]
    assert isinstance(opened_at, datetime) and opened_at.tzinfo is not None
    assert exit_price is None
    assert realized_pnl is None
    assert closed_at is None
    # Critical: no `$N IS NOT NULL` — that pattern leaves the parameter type
    # unconstrained during prepare and was the source of the production crash.
    import re
    assert not re.search(r"\$\d+\s+IS\s+NOT\s+NULL", query, re.IGNORECASE)


@pytest.mark.asyncio
async def test_protect_failed_path_records_panic_close_pnl():
    pool = CapturingPool()
    await record_open_trade(pool, plan=_plan(),
                            result=_protect_failed_result(),
                            schema="default")

    args = pool.queries[0][1]
    opened_at, exit_price, realized_pnl, closed_at = args[18], args[19], args[20], args[21]
    assert isinstance(opened_at, datetime)
    assert exit_price == pytest.approx(0.0498)
    assert realized_pnl == pytest.approx((0.0498 - 0.05) * 1200.0)
    assert isinstance(closed_at, datetime)


@pytest.mark.asyncio
async def test_short_protect_failed_records_panic_close_pnl_with_short_sign():
    pool = CapturingPool()
    await record_open_trade(pool, plan=_short_plan(),
                            result=_protect_failed_result(panic_price=0.0502),
                            schema="default")

    args = pool.queries[0][1]
    exit_price, realized_pnl = args[19], args[20]
    assert exit_price == pytest.approx(0.0502)
    assert realized_pnl == pytest.approx((0.05 - 0.0502) * 1200.0)


@pytest.mark.asyncio
async def test_protect_failed_without_panic_price_leaves_pnl_unknown():
    """When Binance does not return avgPrice on panic close, we cannot compute
    a real PnL — the row should still be recorded (status=protect_failed) but
    exit_price/realized_pnl/closed_at stay NULL for manual reconciliation."""
    pool = CapturingPool()
    result = _protect_failed_result(panic_price=None, panic_qty=None)
    await record_open_trade(pool, plan=_plan(), result=result, schema="default")

    args = pool.queries[0][1]
    opened_at, exit_price, realized_pnl, closed_at = args[18], args[19], args[20], args[21]
    assert isinstance(opened_at, datetime)
    assert exit_price is None
    assert realized_pnl is None
    assert closed_at is None


@pytest.mark.asyncio
async def test_paper_open_sets_opened_at_only():
    pool = CapturingPool()
    paper = ExecutionResult(
        mode="dry_run", status="paper_open",
        entry_price=0.05, quantity=1200.0,
        exchange_order_id="paper-entry",
        stop_order_id="paper-stop",
        take_profit_order_id="paper-tp",
    )
    await record_open_trade(pool, plan=_plan(), result=paper, schema="default")

    args = pool.queries[0][1]
    opened_at, exit_price, realized_pnl, closed_at = args[18], args[19], args[20], args[21]
    assert isinstance(opened_at, datetime)
    assert exit_price is None
    assert realized_pnl is None
    assert closed_at is None


@pytest.mark.asyncio
async def test_entry_expired_does_not_set_opened_at():
    pool = CapturingPool()
    expired = ExecutionResult(
        mode="live", status="entry_expired",
        entry_price=0.05, quantity=0.0,
        exchange_order_id="entry-1",
    )
    await record_open_trade(pool, plan=_plan(), result=expired, schema="default")

    args = pool.queries[0][1]
    opened_at = args[18]
    assert opened_at is None


# ---- close_live_trade: atomic close-claim contract ----


class ClosePool:
    def __init__(self, *, row_to_return):
        self._row = row_to_return
        self.queries: list[tuple[str, tuple]] = []

    async def fetchrow(self, query, *args):
        self.queries.append((query, args))
        return self._row


@pytest.mark.asyncio
async def test_close_live_trade_returns_true_when_row_updated():
    """Reconcile / manage loops gate their notifications on this return.
    True means 'I won the close, safe to emit auto_trade_emit'."""
    pool = ClosePool(row_to_return={"id": 7})
    result = await close_live_trade(
        pool, trade_id=7, status="sl_hit",
        exit_price=0.048, realized_pnl_usdt=-2.4, schema="default",
    )
    assert result is True
    # Sanity: the SQL must use RETURNING — otherwise the race fix doesn't hold.
    assert "RETURNING id" in pool.queries[0][0]


@pytest.mark.asyncio
async def test_close_live_trade_returns_false_when_row_already_closed():
    """If a parallel loop already moved status off 'open', the UPDATE
    matches 0 rows and we return False so the caller skips its notify."""
    pool = ClosePool(row_to_return=None)
    result = await close_live_trade(
        pool, trade_id=7, status="managed_exit",
        exit_price=0.0495, realized_pnl_usdt=-0.6,
        managed_reason="early_price_fail", schema="default",
    )
    assert result is False


# ---- fetch_market_context_since_open: bounded post-entry context ----


class MarketContextPool:
    def __init__(self):
        self.fetchrow_calls: list[tuple[str, tuple]] = []
        self.fetchval_calls: list[tuple[str, tuple]] = []
        self.bar_ts = datetime(2026, 5, 10, 5, 20, tzinfo=timezone.utc)

    async def fetchrow(self, query, *args):
        self.fetchrow_calls.append((query, args))
        if "analytics.kline_5m" in query:
            return {
                "ts": self.bar_ts,
                "high": 0.051,
                "low": 0.049,
                "close": 0.05,
            }
        if "analytics.oi_5m" in query:
            return {"oi_value": 100.0}
        return None

    async def fetchval(self, query, *args):
        self.fetchval_calls.append((query, args))
        return 0.0


@pytest.mark.asyncio
async def test_market_context_bounds_oi_to_selected_bar_time():
    """OI can arrive ahead of kline. The managed-exit decision must compare
    OI inside the same post-entry window as the selected kline bar, not against
    a future OI snapshot."""
    pool = MarketContextPool()
    opened_at = datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc)

    await fetch_market_context_since_open(
        pool, symbol="NILUSDT", opened_at=opened_at, schema="default",
    )

    oi_calls = [call for call in pool.fetchrow_calls if "analytics.oi_5m" in call[0]]
    assert len(oi_calls) == 2
    for query, args in oi_calls:
        assert "ts <= $3" in query
        assert args == ("NILUSDT", opened_at, pool.bar_ts)
    cvd_query, cvd_args = pool.fetchval_calls[0]
    assert "ts <= $3" in cvd_query
    assert cvd_args == ("NILUSDT", opened_at, pool.bar_ts)


# ---- fetch_signal_snapshot: per-symbol open guard ----


class SignalSnapshotPool:
    def __init__(
        self,
        *,
        avg_bar_range_pct_1h: float = 1.4,
        avg_bar_range_bar_count: int = 12,
        quote_volume_24h: float = 10_000_000.0,
        quote_volume_24h_bar_count: int = 288,
    ):
        self.fetchval_queries: list[str] = []
        self.fetchrow_queries: list[str] = []
        self.avg_bar_range_pct_1h = avg_bar_range_pct_1h
        self.avg_bar_range_bar_count = avg_bar_range_bar_count
        self.quote_volume_24h = quote_volume_24h
        self.quote_volume_24h_bar_count = quote_volume_24h_bar_count

    async def fetchrow(self, query, *args):
        self.fetchrow_queries.append(query)
        first_seen_at = datetime(2026, 5, 12, 5, 35, tzinfo=timezone.utc)
        return {
            "signal_id": 42,
            "symbol": "CVXUSDT",
            "signal_type": "opportunity",
            "status": "candidate",
            "first_seen_at": first_seen_at,
            "decision_ts": args[1] or first_seen_at,
            "entry_price": 1.978,
            "opportunity": 76.0,
            "short_build_risk": 30.0,
            "control_risk": 20.0,
            "position_safety": 70.0,
            "latest_price": 1.978,
            "slippage_buy_100k": 1.0,
            "slippage_sell_100k": 2.0,
            "latest_ts": datetime(2026, 5, 12, 5, 35, tzinfo=timezone.utc),
            "avg_bar_range_pct_1h": self.avg_bar_range_pct_1h,
            "avg_bar_range_bar_count": self.avg_bar_range_bar_count,
            "quote_volume_24h": self.quote_volume_24h,
            "quote_volume_24h_bar_count": self.quote_volume_24h_bar_count,
            "bid_depth_1": 250_000.0,
            "funding_rate": 0.0001,
            "oi_now": 120_000.0,
            "oi_1h_ago": 100_000.0,
        }

    async def fetchval(self, query, *args):
        self.fetchval_queries.append(query)
        if "signal_type <> 'opportunity'" in query:
            return False
        if "created_at >= now() - make_interval" in query:
            return False
        if "symbol=$1" in query and "status IN" in query and "count(*)" not in query:
            return True
        if "count(*)" in query:
            return 1
        if "sum(realized_pnl_usdt)" in query:
            return 0
        return False

    async def fetch(self, query, *args):
        return []


@pytest.mark.asyncio
async def test_signal_snapshot_marks_existing_open_symbol_position():
    cfg = AutoTraderConfig.from_mapping({"enabled": True, "dry_run": False})
    pool = SignalSnapshotPool()

    snapshot = await fetch_signal_snapshot(
        pool,
        signal_id=42,
        symbol="CVXUSDT",
        transition="watching->candidate",
        target_ts=None,
        cfg=cfg,
        schema="default",
    )

    assert snapshot is not None
    assert snapshot.symbol_open_trade_active is True
    assert snapshot.slippage_sell_100k == 2.0


@pytest.mark.asyncio
async def test_signal_snapshot_session_hour_uses_target_ts_when_provided():
    cfg = AutoTraderConfig.from_mapping({"enabled": True, "dry_run": False})
    pool = SignalSnapshotPool()
    target_ts = datetime(2026, 5, 12, 12, 5, tzinfo=timezone.utc)

    snapshot = await fetch_signal_snapshot(
        pool,
        signal_id=42,
        symbol="CVXUSDT",
        transition="watching->candidate",
        target_ts=target_ts,
        cfg=cfg,
        schema="default",
    )

    assert snapshot is not None
    assert snapshot.signal_ts == target_ts
    assert snapshot.signal_hour_utc == 12


@pytest.mark.asyncio
async def test_signal_snapshot_skips_partial_quote_volume_window():
    """A partial 24h kline window is a lower-bound sum, not true
    24h volume. Treat it as missing so universe filters do not
    reject cold-started symbols on incomplete evidence."""
    cfg = AutoTraderConfig.from_mapping({"enabled": True, "dry_run": False})
    pool = SignalSnapshotPool(
        quote_volume_24h=1_000_000.0,
        quote_volume_24h_bar_count=12,
    )

    snapshot = await fetch_signal_snapshot(
        pool,
        signal_id=42,
        symbol="CVXUSDT",
        transition="watching->candidate",
        target_ts=None,
        cfg=cfg,
        schema="default",
    )

    assert snapshot is not None
    assert snapshot.quote_volume_24h_usdt is None


@pytest.mark.asyncio
async def test_signal_snapshot_keeps_full_quote_volume_window():
    cfg = AutoTraderConfig.from_mapping({"enabled": True, "dry_run": False})
    pool = SignalSnapshotPool(
        quote_volume_24h=10_000_000.0,
        quote_volume_24h_bar_count=288,
    )

    snapshot = await fetch_signal_snapshot(
        pool,
        signal_id=42,
        symbol="CVXUSDT",
        transition="watching->candidate",
        target_ts=None,
        cfg=cfg,
        schema="default",
    )

    assert snapshot is not None
    assert snapshot.quote_volume_24h_usdt == pytest.approx(10_000_000.0)


@pytest.mark.asyncio
async def test_signal_snapshot_treats_partial_avg_range_as_missing():
    cfg = AutoTraderConfig.from_mapping({"enabled": True, "dry_run": False})
    pool = SignalSnapshotPool(
        avg_bar_range_pct_1h=0.2,
        avg_bar_range_bar_count=2,
    )

    snapshot = await fetch_signal_snapshot(
        pool,
        signal_id=42,
        symbol="CVXUSDT",
        transition="watching->candidate",
        target_ts=None,
        cfg=cfg,
        schema="default",
    )

    assert snapshot is not None
    assert snapshot.avg_bar_range_pct_1h == 0.0


@pytest.mark.asyncio
async def test_signal_snapshot_avg_range_query_uses_strict_1h_window():
    """The avg-range input is a 1h filter, not "latest 12 valid bars
    no matter how far back". Sparse collector coverage must fail open
    instead of reaching back past the signal's 1h window to fill 12 bars."""
    cfg = AutoTraderConfig.from_mapping({"enabled": True, "dry_run": False})
    pool = SignalSnapshotPool()

    await fetch_signal_snapshot(
        pool,
        signal_id=42,
        symbol="CVXUSDT",
        transition="watching->candidate",
        target_ts=None,
        cfg=cfg,
        schema="default",
    )

    snapshot_q = pool.fetchrow_queries[0]
    assert "ts > COALESCE($2, sig.first_seen_at) - INTERVAL '1 hour'" in snapshot_q
    assert "LIMIT 12" not in snapshot_q
