from scorer.opportunity import calc_opportunity


def test_high_opportunity():
    tick = {
        'oi_change_15m_pct': 8.0, 'oi_change_5m_pct': 3.0,
        'vol_zscore_6h': 3.0, 'vol_zscore_24h': 2.0,
        'cvd_delta': 5000, 'cvd_mean_24h': 2000,
        'price_change_15m_pct': 3.0,
        'funding_rate': 0.0001,
        'close': 1.05, 'oi_build_vwap': 1.00, 'high_24h': 1.10, 'low_24h': 0.95,
        'oi_depth_ratio_1': 20, 'slippage_sell_100k': 0.8,
    }
    weights = {'oi': 0.25, 'vol': 0.20, 'cvd': 0.15,
               'funding': 0.10, 'price': 0.15, 'depth': 0.15}
    score, labels = calc_opportunity(tick, weights)
    assert score > 60
    assert 'OI Build' in labels or 'Volume Spike' in labels


def test_low_opportunity_overheated():
    tick = {
        'oi_change_15m_pct': 2.0, 'oi_change_5m_pct': 0.5,
        'vol_zscore_6h': 0.5, 'vol_zscore_24h': 0.3,
        'cvd_delta': 100, 'cvd_mean_24h': 2000,
        'price_change_15m_pct': 15.0,
        'funding_rate': 0.08,
        'close': 1.50, 'oi_build_vwap': 1.00, 'high_24h': 1.55, 'low_24h': 0.95,
        'oi_depth_ratio_1': 100, 'slippage_sell_100k': 4.0,
    }
    weights = {'oi': 0.25, 'vol': 0.20, 'cvd': 0.15,
               'funding': 0.10, 'price': 0.15, 'depth': 0.15}
    score, labels = calc_opportunity(tick, weights)
    assert score < 30


def test_low_funding_without_structure_is_capped_below_candidate():
    tick = {
        'oi_change_15m_pct': 1.5, 'oi_change_5m_pct': 0.4,
        'vol_zscore_6h': 1.0, 'vol_zscore_24h': 0.8,
        'cvd_delta': 100, 'cvd_mean_24h': 2000,
        'price_change_15m_pct': 0.2,
        'funding_rate': 0.0001,
        'close': 1.01, 'oi_build_vwap': 1.00, 'high_24h': 1.03, 'low_24h': 0.99,
        'oi_depth_ratio_1': 20, 'slippage_sell_100k': 0.8,
    }
    weights = {'oi': 0.25, 'vol': 0.20, 'cvd': 0.15,
               'funding': 0.10, 'price': 0.15, 'depth': 0.15}
    score, labels = calc_opportunity(tick, weights)
    assert score < 60
    assert 'Low Funding' not in labels


def test_structured_activity_can_pass_candidate_gate():
    tick = {
        'oi_change_15m_pct': 7.0, 'oi_change_5m_pct': 2.0,
        'vol_zscore_6h': 3.5, 'vol_zscore_24h': 2.0,
        'cvd_delta': 6000, 'cvd_mean_24h': 2000,
        'price_change_15m_pct': 1.6,
        'funding_rate': 0.0001,
        'close': 1.02, 'oi_build_vwap': 1.00, 'high_24h': 1.08, 'low_24h': 0.96,
        'oi_depth_ratio_1': 20, 'slippage_sell_100k': 0.8,
    }
    weights = {'oi': 0.25, 'vol': 0.20, 'cvd': 0.15,
               'funding': 0.10, 'price': 0.15, 'depth': 0.15}
    score, labels = calc_opportunity(tick, weights)
    assert score >= 60
    assert 'Breakout Setup' in labels
