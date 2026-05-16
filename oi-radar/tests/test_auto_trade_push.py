"""End-to-end tests for the auto-trade push channel.

The auto trader and telegram bot communicate only via the auto_trade_emit NOTIFY
channel + analytics.auto_trades. These tests pin both ends of that contract:

- auto_trader emits the right payload for open / reject / close, only in live mode
- telegram_bot dispatches auto_trade_emit, fetches the row, and pushes once
"""
from __future__ import annotations

import json

import pytest

from auto_trader.main import AutoTraderService
from auto_trader.risk import AutoTraderConfig
from telegram_bot.main import TelegramService


def _live_cfg(**overrides) -> AutoTraderConfig:
    data = {
        "enabled": True,
        "dry_run": False,
        "leverage": 3,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
    }
    data.update(overrides)
    return AutoTraderConfig.from_mapping(data)


@pytest.mark.asyncio
async def test_emit_helper_skips_dry_run(monkeypatch):
    emits: list[tuple[str, dict]] = []

    async def fake_notify(pool, channel, payload):
        emits.append((channel, payload))

    monkeypatch.setattr("auto_trader.main.send_notify", fake_notify)

    svc = AutoTraderService.__new__(AutoTraderService)
    cfg = _live_cfg(dry_run=True)
    await svc._emit_auto_trade(
        pool=None, cfg=cfg, event="open",
        trade_id=1, signal_id=42, symbol="NILUSDT", status="open",
    )
    assert emits == []


@pytest.mark.asyncio
async def test_emit_helper_fires_for_live(monkeypatch):
    emits: list[tuple[str, dict]] = []

    async def fake_notify(pool, channel, payload):
        emits.append((channel, payload))

    monkeypatch.setattr("auto_trader.main.send_notify", fake_notify)

    svc = AutoTraderService.__new__(AutoTraderService)
    cfg = _live_cfg(dry_run=False)
    await svc._emit_auto_trade(
        pool=None, cfg=cfg, event="open",
        trade_id=7, signal_id=42, symbol="NILUSDT", status="open",
    )
    assert emits == [("auto_trade_emit", {
        "event": "open",
        "trade_id": 7,
        "signal_id": 42,
        "symbol": "NILUSDT",
        "mode": "live",
        "status": "open",
    })]


@pytest.mark.asyncio
async def test_emit_helper_swallows_notify_errors(monkeypatch):
    async def boom(pool, channel, payload):
        raise RuntimeError("db gone")

    monkeypatch.setattr("auto_trader.main.send_notify", boom)

    svc = AutoTraderService.__new__(AutoTraderService)
    # Must not raise — push is best-effort, audit row is the source of truth.
    await svc._emit_auto_trade(
        pool=None, cfg=_live_cfg(dry_run=False), event="open",
        trade_id=1, signal_id=42, symbol="NILUSDT", status="open",
    )


# ---------- Telegram dispatcher ----------


class FakeBot:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text))


class FakePool:
    def __init__(self, fetchrow_result=None, fetchval_result=False):
        self.executed: list[tuple[str, tuple]] = []
        self.fetchrow_calls: list[tuple[str, tuple]] = []
        self.fetchval_calls: list[tuple[str, tuple]] = []
        self._fetchrow_result = fetchrow_result
        self._fetchval_result = fetchval_result

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "INSERT 0 1"

    async def fetchrow(self, query, *args):
        self.fetchrow_calls.append((query, args))
        return self._fetchrow_result

    async def fetchval(self, query, *args):
        self.fetchval_calls.append((query, args))
        return self._fetchval_result


class FakeCfg:
    def get(self):
        return {
            "db": {"schema": "default"},
            "telegram": {
                "min_interval_seconds": 0,
                "max_per_hour": 20,
                "mute_retired": True,
                "min_candidate_opportunity": 70,
                "candidate_max_short_build_risk": 60,
                "candidate_max_control_risk": 60,
                "min_short_risk": 60,
                "min_control_risk": 60,
            },
            "auto_trader": {
                "enabled": True,
                "dry_run": False,
            },
        }


def _service() -> TelegramService:
    svc = TelegramService(FakeCfg())
    svc._chat_id = "12345"
    return svc


@pytest.mark.asyncio
async def test_dispatcher_skips_non_live_payloads():
    svc = _service()
    bot = FakeBot()
    pool = FakePool()
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "open", "trade_id": 1, "signal_id": 42,
        "symbol": "NILUSDT", "mode": "dry_run", "status": "paper_open",
    }))
    assert bot.messages == []
    assert pool.fetchrow_calls == []


@pytest.mark.asyncio
async def test_dispatcher_pushes_open_event_with_audit():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result={
        "entry_price": 0.05,
        "quantity": 1200.0,
        "notional_usdt": 60.0,
        "margin_usdt": 20.0,
        "leverage": 3,
        "stop_loss_price": 0.048,
        "take_profit_price": 0.053,
        "max_loss_usdt": 2.4,
        "target_profit_usdt": 3.6,
        "opportunity": 72.0,
        "short_build_risk": 19.0,
        "control_risk": 18.0,
        "labels": json.dumps(["OI Build", "Volume Spike"]),
    })
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "open", "trade_id": 7, "signal_id": 42,
        "symbol": "NILUSDT", "mode": "live", "status": "open",
    }))
    assert len(bot.messages) == 1
    _, text = bot.messages[0]
    assert "已开仓" in text
    assert "NILUSDT" in text
    assert "信号依据" in text
    assert "机会" in text
    assert "72.0" in text
    assert "保证金" in text
    assert "20.00 U" in text
    # Audit row landed with the right event_type
    assert pool.executed
    insert_query, insert_args = pool.executed[0]
    assert "analytics.telegram_pushes" in insert_query
    assert insert_args[2] == "auto_trade_open"


@pytest.mark.asyncio
async def test_dispatcher_pushes_open_event_with_short_direction():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result={
        "side": "SELL",
        "entry_price": 0.05,
        "quantity": 1200.0,
        "notional_usdt": 60.0,
        "margin_usdt": 20.0,
        "leverage": 3,
        "stop_loss_price": 0.052,
        "take_profit_price": 0.047,
        "max_loss_usdt": 2.4,
        "target_profit_usdt": 3.6,
        "opportunity": 22.0,
        "short_build_risk": 73.0,
        "control_risk": 19.0,
        "labels": json.dumps(["Hidden Short"]),
    })
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "open", "trade_id": 8, "signal_id": 43,
        "symbol": "NILUSDT", "mode": "live", "status": "open",
    }))
    _, text = bot.messages[0]
    assert "做空" in text


@pytest.mark.asyncio
async def test_dispatcher_pushes_close_with_pnl():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result={
        "status": "tp_hit",
        "entry_price": 0.05,
        "exit_price": 0.053,
        "realized_pnl_usdt": 3.6,
        "margin_usdt": 20.0,
        "notional_usdt": 60.0,
        "leverage": 3,
        "error": None,
    })
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "close", "trade_id": 7, "signal_id": 42,
        "symbol": "NILUSDT", "mode": "live", "status": "tp_hit",
    }))
    assert len(bot.messages) == 1
    _, text = bot.messages[0]
    assert text.startswith("🟢 止盈 NILUSDT +3.60U (+18.0%) 做多")
    assert pool.executed[0][1][2] == "auto_trade_close"


@pytest.mark.asyncio
async def test_dispatcher_pushes_close_with_short_direction():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result={
        "side": "SELL",
        "status": "tp_hit",
        "entry_price": 0.05,
        "exit_price": 0.047,
        "realized_pnl_usdt": 3.6,
        "margin_usdt": 20.0,
        "notional_usdt": 60.0,
        "leverage": 3,
        "error": None,
    })
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "close", "trade_id": 8, "signal_id": 43,
        "symbol": "NILUSDT", "mode": "live", "status": "tp_hit",
    }))
    _, text = bot.messages[0]
    assert "做空" in text


@pytest.mark.asyncio
async def test_dispatcher_skips_reject_without_telegram_noise():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result={
        "signal_id": 42,
        "symbol": "NILUSDT",
        "reject_reasons": json.dumps([
            "control_risk_too_high",
            "buy_slippage_too_high",
        ]),
    })
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "reject", "trade_id": None, "signal_id": 42,
        "symbol": "NILUSDT", "mode": "live", "status": "rejected",
    }))
    assert bot.messages == []
    assert pool.executed == []
    assert pool.fetchrow_calls == []


@pytest.mark.asyncio
async def test_dispatcher_swallows_missing_audit_row():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result=None)
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "close", "trade_id": 999, "signal_id": 42,
        "symbol": "NILUSDT", "mode": "live", "status": "tp_hit",
    }))
    assert bot.messages == []
    assert pool.executed == []


@pytest.mark.asyncio
async def test_dispatcher_throttle_dedupes_repeated_open():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result={
        "entry_price": 0.05, "quantity": 1.0, "notional_usdt": 1.0,
        "margin_usdt": 1.0, "leverage": 1, "stop_loss_price": 0.048,
        "take_profit_price": 0.053, "max_loss_usdt": 0.1,
        "target_profit_usdt": 0.1,
    })
    payload = json.dumps({
        "event": "open", "trade_id": 7, "signal_id": 42,
        "symbol": "NILUSDT", "mode": "live", "status": "open",
    })
    await svc._process_auto_trade(pool, bot, payload)
    await svc._process_auto_trade(pool, bot, payload)
    # Same trade_id throttled to a single push.
    assert len(bot.messages) == 1


@pytest.mark.asyncio
async def test_dispatcher_db_dedupe_skips_repeated_signal_event():
    svc = _service()
    bot = FakeBot()
    pool = FakePool(fetchrow_result={
        "entry_price": 0.05, "quantity": 1.0, "notional_usdt": 1.0,
        "margin_usdt": 1.0, "leverage": 1, "stop_loss_price": 0.048,
        "take_profit_price": 0.053, "max_loss_usdt": 0.1,
        "target_profit_usdt": 0.1,
    }, fetchval_result=True)
    await svc._process_auto_trade(pool, bot, json.dumps({
        "event": "open", "trade_id": 7, "signal_id": 42,
        "symbol": "NILUSDT", "mode": "live", "status": "open",
    }))
    assert bot.messages == []
    assert pool.fetchrow_calls == []
    assert pool.executed == []
