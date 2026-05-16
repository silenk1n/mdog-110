from __future__ import annotations

import pytest
from decimal import Decimal

from auto_trader.exchange import BinanceFuturesExecutor, ExchangeError
from auto_trader.risk import AutoTraderConfig, TradePlan


class FakeBinanceExecutor(BinanceFuturesExecutor):
    def __init__(self, *, fail_on: str | None = None, hedge_mode: bool = False):
        super().__init__(api_key="key", api_secret="secret", base_url="https://example.test")
        self.signed_calls = []
        self._fail_on = fail_on
        self._hedge_mode = hedge_mode

    async def _symbol_filters(self, symbol: str):
        return {"step_size": Decimal("0.001"), "tick_size": Decimal("0.000001")}

    async def _position_mode_is_hedge(self) -> bool:
        return self._hedge_mode

    async def _signed(self, method: str, path: str, params: dict):
        self.signed_calls.append((method, path, dict(params)))
        if path == "/fapi/v1/marginType":
            return {"ok": True}
        if path == "/fapi/v1/leverage":
            return {"leverage": params["leverage"]}
        if path == "/fapi/v1/order":
            order_type = params.get("type")
            if order_type == self._fail_on:
                raise ExchangeError(f"simulated failure on {order_type}", code=-1000)
            if order_type == "MARKET" and str(params.get("newClientOrderId", "")).endswith("_panic"):
                return {"orderId": 9999, "status": "FILLED",
                        "executedQty": "1200", "avgPrice": "0.0498"}
            if order_type == "MARKET":
                return {"orderId": 1001, "executedQty": "1200", "avgPrice": "0.0502"}
        if path == "/fapi/v1/algoOrder" and method == "POST":
            order_type = params.get("type")
            if order_type == self._fail_on:
                raise ExchangeError(f"simulated failure on {order_type}", code=-1000)
            if order_type == "STOP_MARKET":
                return {"algoId": 1002, "algoStatus": "NEW"}
            if order_type == "TAKE_PROFIT_MARKET":
                return {"algoId": 1003, "algoStatus": "NEW"}
        if method == "DELETE" and path == "/fapi/v1/algoOrder":
            return {"algoId": params["algoId"], "code": "200", "msg": "success"}
        if method == "DELETE" and path == "/fapi/v1/order":
            return {"orderId": params["orderId"]}
        raise AssertionError(f"Unexpected signed call: {method} {path} {params}")


def _cfg():
    return AutoTraderConfig.from_mapping({
        "enabled": True,
        "dry_run": False,
        "account_equity_usdt": 600,
        "position_margin_usdt": 20,
        "leverage": 3,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "max_open_trades": 5,
    })


def _plan():
    return TradePlan(
        signal_id=42,
        symbol="NILUSDT",
        side="BUY",
        entry_price=0.05,
        notional_usdt=60,
        margin_usdt=20,
        quantity=1200,
        stop_loss_price=0.048,
        take_profit_price=0.053,
        max_loss_usdt=2.4,
        target_profit_usdt=3.6,
        leverage=3,
    )


def _short_plan():
    return TradePlan(
        signal_id=43,
        symbol="NILUSDT",
        side="SELL",
        entry_price=0.05,
        notional_usdt=60,
        margin_usdt=20,
        quantity=1200,
        stop_loss_price=0.052,
        take_profit_price=0.047,
        max_loss_usdt=2.4,
        target_profit_usdt=3.6,
        leverage=3,
    )


@pytest.mark.asyncio
async def test_live_executor_uses_market_entry_and_algo_trigger_exits():
    executor = FakeBinanceExecutor()

    result = await executor.open_trade(_plan(), _cfg())

    order_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/order"]
    algo_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/algoOrder"]
    entry = order_calls[0][2]
    stop = algo_calls[0][2]
    take_profit = algo_calls[1][2]

    # Entry stays on the legacy endpoint — MARKET orders weren't migrated.
    assert entry["type"] == "MARKET"
    assert entry["side"] == "BUY"
    assert "price" not in entry
    assert "timeInForce" not in entry
    assert entry["quantity"] == "1200"

    # SL/TP must now go through /fapi/v1/algoOrder; legacy endpoint returns
    # -4120 for these order types after Binance's 2025-12-09 migration.
    assert stop["algoType"] == "CONDITIONAL"
    assert stop["type"] == "STOP_MARKET"
    assert stop["side"] == "SELL"
    assert stop["closePosition"] == "true"
    assert "quantity" not in stop
    assert "reduceOnly" not in stop
    assert "stopPrice" not in stop  # renamed to triggerPrice
    assert stop["workingType"] == "MARK_PRICE"

    assert take_profit["algoType"] == "CONDITIONAL"
    assert take_profit["type"] == "TAKE_PROFIT_MARKET"
    assert take_profit["side"] == "SELL"
    assert take_profit["closePosition"] == "true"
    assert "quantity" not in take_profit
    assert "reduceOnly" not in take_profit
    assert "stopPrice" not in take_profit
    assert take_profit["workingType"] == "MARK_PRICE"

    assert result.status == "open"
    assert result.entry_price == 0.0502
    assert result.quantity == 1200.0
    # IDs now hold algoId from the algo endpoint, not orderId.
    assert result.stop_order_id == "1002"
    assert result.take_profit_order_id == "1003"


@pytest.mark.asyncio
async def test_live_executor_uses_short_entry_and_buy_algo_trigger_exits():
    executor = FakeBinanceExecutor()

    result = await executor.open_trade(_short_plan(), _cfg())

    order_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/order"]
    algo_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/algoOrder"]
    entry = order_calls[0][2]
    stop = algo_calls[0][2]
    take_profit = algo_calls[1][2]

    assert entry["type"] == "MARKET"
    assert entry["side"] == "SELL"
    assert entry["quantity"] == "1200"

    assert stop["type"] == "STOP_MARKET"
    assert stop["side"] == "BUY"
    assert stop["closePosition"] == "true"
    assert stop["triggerPrice"] == "0.052208"

    assert take_profit["type"] == "TAKE_PROFIT_MARKET"
    assert take_profit["side"] == "BUY"
    assert take_profit["closePosition"] == "true"
    assert take_profit["triggerPrice"] == "0.047188"

    assert result.status == "open"
    assert result.entry_price == 0.0502
    assert result.quantity == 1200.0


@pytest.mark.asyncio
async def test_live_executor_sets_long_position_side_in_hedge_mode():
    executor = FakeBinanceExecutor(hedge_mode=True)

    await executor.open_trade(_plan(), _cfg())

    order_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/order"]
    algo_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/algoOrder"]
    entry = order_calls[0][2]
    stop = algo_calls[0][2]
    take_profit = algo_calls[1][2]

    assert entry["side"] == "BUY"
    assert entry["positionSide"] == "LONG"

    assert stop["side"] == "SELL"
    assert stop["positionSide"] == "LONG"
    assert stop["closePosition"] == "true"

    assert take_profit["side"] == "SELL"
    assert take_profit["positionSide"] == "LONG"
    assert take_profit["closePosition"] == "true"


@pytest.mark.asyncio
async def test_live_executor_sets_short_position_side_in_hedge_mode():
    executor = FakeBinanceExecutor(hedge_mode=True)

    await executor.open_trade(_short_plan(), _cfg())

    order_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/order"]
    algo_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/algoOrder"]
    entry = order_calls[0][2]
    stop = algo_calls[0][2]
    take_profit = algo_calls[1][2]

    assert entry["side"] == "SELL"
    assert entry["positionSide"] == "SHORT"

    assert stop["side"] == "BUY"
    assert stop["positionSide"] == "SHORT"
    assert stop["closePosition"] == "true"

    assert take_profit["side"] == "BUY"
    assert take_profit["positionSide"] == "SHORT"
    assert take_profit["closePosition"] == "true"


@pytest.mark.asyncio
async def test_sl_tp_anchored_to_actual_fill_not_planned_entry():
    """plan.entry_price came from signal.latest_price, but the MARKET fill
    can slip. Anchoring SL/TP to plan.* risks placing them on the wrong side
    of mark on thin alts. SL/TP must be recomputed from result.entry_price
    (avgPrice) using cfg.stop_loss_pct / cfg.take_profit_pct."""
    executor = FakeBinanceExecutor()
    # Fake fills MARKET BUY at avgPrice 0.0502 — slipped 0.4% above plan 0.05.
    # cfg = stop_loss_pct=4, take_profit_pct=6.
    #   actual SL = 0.0502 * 0.96 = 0.048192
    #   actual TP = 0.0502 * 1.06 = 0.053212

    await executor.open_trade(_plan(), _cfg())

    algo_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/algoOrder"]
    stop = algo_calls[0][2]
    take_profit = algo_calls[1][2]

    assert stop["triggerPrice"] == "0.048192"
    assert take_profit["triggerPrice"] == "0.053212"


@pytest.mark.asyncio
async def test_live_executor_attaches_deterministic_client_order_ids():
    """Entry uses newClientOrderId on the legacy endpoint; SL/TP use
    clientAlgoId on the algo endpoint. Same naming scheme either way."""
    executor = FakeBinanceExecutor()

    await executor.open_trade(_plan(), _cfg())

    order_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/order"]
    algo_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/algoOrder"]
    assert order_calls[0][2]["newClientOrderId"] == "oitrd_42_entry"
    assert algo_calls[0][2]["clientAlgoId"] == "oitrd_42_stop"
    assert algo_calls[1][2]["clientAlgoId"] == "oitrd_42_tp"


@pytest.mark.asyncio
async def test_live_executor_panic_closes_when_stop_submission_fails():
    """If SL fails after a MARKET entry filled, the position would be naked.
    Executor must immediately close the position with a reduce-only market
    order and surface protect_failed instead of returning success."""
    executor = FakeBinanceExecutor(fail_on="STOP_MARKET")

    result = await executor.open_trade(_plan(), _cfg())

    assert result.status == "protect_failed"
    assert result.error and "force-closed" in result.error
    assert result.panic_exit_price == 0.0498
    assert result.panic_exit_qty == 1200.0

    # Panic close stays on the legacy /fapi/v1/order endpoint because it's
    # a MARKET order, not a conditional one.
    order_calls = [c for c in executor.signed_calls if c[1] == "/fapi/v1/order"]
    panic = order_calls[-1][2]
    assert panic["type"] == "MARKET"
    assert panic["side"] == "SELL"
    assert panic["reduceOnly"] == "true"
    assert panic["newClientOrderId"] == "oitrd_42_panic"


@pytest.mark.asyncio
async def test_live_executor_panic_closes_short_with_buy():
    executor = FakeBinanceExecutor(fail_on="STOP_MARKET", hedge_mode=True)

    result = await executor.open_trade(_short_plan(), _cfg())

    assert result.status == "protect_failed"
    order_calls = [call for call in executor.signed_calls if call[1] == "/fapi/v1/order"]
    panic = order_calls[-1][2]
    assert panic["type"] == "MARKET"
    assert panic["side"] == "BUY"
    assert panic["positionSide"] == "SHORT"
    assert "reduceOnly" not in panic


@pytest.mark.asyncio
async def test_live_executor_panic_close_uses_long_position_side_in_hedge_mode():
    executor = FakeBinanceExecutor(fail_on="STOP_MARKET", hedge_mode=True)

    result = await executor.open_trade(_plan(), _cfg())

    assert result.status == "protect_failed"
    order_calls = [call for call in executor.signed_calls if call[1] == "/fapi/v1/order"]
    panic = order_calls[-1][2]
    assert panic["type"] == "MARKET"
    assert panic["side"] == "SELL"
    assert panic["positionSide"] == "LONG"
    assert "reduceOnly" not in panic


@pytest.mark.asyncio
async def test_live_executor_panic_closes_when_take_profit_submission_fails():
    """SL succeeds but TP errors. Must cancel the SL (on the algo endpoint,
    since SL is an algo order now) and force-close so the position never
    sits with only one side of protection."""
    executor = FakeBinanceExecutor(fail_on="TAKE_PROFIT_MARKET")

    result = await executor.open_trade(_plan(), _cfg())

    assert result.status == "protect_failed"

    # SL cancel must hit the algo endpoint — DELETE /fapi/v1/order on an
    # algoId would 404 / -4120, leaving a dangling SL on Binance.
    algo_cancels = [c for c in executor.signed_calls
                    if c[0] == "DELETE" and c[1] == "/fapi/v1/algoOrder"]
    assert algo_cancels and str(algo_cancels[0][2]["algoId"]) == "1002"

    market_closes = [c for c in executor.signed_calls
                     if c[1] == "/fapi/v1/order"
                     and c[2].get("type") == "MARKET"
                     and c[2].get("reduceOnly") == "true"]
    assert market_closes
