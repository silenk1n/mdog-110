from datetime import datetime, timedelta, timezone

import pytest

from cleaner.main import CleanerService


class FakeCfg:
    def __init__(self):
        self._cfg = {
            'db': {'schema': 'default'},
            'cleaner': {
                'vol_zscore_windows': [72, 144, 288],
                'oi_build_start_threshold_pct': 2.0,
                'oi_build_release_threshold_pct': 10.0,
                'oi_build_min_bars': 3,
            },
        }

    def get(self):
        return self._cfg


class FakeRestorePool:
    def __init__(self, rows):
        self._rows = rows

    async def fetch(self, query, *args):
        return self._rows


@pytest.mark.asyncio
async def test_cleaner_restore_uses_persisted_cum_for_active_phase():
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(4):
        rows.append({
            'symbol': 'AAAUSDT',
            'ts': base + timedelta(minutes=5 * i),
            'quote_volume': 1000.0,
            'close': 1.0 + 0.01 * i,
            'high': 1.0 + 0.01 * i,
            'low': 1.0 + 0.01 * i,
            'oi_value': 100.0 + i,
            'oi_build_phase': None,
            'oi_build_started_at': None,
            'oi_build_vwap': None,
            'oi_build_cum_pv': None,
            'oi_build_cum_v': None,
        })
    rows[-1].update({
        'oi_build_phase': 'active',
        'oi_build_started_at': base,
        'oi_build_vwap': 1.5,
        'oi_build_cum_pv': 1.5 * 50_000.0,
        'oi_build_cum_v': 50_000.0,
    })
    pool = FakeRestorePool(rows)
    service = CleanerService(FakeCfg())

    await service._restore_state(pool)

    tracker = service._trackers['AAAUSDT']
    assert tracker.phase == 'active'
    assert abs(tracker.vwap - 1.5) < 1e-9
    assert abs(tracker.cum_pv - 1.5 * 50_000.0) < 1e-6
    assert abs(tracker.cum_v - 50_000.0) < 1e-6


@pytest.mark.asyncio
async def test_cleaner_restore_falls_back_to_vwap_when_cum_missing():
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    rows = [
        {
            'symbol': 'BBBUSDT',
            'ts': base + timedelta(minutes=5 * i),
            'quote_volume': 1000.0 + 100.0 * i,
            'close': 2.0 + 0.01 * i,
            'high': 2.0 + 0.01 * i,
            'low': 2.0 + 0.01 * i,
            'oi_value': 100.0 + i,
            'oi_build_phase': 'active',
            'oi_build_started_at': base - timedelta(hours=2),
            'oi_build_vwap': 2.0,
            'oi_build_cum_pv': None,
            'oi_build_cum_v': None,
        }
        for i in range(3)
    ]
    pool = FakeRestorePool(rows)
    service = CleanerService(FakeCfg())

    await service._restore_state(pool)

    tracker = service._trackers['BBBUSDT']
    assert tracker.phase == 'active'
    assert tracker.vwap == 2.0
    assert tracker.cum_v == 3300.0

    tracker.update(oi_value=104.0, close=4.0, quote_volume=10.0)

    expected = (2.0 * 3300.0 + 4.0 * 10.0) / (3300.0 + 10.0)
    assert abs(tracker.vwap - expected) < 1e-6
