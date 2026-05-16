from __future__ import annotations

import hmac
import logging
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from hashlib import sha256
from urllib.parse import urlencode

import httpx

from auto_trader.risk import AutoTraderConfig, TradePlan


log = logging.getLogger("auto_trader.exchange")


@dataclass(frozen=True)
class ExecutionResult:
    mode: str
    status: str
    entry_price: float
    quantity: float
    exchange_order_id: str | None = None
    stop_order_id: str | None = None
    take_profit_order_id: str | None = None
    error: str | None = None
    # Populated only when status='protect_failed' and the panic close fired:
    # the reduce-only SELL fill that flattened the position. Used by the
    # store layer to write closed_at / exit_price / realized_pnl_usdt so
    # the loss feeds the daily/weekly/consecutive-loss circuit breakers.
    panic_exit_price: float | None = None
    panic_exit_qty: float | None = None


@dataclass(frozen=True)
class OrderStatus:
    order_id: str
    status: str  # NEW / PARTIALLY_FILLED / FILLED / CANCELED / EXPIRED / ...
    executed_qty: float
    avg_price: float


@dataclass(frozen=True)
class AlgoOrderStatus:
    """Snapshot of a conditional (algo) order. Maps onto Binance's
    GET /fapi/v1/algoOrder response shape.

    `algo_status` values seen in production: NEW, WORKING (untriggered),
    TRIGGERED, FILLED (the spawned market order completed), CANCELED,
    EXPIRED, REJECTED. We treat any non-empty `actual_order_id` as
    "it fired and there is a realized fill to read."
    """
    algo_id: str
    algo_status: str
    actual_order_id: str
    actual_price: float
    quantity: float


class ExchangeError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class InsufficientMarginError(ExchangeError):
    """Raised by the pre-flight balance check when the live account does not
    have enough free margin to safely open `plan`. Keeping it separate from
    generic ExchangeError lets the service treat it as a normal rejection
    (no audit row, no entry_unknown) and trip a cool-down breaker after N
    consecutive misses, rather than masquerading as "Margin is insufficient"
    inside an entry_unknown row."""
    def __init__(self, available: float, required: float):
        super().__init__(
            f"available margin {available:.4f} USDT < required {required:.4f} USDT",
            code=-2019,
        )
        self.available = float(available)
        self.required = float(required)


def _client_order_id(signal_id: int, kind: str) -> str:
    # Binance allows [a-zA-Z0-9_-], max 36 chars. signal_id is bigint, fits easily.
    # NOTE: per Binance USD-M New Order docs, newClientOrderId only has to be
    # unique among the user's *open* orders — it is NOT a hard idempotency
    # guarantee for MARKET orders, which fill immediately. We rely on this id
    # for tracing and recovery (origClientOrderId lookup), not to prevent
    # duplicate fills. The single-threaded LISTEN consumer plus the partial
    # unique index on (signal_id, mode) is what actually keeps us honest.
    return f"oitrd_{signal_id}_{kind}"


class PaperExecutor:
    async def open_trade(self, plan: TradePlan, cfg: AutoTraderConfig) -> ExecutionResult:
        return ExecutionResult(
            mode="dry_run",
            status="paper_open",
            entry_price=plan.entry_price,
            quantity=plan.quantity,
            exchange_order_id=f"paper-entry-{plan.signal_id}",
            stop_order_id=f"paper-stop-{plan.signal_id}",
            take_profit_order_id=f"paper-tp-{plan.signal_id}",
        )


class BinanceFuturesExecutor:
    def __init__(self, *, api_key: str, api_secret: str, base_url: str):
        if not api_key or not api_secret:
            raise ValueError("Binance API key/secret are required for live auto trading")
        self._api_key = api_key
        self._api_secret = api_secret.encode("utf-8")
        self._base_url = base_url.rstrip("/")
        self._filters: dict[str, dict[str, Decimal]] = {}
        self._hedge_mode: bool | None = None

    async def get_available_balance(self) -> float:
        """Free USDT margin reported by /fapi/v2/account.availableBalance.

        availableBalance reflects what Binance will let us put toward a new
        position right now — totalWalletBalance net of margin already locked
        by open positions and working orders. Reading it once per signal is
        the canonical way to avoid -2019 "Margin is insufficient" after
        firing the MARKET entry."""
        data = await self._signed("GET", "/fapi/v2/account", {})
        raw = data.get("availableBalance")
        if raw is None:
            raise ExchangeError("availableBalance missing from /fapi/v2/account response")
        try:
            return float(raw)
        except (TypeError, ValueError) as exc:
            raise ExchangeError(f"availableBalance not numeric: {raw!r}") from exc

    async def preflight_open(self, plan: TradePlan, cfg: AutoTraderConfig) -> None:
        """Reject the trade before any exchange mutation if free margin is
        below `plan.margin_usdt * margin_buffer_pct`. Raises
        InsufficientMarginError on miss so the caller writes a clean
        rejection row instead of an entry_unknown ghost.

        Buffer rationale: MARKET fills can slip a few bp on thin alts, the
        SL/TP algo orders also lock a small maintenance margin, and we want
        a head-room cushion so a couple of basis-point slippage events do
        not trip -2019 at the exchange. 1.2x default ≈ 20% headroom on the
        ISOLATED margin block."""
        if cfg.margin_buffer_pct <= 0:
            return
        available = await self.get_available_balance()
        required = float(plan.margin_usdt) * float(cfg.margin_buffer_pct)
        if available + 1e-9 < required:
            raise InsufficientMarginError(available=available, required=required)

    async def get_symbol_exposure(self, symbol: str) -> float:
        """Total open exposure for the symbol across position sides.

        Returns sum of |positionAmt| over every positionRisk row for the
        symbol. In one-way mode this is the abs of the single row.
        In hedge mode there can be a LONG row AND a SHORT row; signed
        sum can cancel to 0 (LONG=+1200 + SHORT=-1200) even though the
        account carries 2400 contracts of two-sided risk. Summing
        absolutes keeps the entry_unknown sweep honest: any non-zero
        return means "there is exposure on this symbol; do not release
        the symbol_open lock."
        """
        data = await self._signed("GET", "/fapi/v2/positionRisk", {"symbol": symbol})
        rows = data if isinstance(data, list) else [data]
        total_abs = 0.0
        for row in rows:
            try:
                total_abs += abs(float(row.get("positionAmt") or 0))
            except (TypeError, ValueError):
                continue
        return total_abs

    async def open_trade(self, plan: TradePlan, cfg: AutoTraderConfig) -> ExecutionResult:
        filters = await self._symbol_filters(plan.symbol)
        quantity = _format_decimal(_round_down(Decimal(str(plan.quantity)), filters["step_size"]))
        hedge_mode = await self._position_mode_is_hedge()
        entry_side = plan.side
        close_side = _close_side(entry_side)
        position_side = _hedge_position_side(entry_side)
        entry_position = {"positionSide": position_side} if hedge_mode else {}

        await self._change_margin_type(plan.symbol, "ISOLATED")
        await self._signed("POST", "/fapi/v1/leverage", {
            "symbol": plan.symbol,
            "leverage": cfg.leverage,
        })

        entry = await self._signed("POST", "/fapi/v1/order", {
            "symbol": plan.symbol,
            "side": entry_side,
            "type": "MARKET",
            "quantity": quantity,
            "newOrderRespType": "RESULT",
            "newClientOrderId": _client_order_id(plan.signal_id, "entry"),
            **entry_position,
        })
        order_id = str(entry.get("orderId") or "")
        executed_qty = float(entry.get("executedQty") or 0)
        if executed_qty <= 0:
            return ExecutionResult(
                mode="live",
                status="entry_expired",
                entry_price=plan.entry_price,
                quantity=0.0,
                exchange_order_id=order_id,
            )

        avg_price = float(entry.get("avgPrice") or plan.entry_price)
        qty_text = _format_decimal(_round_down(Decimal(str(executed_qty)), filters["step_size"]))

        # Recompute SL/TP from actual fill, not plan.stop_loss_price/take_profit_price.
        # plan.* were anchored to signal.latest_price; on thin alts a MARKET fill
        # can slip enough that the planned stopPrice ends up on the wrong side
        # of mark and Binance rejects with -2021 "Order would immediately trigger".
        sl_pct = cfg.stop_loss_pct_for(entry_side)
        tp_pct = cfg.take_profit_pct_for(entry_side)
        if entry_side == "BUY":
            actual_stop = avg_price * (1 - sl_pct / 100)
            actual_tp = avg_price * (1 + tp_pct / 100)
        else:
            actual_stop = avg_price * (1 + sl_pct / 100)
            actual_tp = avg_price * (1 - tp_pct / 100)
        stop_price = _format_decimal(_round_down(Decimal(str(actual_stop)), filters["tick_size"]))
        take_profit_price = _format_decimal(_round_down(Decimal(str(actual_tp)), filters["tick_size"]))

        # closePosition=true tells Binance to flatten whatever position exists
        # at trigger time. This sidesteps the few-hundred-ms post-fill window
        # where positionRisk hasn't yet acked the new long, during which a
        # quantity-based SL would 400 with -2022 ReduceOnly Order is rejected.
        # Per Binance docs, closePosition cannot be combined with quantity or
        # reduceOnly; positionSide is still required in hedge mode.
        close_attrs = {"closePosition": "true"}
        if hedge_mode:
            close_attrs["positionSide"] = position_side

        # Binance migrated USDT-M conditional orders (STOP_MARKET /
        # TAKE_PROFIT_MARKET / etc.) to the Algo service on 2025-12-09. Posting
        # them to /fapi/v1/order now returns -4120 "Order type not supported
        # for this endpoint." Use /fapi/v1/algoOrder with algoType=CONDITIONAL,
        # triggerPrice (not stopPrice), and clientAlgoId (not newClientOrderId).
        stop_id: str = ""
        take_profit_id: str = ""
        try:
            stop = await self._signed("POST", "/fapi/v1/algoOrder", {
                "algoType": "CONDITIONAL",
                "symbol": plan.symbol,
                "side": close_side,
                "type": "STOP_MARKET",
                "triggerPrice": stop_price,
                "workingType": "MARK_PRICE",
                "clientAlgoId": _client_order_id(plan.signal_id, "stop"),
                **close_attrs,
            })
            stop_id = str(stop.get("algoId") or "")
            take_profit = await self._signed("POST", "/fapi/v1/algoOrder", {
                "algoType": "CONDITIONAL",
                "symbol": plan.symbol,
                "side": close_side,
                "type": "TAKE_PROFIT_MARKET",
                "triggerPrice": take_profit_price,
                "workingType": "MARK_PRICE",
                "clientAlgoId": _client_order_id(plan.signal_id, "tp"),
                **close_attrs,
            })
            take_profit_id = str(take_profit.get("algoId") or "")
        except Exception as exc:
            # Surface the raw Binance reason in the journal *before* panic_close
            # fires — otherwise the error becomes a footnote inside an
            # ExecutionResult that may or may not survive the audit-row write.
            code = getattr(exc, "code", None)
            log.warning("SL/TP attach failed for %s signal %s: code=%s msg=%s",
                        plan.symbol, plan.signal_id, code, exc)
            panic = await self._panic_close(plan, qty_text, stop_id, hedge_mode=hedge_mode)
            panic_price = panic.avg_price if panic and panic.avg_price else None
            panic_qty = panic.executed_qty if panic and panic.executed_qty else None
            return ExecutionResult(
                mode="live",
                status="protect_failed",
                entry_price=avg_price,
                quantity=executed_qty,
                exchange_order_id=order_id,
                stop_order_id=stop_id,
                take_profit_order_id="",
                error=f"sl/tp submission failed and position was force-closed: {exc}",
                panic_exit_price=panic_price,
                panic_exit_qty=panic_qty,
            )

        return ExecutionResult(
            mode="live",
            status="open",
            entry_price=avg_price,
            quantity=executed_qty,
            exchange_order_id=order_id,
            stop_order_id=stop_id,
            take_profit_order_id=take_profit_id,
        )

    async def get_order(self, symbol: str, order_id: str) -> OrderStatus:
        data = await self._signed("GET", "/fapi/v1/order", {
            "symbol": symbol,
            "orderId": order_id,
        })
        return OrderStatus(
            order_id=str(data.get("orderId") or order_id),
            status=str(data.get("status") or "UNKNOWN"),
            executed_qty=float(data.get("executedQty") or 0),
            avg_price=float(data.get("avgPrice") or 0),
        )

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        try:
            await self._signed("DELETE", "/fapi/v1/order", {
                "symbol": symbol,
                "orderId": order_id,
            })
        except ExchangeError as exc:
            # -2011 = unknown order (already cancelled / filled). Treat as no-op.
            if exc.code != -2011:
                raise

    async def get_algo_order(self, symbol: str, algo_id: str) -> AlgoOrderStatus:
        # symbol is not required by /fapi/v1/algoOrder but we accept it for
        # symmetry with get_order; the caller passes it from LiveTradeRow.
        data = await self._signed("GET", "/fapi/v1/algoOrder", {"algoId": algo_id})
        return AlgoOrderStatus(
            algo_id=str(data.get("algoId") or algo_id),
            algo_status=str(data.get("algoStatus") or "UNKNOWN"),
            actual_order_id=str(data.get("actualOrderId") or ""),
            actual_price=float(data.get("actualPrice") or 0),
            quantity=float(data.get("quantity") or 0),
        )

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> None:
        try:
            await self._signed("DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id})
        except ExchangeError as exc:
            # Algo equivalents of "already gone": -2011 unknown, -4046 no need
            # to cancel. Be permissive — the caller is reconciling, not the
            # source of truth.
            if exc.code not in (-2011, -4046):
                raise

    async def close_market(self, symbol: str, side: str, quantity: str,
                           client_order_id: str | None = None,
                           position_side: str | None = None,
                           reduce_only: bool = True) -> OrderStatus:
        params = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": quantity,
            "newOrderRespType": "RESULT",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        if position_side:
            params["positionSide"] = position_side
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        data = await self._signed("POST", "/fapi/v1/order", params)
        return OrderStatus(
            order_id=str(data.get("orderId") or ""),
            status=str(data.get("status") or "UNKNOWN"),
            executed_qty=float(data.get("executedQty") or 0),
            avg_price=float(data.get("avgPrice") or 0),
        )

    async def _panic_close(self, plan: TradePlan, qty_text: str, stop_id: str,
                           *, hedge_mode: bool = False) -> OrderStatus | None:
        if stop_id:
            try:
                # stop_id is an algoId now (SL submission went through
                # /fapi/v1/algoOrder), so it must be canceled via the algo
                # endpoint. Calling the legacy cancel returns -4120.
                await self.cancel_algo_order(plan.symbol, stop_id)
            except Exception as exc:
                log.error("Panic close: failed to cancel stop %s for %s: %s",
                          stop_id, plan.symbol, exc)
        try:
            return await self.close_market(
                plan.symbol, _close_side(plan.side), qty_text,
                client_order_id=_client_order_id(plan.signal_id, "panic"),
                position_side=_hedge_position_side(plan.side) if hedge_mode else None,
                reduce_only=not hedge_mode,
            )
        except Exception as exc:
            log.exception("Panic close FAILED for %s — position may be naked", plan.symbol)
            raise ExchangeError(f"panic close failed: {exc}")

    async def _change_margin_type(self, symbol: str, margin_type: str) -> None:
        try:
            await self._signed("POST", "/fapi/v1/marginType", {
                "symbol": symbol,
                "marginType": margin_type,
            })
        except ExchangeError as exc:
            if exc.code != -4046:  # No need to change margin type.
                raise

    async def _position_mode_is_hedge(self) -> bool:
        if self._hedge_mode is None:
            data = await self._signed("GET", "/fapi/v1/positionSide/dual", {})
            self._hedge_mode = data.get("dualSidePosition") is True
        return self._hedge_mode

    async def _symbol_filters(self, symbol: str) -> dict[str, Decimal]:
        if symbol in self._filters:
            return self._filters[symbol]
        data = await self._public("GET", "/fapi/v1/exchangeInfo", {})
        for item in data.get("symbols", []):
            if item.get("symbol") != symbol:
                continue
            filters = {f.get("filterType"): f for f in item.get("filters", [])}
            lot = filters.get("LOT_SIZE", {})
            price = filters.get("PRICE_FILTER", {})
            result = {
                "step_size": Decimal(str(lot.get("stepSize", "1"))),
                "tick_size": Decimal(str(price.get("tickSize", "0.00000001"))),
            }
            self._filters[symbol] = result
            return result
        raise ExchangeError(f"Symbol filters not found for {symbol}")

    async def _public(self, method: str, path: str, params: dict) -> dict:
        async with httpx.AsyncClient(base_url=self._base_url, timeout=10) as client:
            resp = await client.request(method, path, params=params)
        return _decode_response(resp)

    async def _signed(self, method: str, path: str, params: dict) -> dict:
        # Sign the exact query string we send. Don't re-pass through dict→urlencode
        # twice — that's how subtle encoding mismatches turn into -1022 signature errors.
        payload = {**params, "timestamp": int(time.time() * 1000), "recvWindow": 5000}
        query = urlencode(payload)
        signature = hmac.new(self._api_secret, query.encode("utf-8"), sha256).hexdigest()
        full_url = f"{path}?{query}&signature={signature}"
        headers = {"X-MBX-APIKEY": self._api_key}
        async with httpx.AsyncClient(base_url=self._base_url, timeout=10, headers=headers) as client:
            resp = await client.request(method, full_url)
        return _decode_response(resp)


def _decode_response(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise ExchangeError(f"Exchange returned non-JSON response: {resp.text[:160]}") from exc
    if resp.status_code >= 400:
        raise ExchangeError(str(data.get("msg") or data), data.get("code"))
    return data


def _round_down(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _format_decimal(value: Decimal) -> str:
    return format(value.normalize(), "f")


def close_side(entry_side: str) -> str:
    """Reduce-only side that flattens a position opened with `entry_side`."""
    if entry_side == "BUY":
        return "SELL"
    if entry_side == "SELL":
        return "BUY"
    raise ExchangeError(f"Unsupported entry side: {entry_side}")


def hedge_position_side(entry_side: str) -> str:
    """Hedge-mode positionSide (LONG/SHORT) corresponding to entry_side."""
    if entry_side == "BUY":
        return "LONG"
    if entry_side == "SELL":
        return "SHORT"
    raise ExchangeError(f"Unsupported entry side: {entry_side}")


# Backwards-compatible aliases. Older code in this file references the
# leading-underscore names; new callers should import the public form.
_close_side = close_side
_hedge_position_side = hedge_position_side
