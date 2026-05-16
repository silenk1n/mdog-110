import json
import logging

import pytest

from telegram_bot.main import TelegramService, configure_logging


class FakeCfg:
    def __init__(self, mute_retired=True, auto_trader=None):
        self._mute_retired = mute_retired
        self._auto_trader = {
            "enabled": False,
            "dry_run": True,
        }
        if auto_trader:
            self._auto_trader.update(auto_trader)

    def get(self):
        return {
            "db": {"schema": "default"},
            "auto_trader": self._auto_trader,
            "telegram": {
                "min_interval_seconds": 0,
                "max_per_hour": 20,
                "mute_retired": self._mute_retired,
                "min_candidate_opportunity": 70,
                "candidate_max_short_build_risk": 60,
                "candidate_max_control_risk": 60,
                "min_short_risk": 60,
                "min_control_risk": 60,
            },
        }


class FakeBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))


class FakePool:
    def __init__(self, fetchrow_result=None):
        self.executed = []
        self.fetchrow_calls = []
        self._fetchrow_result = fetchrow_result

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "INSERT 0 1"

    async def fetchrow(self, query, *args):
        self.fetchrow_calls.append((query, args))
        return self._fetchrow_result


class SequencePool(FakePool):
    def __init__(self, rows):
        super().__init__()
        self._rows = list(rows)

    async def fetchrow(self, query, *args):
        self.fetchrow_calls.append((query, args))
        if self._rows:
            return self._rows.pop(0)
        return None


def candidate_row(**overrides):
    data = {
        "opportunity": 76.0,
        "short_build_risk": 35.0,
        "control_risk": 42.0,
        "labels": "[]",
        "close": 1.0,
        "cvd_delta": 1,
        "oi_change_15m_pct": 2.0,
        "oi_depth_ratio_1": 20.0,
        "bid_depth_1": 100000,
        "ask_depth_1": 100000,
        "slippage_sell_100k": 1.2,
        "close_15m": 0.99,
    }
    data.update(overrides)
    return data


def risk_row(**overrides):
    data = {
        "opportunity": 30.0,
        "short_build_risk": 75.0,
        "control_risk": 45.0,
        "explanation": "风险分触发阈值。",
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_system_alert_payload_is_sent_to_telegram():
    service = TelegramService(FakeCfg())
    service._chat_id = "12345"
    bot = FakeBot()

    await service._process_signal(
        None,
        bot,
        json.dumps({"source": "collector", "level": "critical", "message": "rate limit"}),
    )

    assert len(bot.messages) == 1
    chat_id, text, kwargs = bot.messages[0]
    assert chat_id == "12345"
    assert text == "🚨 系统告警 [CRITICAL]\n\n来源: collector\nrate limit"
    assert kwargs.get("parse_mode") == "HTML"


@pytest.mark.asyncio
async def test_system_alert_payload_is_recorded_for_push_audit_log():
    service = TelegramService(FakeCfg())
    service._chat_id = "12345"
    bot = FakeBot()
    pool = FakePool()

    await service._process_signal(
        pool,
        bot,
        json.dumps({"source": "collector", "level": "critical", "message": "rate limit"}),
    )

    query, args = pool.executed[0]
    assert "INSERT INTO analytics.telegram_pushes" in query
    assert args[0] is None
    assert args[1] is None
    assert args[2] == "system_alert"
    assert args[5] == "sent"
    assert "rate limit" in args[4]


@pytest.mark.asyncio
async def test_retired_transition_is_muted():
    service = TelegramService(FakeCfg(mute_retired=True))
    service._chat_id = "12345"
    bot = FakeBot()
    pool = FakePool()

    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "candidate->retired",
                    "signal_id": 1, "ts": "2026-05-09T14:30:00+00:00"}),
    )

    assert bot.messages == []
    assert pool.executed == []


@pytest.mark.asyncio
async def test_pullback_to_candidate_still_pushes():
    service = TelegramService(FakeCfg(mute_retired=True))
    service._chat_id = "12345"
    bot = FakeBot()
    pool = FakePool(fetchrow_result=candidate_row())

    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "pullback_watch->candidate",
                    "signal_id": 1, "ts": "2026-05-09T14:30:00+00:00"}),
    )

    assert len(bot.messages) == 1
    _, text, _ = bot.messages[0]
    assert "BTCUSDT" in text


@pytest.mark.asyncio
async def test_live_auto_trading_suppresses_standalone_signal_pushes():
    service = TelegramService(FakeCfg(
        mute_retired=True,
        auto_trader={"enabled": True, "dry_run": False},
    ))
    service._chat_id = "12345"
    bot = FakeBot()
    pool = FakePool(fetchrow_result=candidate_row())

    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "watching->candidate",
                    "signal_id": 1, "ts": "2026-05-09T14:30:00+00:00"}),
    )
    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "watching->risk_alert",
                    "signal_id": 2, "ts": "2026-05-09T14:35:00+00:00"}),
    )

    assert bot.messages == []
    assert pool.executed == []
    assert pool.fetchrow_calls == []


@pytest.mark.asyncio
async def test_weak_candidate_is_filtered_without_push_record():
    service = TelegramService(FakeCfg(mute_retired=True))
    service._chat_id = "12345"
    bot = FakeBot()
    pool = FakePool(fetchrow_result=candidate_row(opportunity=64.0))

    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "watching->candidate",
                    "signal_id": 1, "ts": "2026-05-09T14:30:00+00:00"}),
    )

    assert bot.messages == []
    assert pool.executed == []


@pytest.mark.asyncio
async def test_candidate_and_risk_use_separate_throttle_keys():
    service = TelegramService(FakeCfg(mute_retired=True))
    service._chat_id = "12345"
    bot = FakeBot()
    pool = SequencePool([candidate_row(), risk_row()])

    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "watching->candidate",
                    "signal_id": 1, "ts": "2026-05-09T14:30:00+00:00"}),
    )
    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "candidate->risk_alert",
                    "signal_id": 1, "ts": "2026-05-09T14:35:00+00:00"}),
    )

    assert len(bot.messages) == 2
    assert pool.executed[0][1][2] == "candidate"
    assert pool.executed[1][1][2] == "risk_alert"


@pytest.mark.asyncio
async def test_launched_transition_does_not_push():
    """*->launched is intentionally silent; the candidate card already covered it."""
    service = TelegramService(FakeCfg(mute_retired=True))
    service._chat_id = "12345"
    bot = FakeBot()
    pool = FakePool()

    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "candidate->launched",
                    "signal_id": 1, "ts": "2026-05-10T14:40:00+00:00"}),
    )

    assert bot.messages == []
    assert pool.executed == []
    assert pool.fetchrow_calls == []


@pytest.mark.asyncio
async def test_candidate_query_uses_transition_ts():
    """The candidate fetch must anchor on payload ts, not 'most recent score'."""
    service = TelegramService(FakeCfg(mute_retired=True))
    service._chat_id = "12345"
    bot = FakeBot()
    pool = FakePool(fetchrow_result=None)

    payload_ts = "2026-05-09T14:30:00+00:00"
    await service._process_signal(
        pool,
        bot,
        json.dumps({"symbol": "BTCUSDT", "transition": "watching->candidate",
                    "signal_id": 1, "ts": payload_ts}),
    )

    # First fetchrow attempt: ts-pinned query with two args (symbol, ts).
    assert len(pool.fetchrow_calls) >= 1
    first_query, first_args = pool.fetchrow_calls[0]
    assert "s.ts=$2" in first_query
    assert first_args[0] == "BTCUSDT"
    # parsed datetime is the second arg
    assert first_args[1].isoformat() == payload_ts


def test_telegram_logging_hides_http_token_urls():
    configure_logging()

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
