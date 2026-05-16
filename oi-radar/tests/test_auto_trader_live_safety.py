from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from auto_trader.exchange import ExchangeError
from auto_trader.main import AutoTraderService
from auto_trader.risk import SignalSnapshot
from auto_trader.store import fetch_signal_snapshot


class FakeConfigLoader:
    def __init__(self, raw: dict):
        self._raw = raw

    def get(self):
        return self._raw


class FakePool:
    pass


def _raw_cfg() -> dict:
    return {
        "db": {"schema": "default"},
        "auto_trader": {
            "enabled": True,
            "dry_run": False,
            "position_margin_usdt": 20,
            "leverage": 3,
            "max_open_trades": 5,
            "min_opportunity": 70,
            "max_control_risk": 55,
            "max_short_build_risk": 50,
            "min_position_safety": 60,
            "max_slippage_buy_pct": 3.0,
            "max_entry_chase_pct": 0.5,
        },
    }


def _snapshot() -> SignalSnapshot:
    return SignalSnapshot(
        signal_id=42,
        symbol="NILUSDT",
        transition="watching->candidate",
        signal_type="opportunity",
        status="candidate",
        signal_ts=datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc),
        entry_price=0.05,
        latest_price=0.05,
        opportunity=76.0,
        short_build_risk=38.0,
        control_risk=31.0,
        position_safety=68.0,
        slippage_buy_100k=1.2,
        slippage_sell_100k=1.2,
        has_active_risk_alert=False,
        symbol_cooldown_active=False,
        symbol_open_trade_active=False,
        open_trade_count=0,
        daily_realized_pnl=0.0,
        weekly_realized_pnl=0.0,
        consecutive_losses=0,
        latest_bar_lag_minutes=5.0,
    )


async def _noop(*args, **kwargs):
    return None


@pytest.mark.asyncio
async def test_live_execution_exception_marks_entry_unknown(monkeypatch):
    class FailingExecutor:
        async def open_trade(self, plan, cfg):
            raise TimeoutError("exchange timeout")

    updates: list[dict] = []

    async def fake_snapshot(*args, **kwargs):
        return _snapshot()

    async def fake_pending(*args, **kwargs):
        return 77

    async def fake_update(pool, *, trade_id, status, error, schema):
        updates.append({"trade_id": trade_id, "status": status, "error": error})

    monkeypatch.setattr("auto_trader.main.fetch_signal_snapshot", fake_snapshot)
    monkeypatch.setattr("auto_trader.main.record_pending_trade", fake_pending)
    monkeypatch.setattr("auto_trader.main.update_trade_status", fake_update)
    monkeypatch.setattr("auto_trader.main.write_alert", _noop)
    monkeypatch.setattr(AutoTraderService, "_executor",
                        lambda self, raw, cfg: FailingExecutor())

    svc = AutoTraderService(FakeConfigLoader(_raw_cfg()))
    payload = json.dumps({
        "transition": "watching->candidate",
        "symbol": "NILUSDT",
        "signal_id": 42,
    })
    await svc._process_signal(FakePool(), payload)

    assert updates == [{
        "trade_id": 77,
        "status": "entry_unknown",
        "error": "live execution status unknown: exchange timeout",
    }]


@pytest.mark.asyncio
async def test_panic_close_failure_marks_panic_failed(monkeypatch):
    class PanicFailingExecutor:
        async def open_trade(self, plan, cfg):
            raise ExchangeError("panic close failed: simulated")

    updates: list[dict] = []

    async def fake_snapshot(*args, **kwargs):
        return _snapshot()

    async def fake_pending(*args, **kwargs):
        return 88

    async def fake_update(pool, *, trade_id, status, error, schema):
        updates.append({"trade_id": trade_id, "status": status, "error": error})

    monkeypatch.setattr("auto_trader.main.fetch_signal_snapshot", fake_snapshot)
    monkeypatch.setattr("auto_trader.main.record_pending_trade", fake_pending)
    monkeypatch.setattr("auto_trader.main.update_trade_status", fake_update)
    monkeypatch.setattr("auto_trader.main.write_alert", _noop)
    monkeypatch.setattr(AutoTraderService, "_executor",
                        lambda self, raw, cfg: PanicFailingExecutor())

    svc = AutoTraderService(FakeConfigLoader(_raw_cfg()))
    payload = json.dumps({
        "transition": "watching->candidate",
        "symbol": "NILUSDT",
        "signal_id": 42,
    })
    await svc._process_signal(FakePool(), payload)

    assert updates == [{
        "trade_id": 88,
        "status": "panic_failed",
        "error": "live panic close failed; manual reconciliation required: panic close failed: simulated",
    }]


@pytest.mark.asyncio
async def test_live_unknown_statuses_count_as_open_risk():
    class SnapshotPool:
        def __init__(self):
            self.fetchval_queries: list[str] = []

        async def fetchrow(self, query, *args):
            return {
                "signal_id": 42,
                "symbol": "NILUSDT",
                "signal_type": "opportunity",
                "status": "candidate",
                "first_seen_at": datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc),
                "entry_price": 0.05,
                "opportunity": 76.0,
                "short_build_risk": 38.0,
                "control_risk": 31.0,
                "position_safety": 68.0,
                "latest_price": 0.05,
                "slippage_buy_100k": 1.2,
                "slippage_sell_100k": 1.2,
                "latest_ts": datetime.now(timezone.utc),
                "avg_bar_range_pct_1h": 1.4,
            }

        async def fetchval(self, query, *args):
            self.fetchval_queries.append(query)
            if "SELECT count(*)" in query:
                return 0
            return False

        async def fetch(self, query, *args):
            return []

    pool = SnapshotPool()

    await fetch_signal_snapshot(
        pool,
        signal_id=42,
        symbol="NILUSDT",
        transition="watching->candidate",
        target_ts=None,
        cfg=type("Cfg", (), {
            "dry_run": False,
            "one_symbol_cooldown_hours": 24,
        })(),
    )

    open_count_query = next(q for q in pool.fetchval_queries if "SELECT count(*)" in q)
    assert "entry_unknown" in open_count_query
    assert "panic_failed" in open_count_query


@pytest.mark.asyncio
async def test_consecutive_loss_only_counts_strategy_exits():
    """protect_failed / entry_unknown / panic_failed are infrastructure
    artifacts (tiny fee losses from API failures), not strategy whiffs.
    They must not feed the consecutive_loss circuit breaker — otherwise a
    single bad afternoon at the exchange jams trading indefinitely."""
    captured_fetch_query: list[str] = []

    class PnlPool:
        async def fetchrow(self, query, *args):
            return {
                "signal_id": 42,
                "symbol": "NILUSDT",
                "signal_type": "opportunity",
                "status": "candidate",
                "first_seen_at": datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc),
                "entry_price": 0.05,
                "opportunity": 76.0,
                "short_build_risk": 38.0,
                "control_risk": 31.0,
                "position_safety": 68.0,
                "latest_price": 0.05,
                "slippage_buy_100k": 1.2,
                "slippage_sell_100k": 1.2,
                "latest_ts": datetime.now(timezone.utc),
                "avg_bar_range_pct_1h": 1.4,
            }

        async def fetchval(self, query, *args):
            return 0 if "count(*)" in query else False

        async def fetch(self, query, *args):
            captured_fetch_query.append(query)
            # Simulate a pool with several protect_failed losses and no real
            # strategy exits: the breaker must NOT trip.
            if "status IN ('sl_hit', 'tp_hit', 'time_exit')" in query:
                return []  # filter excludes the infra failures -> 0 streak
            return [{"realized_pnl_usdt": -0.03}] * 5

    snapshot = await fetch_signal_snapshot(
        PnlPool(),
        signal_id=42,
        symbol="NILUSDT",
        transition="watching->candidate",
        target_ts=None,
        cfg=type("Cfg", (), {
            "dry_run": False,
            "one_symbol_cooldown_hours": 24,
        })(),
    )

    assert snapshot.consecutive_losses == 0, (
        "infra-failure rows must not trip consecutive_loss"
    )
    # The query itself must carry the status filter — that's the contract.
    pnl_query = next(q for q in captured_fetch_query if "realized_pnl_usdt" in q
                     and "ORDER BY closed_at DESC" in q)
    assert "status IN ('sl_hit', 'tp_hit', 'time_exit')" in pnl_query
