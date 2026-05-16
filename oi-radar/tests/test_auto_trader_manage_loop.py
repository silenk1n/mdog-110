"""Tests for the live manage loop's safety guarantees.

Pinpoints the four risks the code review flagged on PR #17:

  - Orphan algo orders if cancel fails non-deterministically (Finding 2)
  - Pre-entry kline window contaminating MFE/MAE (Finding 3)
  - close + notify race between manage and reconcile (Finding 4)
  - close_market returning zero fill must not write an audit row

Each test isolates one failure mode and proves the manage loop refuses to
proceed rather than leave the system in an inconsistent state.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from auto_trader.exchange import AlgoOrderStatus, ExchangeError, OrderStatus
from auto_trader.main import AutoTraderService, _managed_exit_armed
from auto_trader.risk import AutoTraderConfig
from auto_trader.store import LiveTradeRow


# ---- fixtures ----


def _cfg(**overrides) -> AutoTraderConfig:
    """Manage loop wants at least one managed-exit branch armed to even
    consider acting. We give it the price-failure branch by default; tests
    that exercise a specific branch override accordingly."""
    base = {
        "enabled": True,
        "dry_run": False,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "leverage": 3,
        "max_open_trades": 5,
        "min_opportunity": 60.0,
        "max_control_risk": 55.0,
        "max_short_build_risk": 50.0,
        "min_position_safety": 60.0,
        "max_slippage_buy_pct": 3.0,
        "max_entry_chase_pct": 0.5,
        "one_symbol_cooldown_hours": 24,
        "max_hold_hours": 24,
        "daily_loss_stop_usdt": 0.0,
        "weekly_loss_stop_usdt": 0.0,
        "consecutive_loss_stop": 0,
        "stale_bar_minutes": 15.0,
        "early_exit_minutes": 15,
        "early_exit_price_drop_pct": 1.0,
    }
    base.update(overrides)
    return AutoTraderConfig.from_mapping(base)


def _trade(**overrides) -> LiveTradeRow:
    """A live trade old enough that the early-exit window has elapsed."""
    opened_at = datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc)
    data = {
        "trade_id": 7,
        "signal_id": 42,
        "symbol": "NILUSDT",
        "side": "BUY",
        "entry_price": 0.05,
        "quantity": 1200.0,
        "stop_order_id": "stop-1",
        "take_profit_order_id": "tp-1",
        "exchange_order_id": "entry-1",
        "opened_at": opened_at,
        "stop_loss_price": 0.048,
        "take_profit_price": 0.053,
    }
    data.update(overrides)
    return LiveTradeRow(**data)


class FakeManageExecutor:
    """Executor stub that exercises the cancel-then-close handshake.

    Tests configure failure modes by setting cancel_codes per algo id and
    optionally overriding get_algo_order responses.
    """

    def __init__(
        self,
        *,
        cancel_errors: dict[str, int] | None = None,
        algo_status_after_cancel: dict[str, str] | None = None,
        algo_status_raises: set[str] | None = None,
        close_executed_qty: float = 1200.0,
        close_avg_price: float = 0.0495,
        close_raises: ExchangeError | None = None,
        hedge_mode: bool = False,
    ):
        self.cancel_errors = cancel_errors or {}
        self.algo_status_after_cancel = algo_status_after_cancel or {}
        self.algo_status_raises = algo_status_raises or set()
        self._close_qty = close_executed_qty
        self._close_px = close_avg_price
        self._close_raises = close_raises
        self._hedge = hedge_mode
        self.cancelled: list[str] = []
        self.closed_with: list[dict] = []
        self.get_algo_calls: list[str] = []

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> None:
        code = self.cancel_errors.get(algo_id)
        if code is None:
            self.cancelled.append(algo_id)
            return
        # cancel_algo_order swallows -2011/-4046; for the stub we let the
        # production wrapper logic stand by raising other codes only.
        if code in (-2011, -4046):
            self.cancelled.append(algo_id)
            return
        raise ExchangeError(f"simulated cancel failure {code}", code=code)

    async def get_algo_order(self, symbol: str, algo_id: str) -> AlgoOrderStatus:
        self.get_algo_calls.append(algo_id)
        if algo_id in self.algo_status_raises:
            raise ExchangeError("simulated status fetch failure", code=-1003)
        status = self.algo_status_after_cancel.get(algo_id, "WORKING")
        return AlgoOrderStatus(
            algo_id=algo_id,
            algo_status=status,
            actual_order_id="",
            actual_price=0.0,
            quantity=0.0,
        )

    async def _position_mode_is_hedge(self) -> bool:
        return self._hedge

    async def close_market(self, symbol, side, quantity, *,
                           client_order_id=None, position_side=None,
                           reduce_only=True) -> OrderStatus:
        self.closed_with.append({
            "symbol": symbol, "side": side, "quantity": quantity,
            "position_side": position_side, "reduce_only": reduce_only,
        })
        if self._close_raises is not None:
            raise self._close_raises
        return OrderStatus(
            order_id="manage-close-1",
            status="FILLED",
            executed_qty=self._close_qty,
            avg_price=self._close_px,
        )


# ---- helpers to wire up the service ----


class FakePool:
    pass


def _bar_after_open(opened_at: datetime) -> dict:
    """A 5m bar timestamped after opened_at — that's what
    fetch_market_context_since_open is supposed to enforce now."""
    return {
        "ts": opened_at + timedelta(minutes=20),
        "high": 0.0501,
        "low": 0.04935,  # -1.3% from entry 0.05, past early_exit threshold
        "close": 0.0494,
    }


def _short_failure_bar_after_open(opened_at: datetime) -> dict:
    """A post-open bar where a short is down more than 1%."""
    return {
        "ts": opened_at + timedelta(minutes=20),
        "high": 1.013,
        "low": 1.0,
        "close": 1.012,
    }


def _patch_market_context(monkeypatch, bar: dict | None,
                          oi_pct: float | None = None,
                          cvd: float | None = None):
    async def fake_ctx(pool, *, symbol, opened_at, schema):
        return {"bar": bar, "oi_pct_since_open": oi_pct, "cvd_since_open": cvd}
    monkeypatch.setattr("auto_trader.main.fetch_market_context_since_open", fake_ctx)


def _capture_close_and_notify(monkeypatch, *, claim_result: bool = True):
    closed: list[dict] = []
    notifies: list[dict] = []
    alerts: list[dict] = []

    async def fake_close(pool, **kw):
        closed.append(kw)
        return claim_result

    async def fake_notify(pool, channel, payload):
        notifies.append({"channel": channel, **payload})

    async def fake_alert(pool, source, level, message, schema):
        alerts.append({"source": source, "level": level, "message": message})

    async def fake_persist(pool, **kw):
        # persist_managed_state is exercised by its own tests; here we just
        # need the manage loop to be able to write MFE/MAE without needing
        # a real asyncpg pool.
        pass

    monkeypatch.setattr("auto_trader.main.close_live_trade", fake_close)
    monkeypatch.setattr("auto_trader.main.send_notify", fake_notify)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_alert)
    monkeypatch.setattr("auto_trader.main.persist_managed_state", fake_persist)
    return closed, notifies, alerts


# ---- tests ----


@pytest.mark.asyncio
async def test_manage_aborts_when_algo_cancel_fails_and_status_unknown(monkeypatch):
    """Finding 2: a cancel failure that isn't 'already gone' must NOT lead
    to a market close. The position stays on, protected by the on-exchange
    SL/TP, and an alert is filed for the next pass."""
    trade = _trade()
    _patch_market_context(monkeypatch, _bar_after_open(trade.opened_at))
    closed, notifies, alerts = _capture_close_and_notify(monkeypatch)
    executor = FakeManageExecutor(
        cancel_errors={"stop-1": -1003},  # rate limit, transient
        algo_status_after_cancel={"stop-1": "WORKING"},
    )

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, _cfg(), schema="default")

    assert executor.closed_with == [], "close_market must not fire when cancel cannot be confirmed"
    assert closed == []
    assert notifies == []
    assert any("aborted" in a["message"] for a in alerts)


@pytest.mark.asyncio
async def test_manage_proceeds_when_cancel_failure_but_status_shows_terminal(monkeypatch):
    """An algo that errored on cancel but is now CANCELED can be safely
    treated as gone — proceed with the close."""
    trade = _trade()
    _patch_market_context(monkeypatch, _bar_after_open(trade.opened_at))
    closed, notifies, _alerts = _capture_close_and_notify(monkeypatch)
    executor = FakeManageExecutor(
        cancel_errors={"stop-1": -1003},
        algo_status_after_cancel={"stop-1": "CANCELED"},  # actually gone
    )

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, _cfg(), schema="default")

    assert executor.closed_with, "must close once both algos are confirmed gone"
    assert closed and closed[0]["status"] == "managed_exit"
    assert notifies and notifies[0]["status"] == "managed_exit"


@pytest.mark.asyncio
async def test_manage_defers_when_algo_status_shows_protection_fired(monkeypatch):
    """TRIGGERED/FILLED protection orders are not merely "gone"; they mean
    the exchange-side SL/TP already owns the exit. Managed close must stand
    down and let reconcile record the real sl_hit/tp_hit."""
    trade = _trade()
    _patch_market_context(monkeypatch, _bar_after_open(trade.opened_at))
    closed, notifies, alerts = _capture_close_and_notify(monkeypatch)
    executor = FakeManageExecutor(
        cancel_errors={"stop-1": -1003},
        algo_status_after_cancel={"stop-1": "TRIGGERED"},
    )

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, _cfg(), schema="default")

    assert executor.closed_with == []
    assert closed == []
    assert notifies == []
    assert alerts == []


@pytest.mark.asyncio
async def test_manage_skips_when_no_post_open_bar(monkeypatch):
    """Finding 3: if fetch_market_context_since_open returns bar=None
    (no 5m bar has closed since entry), the manage loop must do nothing —
    no DB updates, no close, no MFE/MAE write."""
    trade = _trade()
    _patch_market_context(monkeypatch, bar=None)
    closed, notifies, _alerts = _capture_close_and_notify(monkeypatch)

    persists: list[dict] = []

    async def fake_persist(pool, **kw):
        persists.append(kw)

    # Override the no-op persist installed by _capture_close_and_notify with
    # a capturing one so we can assert "called zero times".
    monkeypatch.setattr("auto_trader.main.persist_managed_state", fake_persist)
    executor = FakeManageExecutor()

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, _cfg(), schema="default")

    assert executor.closed_with == []
    assert closed == []
    assert notifies == []
    assert persists == [], "no bar → no MFE/MAE persistence"


@pytest.mark.asyncio
async def test_manage_does_not_emit_notify_when_db_close_loses_race(monkeypatch):
    """Finding 4: if close_live_trade returns False because the reconcile
    loop already won the close, the manage loop must NOT emit a competing
    auto_trade_emit. An alert documents the over-flatten."""
    trade = _trade()
    _patch_market_context(monkeypatch, _bar_after_open(trade.opened_at))
    closed, notifies, alerts = _capture_close_and_notify(monkeypatch, claim_result=False)
    executor = FakeManageExecutor(close_executed_qty=1200.0)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, _cfg(), schema="default")

    assert closed and closed[0]["status"] == "managed_exit"
    assert notifies == [], "no notify when manage lost the close race"
    assert any("already closed by another path" in a["message"] for a in alerts)


@pytest.mark.asyncio
async def test_manage_does_not_write_close_on_zero_fill(monkeypatch):
    """close_market returning executedQty=0 means there was no position to
    close. Writing managed_exit anyway would fabricate exit_price from the
    latest bar — leave the audit row alone and let reconcile own it."""
    trade = _trade()
    _patch_market_context(monkeypatch, _bar_after_open(trade.opened_at))
    closed, notifies, _alerts = _capture_close_and_notify(monkeypatch)
    executor = FakeManageExecutor(close_executed_qty=0.0)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, _cfg(), schema="default")

    assert executor.closed_with, "close_market still attempted (zero fill detected post-call)"
    assert closed == [], "no close_live_trade with phantom exit_price"
    assert notifies == []


@pytest.mark.asyncio
async def test_manage_no_op_when_no_managed_exit_branch_enabled(monkeypatch):
    """The arming check happens in the loop wrapper, not _manage_one. But
    if every threshold is 0 (default config), _manage_one should still be
    a no-op even if invoked, because evaluate_managed_exit returns no
    outcome and no actions for a long-side trade."""
    trade = _trade()
    _patch_market_context(monkeypatch, _bar_after_open(trade.opened_at))
    closed, notifies, _alerts = _capture_close_and_notify(monkeypatch)
    persists: list[dict] = []

    async def fake_persist(pool, **kw):
        persists.append(kw)

    monkeypatch.setattr("auto_trader.main.persist_managed_state", fake_persist)

    # No managed-exit branches enabled.
    cfg = _cfg(early_exit_minutes=0, early_exit_price_drop_pct=0)
    executor = FakeManageExecutor()
    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, cfg, schema="default")

    assert executor.closed_with == []
    assert closed == []
    assert notifies == []
    # MFE/MAE is still persisted every poll so analytics can compute the
    # distribution. Validate that we wrote a row but with no managed_reason
    # (i.e. no state change, just telemetry).
    assert persists and persists[0]["managed_reason"] is None


def test_short_only_managed_exit_knobs_arm_live_loop():
    """Regression for PR #26 review: production keeps long managed-exit knobs
    at 0 but enables the _short knobs. The live manage wrapper must still
    query open trades; otherwise short overlays never run in live mode."""
    cfg = _cfg(
        early_exit_minutes=0,
        early_exit_price_drop_pct=0,
        aging_exit_minutes=0,
        breakeven_arm_mfe_pct=0,
        trail_arm_mfe_pct=0,
        early_exit_minutes_short=15,
        early_exit_price_rise_pct=1.0,
    )

    assert _managed_exit_armed(cfg) is True


@pytest.mark.asyncio
async def test_manage_closes_short_with_buy_side_and_short_position(monkeypatch):
    """A live SELL managed exit must close with BUY and hedge positionSide
    SHORT. This locks the path that was previously BUY-only."""
    trade = _trade(
        side="SELL",
        entry_price=1.0,
        quantity=60.0,
        stop_loss_price=1.04,
        take_profit_price=0.94,
    )
    _patch_market_context(monkeypatch, _short_failure_bar_after_open(trade.opened_at))
    closed, notifies, _alerts = _capture_close_and_notify(monkeypatch)
    executor = FakeManageExecutor(
        close_executed_qty=60.0,
        close_avg_price=1.012,
        hedge_mode=True,
    )
    cfg = _cfg(
        early_exit_minutes=0,
        early_exit_price_drop_pct=0,
        early_exit_minutes_short=15,
        early_exit_price_rise_pct=1.0,
    )

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._manage_one(FakePool(), executor, trade, cfg, schema="default")

    assert executor.closed_with == [{
        "symbol": "NILUSDT",
        "side": "BUY",
        "quantity": "60.000000",
        "position_side": "SHORT",
        "reduce_only": False,
    }]
    assert closed and closed[0]["status"] == "managed_exit"
    assert closed[0]["managed_reason"] == "early_price_fail"
    assert closed[0]["realized_pnl_usdt"] == pytest.approx(-0.72)
    assert notifies and notifies[0]["status"] == "managed_exit"
