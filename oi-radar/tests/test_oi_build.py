from cleaner.oi_build import OiBuildTracker


def test_idle_to_active():
    t = OiBuildTracker(start_threshold_pct=2.0, release_threshold_pct=10.0, min_bars=3)
    t.update(oi_value=100, close=1.0, quote_volume=1000)
    assert t.phase == 'idle'
    t.update(oi_value=100.5, close=1.01, quote_volume=1100)
    assert t.phase == 'idle'
    t.update(oi_value=101.0, close=1.02, quote_volume=1200)
    assert t.phase == 'idle'
    t.update(oi_value=102.1, close=1.03, quote_volume=1300)
    assert t.phase == 'active'
    assert t.vwap > 0


def test_active_to_released():
    t = OiBuildTracker(start_threshold_pct=2.0, release_threshold_pct=10.0, min_bars=3)
    for oi in [100, 101, 102, 103]:
        t.update(oi_value=oi, close=1.0, quote_volume=1000)
    assert t.phase == 'active'
    t.update(oi_value=92, close=0.95, quote_volume=800)
    assert t.phase == 'released'


def test_vwap_calculation():
    t = OiBuildTracker(start_threshold_pct=2.0, release_threshold_pct=10.0, min_bars=3)
    for oi in [100, 101, 102, 103]:
        t.update(oi_value=oi, close=2.0, quote_volume=1000)
    assert abs(t.vwap - 2.0) < 0.01


def test_restore_active_with_cum_keeps_history_weight():
    t = OiBuildTracker(start_threshold_pct=2.0, release_threshold_pct=10.0, min_bars=3)
    t.restore_state("active", started_at=None, vwap=10.0,
                    cum_pv=10.0 * 5_000.0, cum_v=5_000.0)
    assert abs(t.vwap - 10.0) < 1e-9

    t.update(oi_value=100, close=20.0, quote_volume=5.0)

    expected = (10.0 * 5_000.0 + 20.0 * 5.0) / (5_000.0 + 5.0)
    assert abs(t.vwap - expected) < 1e-6


def test_restore_active_without_cum_uses_saved_vwap_as_fallback_anchor():
    t = OiBuildTracker(start_threshold_pct=2.0, release_threshold_pct=10.0, min_bars=3)
    t.restore_state("active", started_at=None, vwap=10.0)
    assert t.vwap == 10.0

    t.update(oi_value=100, close=20.0, quote_volume=5.0)

    expected = (10.0 + 20.0 * 5.0) / (1.0 + 5.0)
    assert abs(t.vwap - expected) < 1e-6


def test_restore_active_cum_overrides_replayed_state():
    t = OiBuildTracker(start_threshold_pct=1.0, release_threshold_pct=10.0, min_bars=1)
    t.update(oi_value=100, close=2.0, quote_volume=10.0)
    t.update(oi_value=102, close=2.0, quote_volume=10.0)

    t.restore_state("active", started_at=None, vwap=5.0,
                    cum_pv=5.0 * 100.0, cum_v=100.0)
    t.update(oi_value=105, close=4.0, quote_volume=10.0)

    expected = (5.0 * 100.0 + 4.0 * 10.0) / (100.0 + 10.0)
    assert abs(t.vwap - expected) < 1e-6


def test_released_to_idle():
    t = OiBuildTracker(start_threshold_pct=2.0, release_threshold_pct=10.0, min_bars=3)
    for oi in [100, 101, 102, 103]:
        t.update(oi_value=oi, close=1.0, quote_volume=1000)
    t.update(oi_value=92, close=0.95, quote_volume=800)
    assert t.phase == 'released'
    for _ in range(13):
        t.update(oi_value=100, close=1.0, quote_volume=1000)
    assert t.phase == 'idle'
