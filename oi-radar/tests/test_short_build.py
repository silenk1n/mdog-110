from scorer.short_build import calc_short_build_risk


def test_high_absorption():
    tick = {
        'cvd_delta': 8000, 'cvd_mean_24h': 2000,
        'price_change_15m_pct': 0.3,
        'oi_change_15m_pct': 6.0, 'oi_change_5m_pct': 2.0,
        'ask_depth_1_history': [100000, 102000, 105000],
        'close': 0.98, 'oi_build_vwap': 1.00,
        'funding_rate': 0.0001, 'prev_funding_rates': [0.00005, 0.00008],
        'bid_depth_1': 80000, 'oi_value': 5000000,
    }
    weights = {'absorption': 0.25, 'oi_flat_build': 0.20, 'ask_reload': 0.15,
               'price_vs_vwap': 0.15, 'funding_trend': 0.10, 'liq_fuel': 0.15}
    score, labels = calc_short_build_risk(tick, weights)
    assert score > 60
    assert 'CVD Absorption' in labels


def test_healthy_push():
    tick = {
        'cvd_delta': 5000, 'cvd_mean_24h': 2000,
        'price_change_15m_pct': 5.0,
        'oi_change_15m_pct': 4.0, 'oi_change_5m_pct': 1.5,
        'ask_depth_1_history': [100000, 80000, 60000],
        'close': 1.05, 'oi_build_vwap': 1.00,
        'funding_rate': 0.0001, 'prev_funding_rates': [0.0001, 0.0001],
        'bid_depth_1': 200000, 'oi_value': 3000000,
    }
    weights = {'absorption': 0.25, 'oi_flat_build': 0.20, 'ask_reload': 0.15,
               'price_vs_vwap': 0.15, 'funding_trend': 0.10, 'liq_fuel': 0.15}
    score, labels = calc_short_build_risk(tick, weights)
    assert score < 30
