from __future__ import annotations

import pytest

from auto_trader.exchange import AlgoOrderStatus
from auto_trader.main import AutoTraderService
from auto_trader.store import LiveTradeRow


class FakeReconcileExecutor:
    """Just enough of BinanceFuturesExecutor for the reconcile loop.

    SL/TP now live on the algo service, so the reconciler calls
    `get_algo_order` and `cancel_algo_order`. A non-empty actual_order_id
    is the canonical "this algo fired" signal.
    """

    def __init__(self, *, stop_fired: bool = False, tp_fired: bool = False,
                 stop_price: float = 0.0, tp_price: float = 0.0,
                 stop_qty: float = 0.0, tp_qty: float = 0.0):
        self._stop_fired = stop_fired
        self._tp_fired = tp_fired
        self._stop_price = stop_price
        self._tp_price = tp_price
        self._stop_qty = stop_qty
        self._tp_qty = tp_qty
        self.cancelled: list[str] = []

    async def get_algo_order(self, symbol: str, algo_id: str) -> AlgoOrderStatus:
        if algo_id == "stop-1":
            return AlgoOrderStatus(
                algo_id=algo_id,
                algo_status="FILLED" if self._stop_fired else "WORKING",
                actual_order_id="real-stop-1" if self._stop_fired else "",
                actual_price=self._stop_price,
                quantity=self._stop_qty,
            )
        if algo_id == "tp-1":
            return AlgoOrderStatus(
                algo_id=algo_id,
                algo_status="FILLED" if self._tp_fired else "WORKING",
                actual_order_id="real-tp-1" if self._tp_fired else "",
                actual_price=self._tp_price,
                quantity=self._tp_qty,
            )
        raise AssertionError(f"unexpected algo id {algo_id}")

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> None:
        self.cancelled.append(algo_id)


class FakePool:
    """Captures close_live_trade SQL parameters via the helper monkeypatch."""

    pass


def _trade() -> LiveTradeRow:
    return LiveTradeRow(
        trade_id=7,
        signal_id=42,
        symbol="NILUSDT",
        side="BUY",
        entry_price=0.05,
        quantity=1200.0,
        stop_order_id="stop-1",
        take_profit_order_id="tp-1",
        exchange_order_id="entry-1",
    )


def _short_trade() -> LiveTradeRow:
    trade = _trade()
    return LiveTradeRow(
        trade_id=trade.trade_id,
        signal_id=trade.signal_id,
        symbol=trade.symbol,
        side="SELL",
        entry_price=trade.entry_price,
        quantity=trade.quantity,
        stop_order_id=trade.stop_order_id,
        take_profit_order_id=trade.take_profit_order_id,
        exchange_order_id=trade.exchange_order_id,
    )


def _capture_emits(monkeypatch) -> list[dict]:
    emits: list[dict] = []

    async def fake_notify(pool, channel, payload):
        emits.append({"channel": channel, **payload})

    monkeypatch.setattr("auto_trader.main.send_notify", fake_notify)
    return emits


@pytest.mark.asyncio
async def test_reconcile_closes_trade_when_stop_fills(monkeypatch):
    executor = FakeReconcileExecutor(
        stop_fired=True, stop_price=0.048, stop_qty=1200.0,
    )
    closed: list[dict] = []

    async def fake_close(pool, *, trade_id, status, exit_price,
                         realized_pnl_usdt, schema):
        closed.append({"trade_id": trade_id, "status": status,
                       "exit_price": exit_price,
                       "realized_pnl_usdt": realized_pnl_usdt})
        # close_live_trade now returns whether it won the atomic close —
        # True here means no parallel manage loop beat us, so reconcile
        # should proceed to emit auto_trade_emit.
        return True

    monkeypatch.setattr("auto_trader.main.close_live_trade", fake_close)
    emits = _capture_emits(monkeypatch)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._reconcile_one(FakePool(), executor, _trade(), schema="default")

    assert executor.cancelled == ["tp-1"]
    assert closed == [{
        "trade_id": 7,
        "status": "sl_hit",
        "exit_price": 0.048,
        "realized_pnl_usdt": pytest.approx((0.048 - 0.05) * 1200.0),
    }]
    assert emits == [{
        "channel": "auto_trade_emit",
        "event": "close",
        "trade_id": 7,
        "signal_id": 42,
        "symbol": "NILUSDT",
        "mode": "live",
        "status": "sl_hit",
    }]


@pytest.mark.asyncio
async def test_reconcile_closes_trade_when_take_profit_fills(monkeypatch):
    executor = FakeReconcileExecutor(
        tp_fired=True, tp_price=0.053, tp_qty=1200.0,
    )
    closed: list[dict] = []

    async def fake_close(pool, *, trade_id, status, exit_price,
                         realized_pnl_usdt, schema):
        closed.append({"trade_id": trade_id, "status": status,
                       "exit_price": exit_price,
                       "realized_pnl_usdt": realized_pnl_usdt})
        # close_live_trade now returns whether it won the atomic close —
        # True here means no parallel manage loop beat us, so reconcile
        # should proceed to emit auto_trade_emit.
        return True

    monkeypatch.setattr("auto_trader.main.close_live_trade", fake_close)
    emits = _capture_emits(monkeypatch)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._reconcile_one(FakePool(), executor, _trade(), schema="default")

    assert executor.cancelled == ["stop-1"]
    assert closed[0]["status"] == "tp_hit"
    assert closed[0]["exit_price"] == 0.053
    assert closed[0]["realized_pnl_usdt"] == pytest.approx((0.053 - 0.05) * 1200.0)
    assert emits and emits[0]["status"] == "tp_hit"
    assert emits[0]["event"] == "close"


@pytest.mark.asyncio
async def test_reconcile_short_take_profit_is_positive_pnl(monkeypatch):
    executor = FakeReconcileExecutor(
        tp_fired=True, tp_price=0.047, tp_qty=1200.0,
    )
    closed: list[dict] = []

    async def fake_close(pool, *, trade_id, status, exit_price,
                         realized_pnl_usdt, schema):
        closed.append({"trade_id": trade_id, "status": status,
                       "exit_price": exit_price,
                       "realized_pnl_usdt": realized_pnl_usdt})
        return True

    monkeypatch.setattr("auto_trader.main.close_live_trade", fake_close)
    _capture_emits(monkeypatch)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._reconcile_one(FakePool(), executor, _short_trade(), schema="default")

    assert closed[0]["status"] == "tp_hit"
    assert closed[0]["exit_price"] == 0.047
    assert closed[0]["realized_pnl_usdt"] == pytest.approx((0.05 - 0.047) * 1200.0)


@pytest.mark.asyncio
async def test_reconcile_short_stop_loss_is_negative_pnl(monkeypatch):
    executor = FakeReconcileExecutor(
        stop_fired=True, stop_price=0.052, stop_qty=1200.0,
    )
    closed: list[dict] = []

    async def fake_close(pool, *, trade_id, status, exit_price,
                         realized_pnl_usdt, schema):
        closed.append({"trade_id": trade_id, "status": status,
                       "exit_price": exit_price,
                       "realized_pnl_usdt": realized_pnl_usdt})
        return True

    monkeypatch.setattr("auto_trader.main.close_live_trade", fake_close)
    _capture_emits(monkeypatch)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._reconcile_one(FakePool(), executor, _short_trade(), schema="default")

    assert closed[0]["status"] == "sl_hit"
    assert closed[0]["exit_price"] == 0.052
    assert closed[0]["realized_pnl_usdt"] == pytest.approx((0.05 - 0.052) * 1200.0)


@pytest.mark.asyncio
async def test_reconcile_noop_when_neither_side_filled(monkeypatch):
    executor = FakeReconcileExecutor()  # both unfired by default
    closed: list[dict] = []

    async def fake_close(pool, **kwargs):
        closed.append(kwargs)

    monkeypatch.setattr("auto_trader.main.close_live_trade", fake_close)
    emits = _capture_emits(monkeypatch)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._reconcile_one(FakePool(), executor, _trade(), schema="default")

    assert closed == []
    assert executor.cancelled == []
    assert emits == []


@pytest.mark.asyncio
async def test_reconcile_does_not_emit_when_manage_loop_won_the_close(monkeypatch):
    """Reconcile side of the close+notify race: if close_live_trade returns
    False because the manage loop already moved the row off 'open', we must
    not double-emit auto_trade_emit. Symmetric to the manage-loop test."""
    executor = FakeReconcileExecutor(
        stop_fired=True, stop_price=0.048, stop_qty=1200.0,
    )

    async def fake_close(pool, **kw):
        return False  # race lost

    monkeypatch.setattr("auto_trader.main.close_live_trade", fake_close)
    emits = _capture_emits(monkeypatch)

    svc = AutoTraderService.__new__(AutoTraderService)
    await svc._reconcile_one(FakePool(), executor, _trade(), schema="default")

    # Sibling algo cancel is fine to issue either way (idempotent on -2011);
    # the contract is no duplicate notification.
    assert emits == []
