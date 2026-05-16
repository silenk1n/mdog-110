import asyncio
from datetime import datetime, timezone

import pytest

import cleaner.main as cleaner_main
import scorer.main as scorer_main
import telegram_bot.main as telegram_main


class _FakeConn:
    def __init__(self):
        self.closed = False
        self.heartbeats = 0

    async def add_listener(self, *_args, **_kwargs):
        return None

    def is_closed(self):
        return self.closed

    async def execute(self, sql):
        assert sql == "SELECT 1"
        self.heartbeats += 1
        raise ConnectionError("heartbeat failed")

    async def close(self):
        self.closed = True


class _FakeCfg:
    def get(self):
        return {
            "db": {"dsn": "postgresql://localhost/test", "schema": "default"},
            "cleaner": {
                "vol_zscore_windows": [2, 3, 4],
                "oi_build_start_threshold_pct": 2.0,
                "oi_build_release_threshold_pct": 10.0,
                "oi_build_min_bars": 1,
            },
            "telegram": {
                "min_interval_seconds": 0,
                "max_per_hour": 20,
            },
            "scorer.state_machine": {
                "idle_to_watching_opp": 40,
                "watching_to_candidate_opp": 60,
                "watching_to_candidate_ctl_max": 70,
                "watching_to_risk_sbr": 70,
                "watching_to_risk_ctl": 80,
                "candidate_to_launched_pct": 3.0,
                "candidate_to_risk_any": 75,
                "risk_cooldown_bars": 6,
                "signal_max_age_hours": 24,
                "launched_weak_bars": 6,
                "retired_cooldown_minutes": 60,
            },
        }


class _CleanerRestorePool:
    async def fetch(self, _query, _limit):
        return [
            {
                "symbol": "AAAUSDT",
                "ts": datetime(2026, 5, 5, 10, 0, tzinfo=timezone.utc),
                "quote_volume": 100.0,
                "oi_value": 1000.0,
                "close": 1.0,
                "high": 1.1,
                "low": 0.9,
                "oi_build_phase": "idle",
                "oi_build_started_at": None,
                "oi_build_vwap": 0,
            },
            {
                "symbol": "AAAUSDT",
                "ts": datetime(2026, 5, 5, 10, 5, tzinfo=timezone.utc),
                "quote_volume": 120.0,
                "oi_value": 1040.0,
                "close": 1.1,
                "high": 1.2,
                "low": 1.0,
                "oi_build_phase": "active",
                "oi_build_started_at": datetime(2026, 5, 5, 10, 0, tzinfo=timezone.utc),
                "oi_build_vwap": 1.05,
            },
        ]


async def _fast_sleep(_seconds):
    return None


@pytest.mark.asyncio
async def test_cleaner_listen_loop_heartbeats_and_closes(monkeypatch):
    conn = _FakeConn()

    async def fake_connect(_dsn):
        return conn

    monkeypatch.setattr(cleaner_main.asyncpg, "connect", fake_connect)
    monkeypatch.setattr(cleaner_main.asyncio, "sleep", _fast_sleep)

    svc = cleaner_main.CleanerService(_FakeCfg())
    with pytest.raises(ConnectionError, match="heartbeat failed"):
        await svc._listen_loop(None, "postgresql://localhost/test")

    assert conn.heartbeats == 1
    assert conn.closed is True


def test_cleaner_parses_notify_timestamp_string_as_utc_datetime():
    ts = cleaner_main._parse_notify_ts("2026-05-05 10:15:00+00:00")

    assert ts == datetime(2026, 5, 5, 10, 15, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_cleaner_restores_ring_and_tracker_from_database():
    svc = cleaner_main.CleanerService(_FakeCfg())

    await svc._restore_state(_CleanerRestorePool())

    assert len(svc._ring["AAAUSDT"]) == 2
    tracker = svc._trackers["AAAUSDT"]
    assert tracker.phase == "active"
    assert tracker.started_at == datetime(2026, 5, 5, 10, 0, tzinfo=timezone.utc)
    assert tracker.vwap == 1.05


@pytest.mark.asyncio
async def test_scorer_listen_loop_heartbeats_and_closes(monkeypatch):
    conn = _FakeConn()

    async def fake_connect(_dsn):
        return conn

    monkeypatch.setattr(scorer_main.asyncpg, "connect", fake_connect)
    monkeypatch.setattr(scorer_main.asyncio, "sleep", _fast_sleep)

    svc = scorer_main.ScorerService(_FakeCfg())
    with pytest.raises(ConnectionError, match="heartbeat failed"):
        await svc._listen_loop(None, "postgresql://localhost/test")

    assert conn.heartbeats == 1
    assert conn.closed is True


@pytest.mark.asyncio
async def test_telegram_listen_loop_heartbeats_on_idle_timeout(monkeypatch):
    conn = _FakeConn()

    async def fake_connect(_dsn):
        return conn

    async def fake_wait_for(_awaitable, timeout):
        if hasattr(_awaitable, "close"):
            _awaitable.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr(telegram_main.asyncpg, "connect", fake_connect)
    monkeypatch.setattr(telegram_main.asyncio, "wait_for", fake_wait_for)

    svc = telegram_main.TelegramService(_FakeCfg())
    with pytest.raises(ConnectionError, match="heartbeat failed"):
        await svc._listen_loop_telegram(None, None)

    assert conn.heartbeats == 1
    assert conn.closed is True
