from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from auto_trader.exchange import (
    BinanceFuturesExecutor,
    ExchangeError,
    InsufficientMarginError,
)
from auto_trader.main import (
    AutoTraderService,
    _is_margin_insufficient_error,
    _live_execution_error_status,
)
from auto_trader.risk import AutoTraderConfig, SignalSnapshot, TradePlan


class FakePreflightExecutor(BinanceFuturesExecutor):
    """Stubs the two signed endpoints the pre-flight uses.

    Sub-classing BinanceFuturesExecutor (rather than ducktyping) keeps the
    isinstance() check in _process_signal honest — the pre-flight wrapper
    must not bypass paper executors.
    """
    def __init__(self, *, available: float):
        super().__init__(api_key="k", api_secret="s", base_url="https://example.test")
        self._available = float(available)
        self.calls: list[tuple[str, str, dict]] = []

    async def _signed(self, method: str, path: str, params: dict):
        self.calls.append((method, path, dict(params)))
        if path == "/fapi/v2/account":
            return {"availableBalance": str(self._available)}
        raise AssertionError(f"unexpected signed call: {method} {path}")


def _cfg(**overrides) -> AutoTraderConfig:
    data = {
        "enabled": True,
        "dry_run": False,
        "position_margin_usdt": 20,
        "leverage": 3,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "max_open_trades": 5,
        "margin_buffer_pct": 1.2,
        "insufficient_margin_pause_threshold": 3,
        "insufficient_margin_pause_minutes": 60,
    }
    data.update(overrides)
    return AutoTraderConfig.from_mapping(data)


def _plan() -> TradePlan:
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


def _snapshot(signal_id: int = 42, symbol: str = "NILUSDT") -> SignalSnapshot:
    return SignalSnapshot(
        signal_id=signal_id,
        symbol=symbol,
        transition="watching->candidate",
        signal_type="opportunity",
        status="candidate",
        signal_ts=datetime.now(timezone.utc),
        entry_price=0.05,
        latest_price=0.05,
        opportunity=72.0,
        short_build_risk=10.0,
        control_risk=20.0,
        position_safety=80.0,
        slippage_buy_100k=0.5,
        slippage_sell_100k=0.5,
        has_active_risk_alert=False,
        symbol_cooldown_active=False,
        symbol_open_trade_active=False,
        open_trade_count=0,
        daily_realized_pnl=0.0,
        weekly_realized_pnl=0.0,
        consecutive_losses=0,
        latest_bar_lag_minutes=1.0,
    )


@pytest.mark.asyncio
async def test_preflight_passes_when_balance_covers_buffer():
    # 20 margin * 1.2 buffer = 24 required; 25 available is plenty.
    executor = FakePreflightExecutor(available=25.0)
    await executor.preflight_open(_plan(), _cfg())


@pytest.mark.asyncio
async def test_preflight_raises_insufficient_margin_when_short():
    # 20 margin * 1.2 buffer = 24 required; 19 available falls short.
    executor = FakePreflightExecutor(available=19.0)
    with pytest.raises(InsufficientMarginError) as exc_info:
        await executor.preflight_open(_plan(), _cfg())
    assert exc_info.value.available == 19.0
    assert exc_info.value.required == pytest.approx(24.0)
    # InsufficientMarginError must remain an ExchangeError subclass so the
    # existing `_live_execution_error_status` fallback would still classify
    # it as a non-fatal — but with a dedicated branch upstream it never
    # reaches that fallback.
    from auto_trader.exchange import ExchangeError
    assert isinstance(exc_info.value, ExchangeError)


@pytest.mark.asyncio
async def test_preflight_disabled_when_buffer_is_zero():
    """margin_buffer_pct=0 keeps legacy behavior: no balance call, no
    rejection. Useful for testnet or paper-like dry runs that still flow
    through the live executor."""
    executor = FakePreflightExecutor(available=0.0)
    await executor.preflight_open(_plan(), _cfg(margin_buffer_pct=0.0))
    assert executor.calls == []


@pytest.mark.asyncio
async def test_handle_insufficient_margin_writes_rejection_row(monkeypatch):
    """The service's recovery path must record a clean `rejected` row with
    `insufficient_margin` reason. No `entry_unknown` ghost — that was the
    132-orphans bug from 2026-05-14."""
    svc = AutoTraderService.__new__(AutoTraderService)
    svc._consecutive_insufficient_margin = 0
    svc._paused_until = None

    recorded: list[dict] = []
    emitted: list[dict] = []

    async def fake_record_rejection(pool, *, signal, reasons, dry_run, schema):
        recorded.append({"signal_id": signal.signal_id, "symbol": signal.symbol,
                         "reasons": list(reasons), "dry_run": dry_run})

    async def fake_emit(self, pool, *, cfg, event, trade_id, signal_id, symbol, status):
        emitted.append({"event": event, "status": status,
                        "symbol": symbol, "signal_id": signal_id})

    async def fake_write_alert(*args, **kwargs):
        pass

    monkeypatch.setattr("auto_trader.main.record_rejection", fake_record_rejection)
    monkeypatch.setattr(AutoTraderService, "_emit_auto_trade", fake_emit)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    cfg = _cfg()
    exc = InsufficientMarginError(available=10.0, required=24.0)
    await svc._handle_insufficient_margin(
        pool=None, cfg=cfg, snapshot=_snapshot(), exc=exc, schema="default",
    )

    assert len(recorded) == 1
    assert recorded[0]["dry_run"] is False
    assert recorded[0]["reasons"] == [
        "insufficient_margin:avail=10.00/need=24.00",
    ]
    assert emitted == [{
        "event": "reject", "status": "rejected",
        "symbol": "NILUSDT", "signal_id": 42,
    }]
    assert svc._consecutive_insufficient_margin == 1
    assert svc._paused_until is None  # one miss < threshold(3)


@pytest.mark.asyncio
async def test_consecutive_misses_trip_pause(monkeypatch):
    """Three misses in a row must set _paused_until and write an ERROR
    alert. Subsequent signals stop dead at _margin_paused_now() before any
    exchange call."""
    svc = AutoTraderService.__new__(AutoTraderService)
    svc._consecutive_insufficient_margin = 0
    svc._paused_until = None

    alerts: list[tuple] = []

    async def fake_record_rejection(pool, *, signal, reasons, dry_run, schema):
        pass

    async def fake_emit(self, pool, *, cfg, event, trade_id, signal_id, symbol, status):
        pass

    async def fake_write_alert(pool, source, level, msg, schema):
        alerts.append((source, level, msg))

    monkeypatch.setattr("auto_trader.main.record_rejection", fake_record_rejection)
    monkeypatch.setattr(AutoTraderService, "_emit_auto_trade", fake_emit)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    cfg = _cfg()
    for i in range(3):
        await svc._handle_insufficient_margin(
            pool=None, cfg=cfg,
            snapshot=_snapshot(signal_id=100 + i),
            exc=InsufficientMarginError(available=1.0, required=24.0),
            schema="default",
        )

    assert svc._consecutive_insufficient_margin == 3
    assert svc._paused_until is not None
    assert svc._paused_until > datetime.now(timezone.utc) + timedelta(minutes=55)
    assert svc._paused_until < datetime.now(timezone.utc) + timedelta(minutes=65)
    assert len(alerts) == 1
    assert alerts[0][0] == "auto_trader"
    assert alerts[0][1] == "error"
    assert "paused for 60 min" in alerts[0][2]
    assert svc._margin_paused_now() is True


@pytest.mark.asyncio
async def test_paused_window_expires_and_resets_counter():
    svc = AutoTraderService.__new__(AutoTraderService)
    svc._consecutive_insufficient_margin = 5
    # Paused in the past = already expired.
    svc._paused_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert svc._margin_paused_now() is False
    assert svc._paused_until is None
    assert svc._consecutive_insufficient_margin == 0


@pytest.mark.asyncio
async def test_pause_threshold_zero_disables_breaker(monkeypatch):
    svc = AutoTraderService.__new__(AutoTraderService)
    svc._consecutive_insufficient_margin = 0
    svc._paused_until = None

    monkeypatch.setattr("auto_trader.main.record_rejection",
                        lambda *a, **kw: _noop_coro())
    monkeypatch.setattr(AutoTraderService, "_emit_auto_trade",
                        lambda self, *a, **kw: _noop_coro())
    alerts: list = []
    async def fake_write_alert(*args, **kwargs):
        alerts.append(args)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    cfg = _cfg(insufficient_margin_pause_threshold=0)
    for _ in range(5):
        await svc._handle_insufficient_margin(
            pool=None, cfg=cfg, snapshot=_snapshot(),
            exc=InsufficientMarginError(available=0.0, required=24.0),
            schema="default",
        )
    assert svc._paused_until is None
    assert alerts == []


async def _noop_coro():
    return None


# ---------------------------------------------------------------------------
# Codex review fix-ups (2026-05-16):
# - exposure abs-sum so hedge mode never looks flat
# - -2019 race after preflight gets entry_failed + breaker arm
# ---------------------------------------------------------------------------


class FakePositionRiskExecutor(BinanceFuturesExecutor):
    """Stubs /fapi/v2/positionRisk to exercise the exposure semantics
    in hedge mode (LONG row + SHORT row of equal magnitude)."""
    def __init__(self, rows: list[dict]):
        super().__init__(api_key="k", api_secret="s", base_url="https://example.test")
        self._rows = rows

    async def _signed(self, method: str, path: str, params: dict):
        if path == "/fapi/v2/positionRisk":
            return list(self._rows)
        raise AssertionError(f"unexpected: {method} {path}")


@pytest.mark.asyncio
async def test_get_symbol_exposure_uses_abs_sum():
    """Hedge LONG=+1200 + SHORT=-1200 must report exposure 2400, not 0."""
    executor = FakePositionRiskExecutor([
        {"symbol": "NILUSDT", "positionSide": "LONG", "positionAmt": "1200"},
        {"symbol": "NILUSDT", "positionSide": "SHORT", "positionAmt": "-1200"},
    ])
    exposure = await executor.get_symbol_exposure("NILUSDT")
    assert exposure == pytest.approx(2400.0)


@pytest.mark.asyncio
async def test_get_symbol_exposure_returns_zero_for_flat_account():
    executor = FakePositionRiskExecutor([
        {"symbol": "NILUSDT", "positionSide": "BOTH", "positionAmt": "0"},
    ])
    assert await executor.get_symbol_exposure("NILUSDT") == 0.0


def test_live_execution_error_status_maps_minus_2019_to_entry_failed():
    """Codex P2: -2019 from MARKET (preflight passed but balance shifted)
    must produce entry_failed, not entry_unknown. Otherwise the symbol_open
    lock stays on a row where no fill happened."""
    exc = ExchangeError("Margin is insufficient.", code=-2019)
    status, error = _live_execution_error_status(exc)
    assert status == "entry_failed"
    assert "-2019" in error


def test_live_execution_error_status_unknown_for_other_exchange_errors():
    exc = ExchangeError("Unknown order sent.", code=-2013)
    status, _ = _live_execution_error_status(exc)
    assert status == "entry_unknown"


def test_is_margin_insufficient_recognizes_both_paths():
    assert _is_margin_insufficient_error(InsufficientMarginError(1.0, 24.0))
    assert _is_margin_insufficient_error(ExchangeError("x", code=-2019))
    assert not _is_margin_insufficient_error(ExchangeError("x", code=-2013))
    assert not _is_margin_insufficient_error(RuntimeError("boom"))


@pytest.mark.asyncio
async def test_minus_2019_race_arms_breaker(monkeypatch):
    """Codex P2 end-to-end: a sequence of -2019 races at MARKET (with
    preflight passing each time because balance keeps shifting under us)
    must trip the same pause as a sequence of preflight rejections."""
    svc = AutoTraderService.__new__(AutoTraderService)
    svc._consecutive_insufficient_margin = 0
    svc._paused_until = None

    alerts: list[tuple] = []

    async def fake_write_alert(pool, source, level, msg, schema):
        alerts.append((source, level, msg))

    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    cfg = _cfg()
    for _ in range(3):
        await svc._record_margin_miss(
            pool=None, cfg=cfg, schema="default",
            detail="-2019 at MARKET for NILUSDT signal 99",
        )

    assert svc._consecutive_insufficient_margin == 3
    assert svc._paused_until is not None
    assert svc._paused_until > datetime.now(timezone.utc) + timedelta(minutes=55)
    assert len(alerts) == 1
    assert alerts[0][1] == "error"
    assert "-2019 at MARKET" in alerts[0][2]
