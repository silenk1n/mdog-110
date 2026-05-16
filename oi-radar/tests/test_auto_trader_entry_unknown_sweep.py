from __future__ import annotations

import pytest

from auto_trader.exchange import ExchangeError
from auto_trader.main import AutoTraderService
from auto_trader.risk import AutoTraderConfig
from auto_trader.store import StaleEntryUnknown


class FakeSweepExecutor:
    """Captures positionRisk lookups so the sweep classifier can be
    exercised without hitting Binance. position_amts maps symbol ->
    *exposure* (sum of |positionAmt|); absent symbols return 0 (the
    empty-account case). Set raise_exc to a string to make the lookup
    raise ExchangeError, simulating a rate-limit / network blip."""

    def __init__(self, position_amts: dict[str, float] | None = None,
                 raise_exc: str | None = None):
        self.position_amts = position_amts or {}
        self.calls: list[str] = []
        self.raise_exc = raise_exc

    async def get_symbol_exposure(self, symbol: str) -> float:
        self.calls.append(symbol)
        if self.raise_exc:
            raise ExchangeError(self.raise_exc, code=-1003)
        return float(self.position_amts.get(symbol, 0.0))


def _cfg(**overrides) -> AutoTraderConfig:
    data = {
        "enabled": True,
        "dry_run": False,
        "entry_unknown_sweep_after_minutes": 5,
        "entry_unknown_expire_after_hours": 24,
    }
    data.update(overrides)
    return AutoTraderConfig.from_mapping(data)


def _row(*, trade_id=1, symbol="NILUSDT", side="BUY",
         age_seconds=600.0, error="orig") -> StaleEntryUnknown:
    return StaleEntryUnknown(
        trade_id=trade_id,
        symbol=symbol,
        side=side,
        signal_id=42,
        quantity=1200.0,
        error=error,
        age_seconds=age_seconds,
    )


@pytest.mark.asyncio
async def test_sweep_marks_no_fill_when_position_is_zero(monkeypatch):
    """Most common case from 2026-05-14: 'Margin is insufficient' raised
    before fill, so positionRisk shows 0. Row must become entry_failed
    (terminal, releases symbol_open guard, does NOT trigger cooldown)."""
    svc = AutoTraderService.__new__(AutoTraderService)
    executor = FakeSweepExecutor()  # no positions = zero everywhere

    updates: list[dict] = []

    async def fake_update_status(pool, *, trade_id, status, error, schema):
        updates.append({"trade_id": trade_id, "status": status, "error": error})

    alerts: list = []

    async def fake_write_alert(pool, source, level, msg, schema):
        alerts.append((level, msg))

    monkeypatch.setattr("auto_trader.main.update_trade_status", fake_update_status)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    await svc._sweep_entry_unknown_one(
        pool=None, executor=executor, row=_row(age_seconds=600),
        expire_seconds=24 * 3600, schema="default",
    )

    assert executor.calls == ["NILUSDT"]
    assert len(updates) == 1
    assert updates[0]["status"] == "entry_failed"
    assert "exposure=0" in updates[0]["error"]
    assert alerts == []  # no orphan = no alert


@pytest.mark.asyncio
async def test_sweep_flags_orphan_when_position_is_open(monkeypatch):
    """Rarer but more dangerous case: position is actually open on Binance
    but the audit row is stuck at entry_unknown. Must mark orphan_position
    AND raise an ERROR alert so a human flattens — we don't auto-recover
    because the SL/TP plan and qty may not match."""
    svc = AutoTraderService.__new__(AutoTraderService)
    executor = FakeSweepExecutor({"NILUSDT": 1200.0})

    updates: list[dict] = []
    alerts: list[tuple] = []

    async def fake_update_status(pool, *, trade_id, status, error, schema):
        updates.append({"trade_id": trade_id, "status": status, "error": error})

    async def fake_write_alert(pool, source, level, msg, schema):
        alerts.append((source, level, msg))

    monkeypatch.setattr("auto_trader.main.update_trade_status", fake_update_status)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    await svc._sweep_entry_unknown_one(
        pool=None, executor=executor, row=_row(),
        expire_seconds=24 * 3600, schema="default",
    )

    assert executor.calls == ["NILUSDT"]
    assert updates[0]["status"] == "orphan_position"
    assert "|positionAmt| total=1200" in updates[0]["error"]
    assert len(alerts) == 1
    assert alerts[0][1] == "error"
    assert "orphan position" in alerts[0][2]


@pytest.mark.asyncio
async def test_sweep_keeps_lock_when_position_risk_query_fails(monkeypatch):
    """Codex P1: positionRisk failure must NOT release the symbol_open
    lock. Row stays entry_unknown; sweep retries next cycle. This was
    the original bug — releasing the lock on stale rows could let the
    bot re-trade a symbol that still had a real position behind it."""
    svc = AutoTraderService.__new__(AutoTraderService)
    executor = FakeSweepExecutor(raise_exc="Too many requests; -1003")

    updates: list[dict] = []
    alerts: list = []

    async def fake_update_status(pool, *, trade_id, status, error, schema):
        updates.append({"trade_id": trade_id, "status": status, "error": error})

    async def fake_write_alert(pool, source, level, msg, schema):
        alerts.append((level, msg))

    monkeypatch.setattr("auto_trader.main.update_trade_status", fake_update_status)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    # Within the expire window — silent retry, no alert, no row change.
    await svc._sweep_entry_unknown_one(
        pool=None, executor=executor, row=_row(age_seconds=600),
        expire_seconds=24 * 3600, schema="default",
    )
    assert updates == []
    assert alerts == []


@pytest.mark.asyncio
async def test_sweep_alerts_when_old_row_cannot_be_classified(monkeypatch):
    """Same scenario but past expire window: write a sticky ERROR alert
    so a human knows the sweep is stuck. Row stays entry_unknown — the
    lock is preserved deliberately because we still don't know whether
    a position is open."""
    svc = AutoTraderService.__new__(AutoTraderService)
    executor = FakeSweepExecutor(raise_exc="rate limit")

    updates: list[dict] = []
    alerts: list[tuple] = []

    async def fake_update_status(pool, *, trade_id, status, error, schema):
        updates.append({"trade_id": trade_id, "status": status, "error": error})

    async def fake_write_alert(pool, source, level, msg, schema):
        alerts.append((source, level, msg))

    monkeypatch.setattr("auto_trader.main.update_trade_status", fake_update_status)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    await svc._sweep_entry_unknown_one(
        pool=None, executor=executor, row=_row(age_seconds=25 * 3600),
        expire_seconds=24 * 3600, schema="default",
    )
    assert updates == []  # lock preserved
    assert len(alerts) == 1
    assert alerts[0][1] == "error"
    assert "investigate by hand" in alerts[0][2]


@pytest.mark.asyncio
async def test_sweep_uses_abs_exposure_so_hedge_modes_do_not_cancel(monkeypatch):
    """Codex P1: in hedge mode a LONG row + SHORT row of equal magnitude
    can sum to 0. The abs-sum semantics in get_symbol_exposure must keep
    the exposure visible so the sweep marks orphan_position, not
    entry_failed. This test feeds the abs-sum directly via the fake
    executor; the executor itself has its own unit tests."""
    svc = AutoTraderService.__new__(AutoTraderService)
    # 1200 LONG + 1200 SHORT = 2400 total exposure (already abs-summed
    # by get_symbol_exposure in the real path).
    executor = FakeSweepExecutor({"NILUSDT": 2400.0})

    updates: list[dict] = []
    alerts: list[tuple] = []

    async def fake_update_status(pool, *, trade_id, status, error, schema):
        updates.append({"trade_id": trade_id, "status": status, "error": error})

    async def fake_write_alert(pool, source, level, msg, schema):
        alerts.append((source, level, msg))

    monkeypatch.setattr("auto_trader.main.update_trade_status", fake_update_status)
    monkeypatch.setattr("auto_trader.main.write_alert", fake_write_alert)

    await svc._sweep_entry_unknown_one(
        pool=None, executor=executor, row=_row(),
        expire_seconds=24 * 3600, schema="default",
    )
    assert updates[0]["status"] == "orphan_position"
    assert "2400" in updates[0]["error"]
    assert len(alerts) == 1


async def _noop():
    return None
