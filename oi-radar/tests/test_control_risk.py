from scorer.control_risk import calc_control_risk


def test_extreme_control_risk():
    tick = {
        'oi_depth_ratio_1': 150, 'slippage_buy_100k': 5.5, 'slippage_sell_100k': 6.0,
        'bid_depth_1': 50000, 'ask_depth_1': 40000, 'quote_volume': 5_000_000,
        'wick_history': [{'high': 1.05, 'low': 0.97, 'open': 1.0, 'close': 1.0}] * 8,
        'oi_change_after_wick_pct': 1.0,
    }
    weights = {'oi_depth_ratio': 0.30, 'slippage': 0.25, 'depth_vol': 0.20,
               'wick': 0.15, 'oi_sticky': 0.10}
    score, labels = calc_control_risk(tick, weights)
    assert score > 70
    assert 'OI Depth Mismatch' in labels
    assert 'Thin Orderbook' in labels


def test_low_control_risk():
    tick = {
        'oi_depth_ratio_1': 8, 'slippage_buy_100k': 0.3, 'slippage_sell_100k': 0.4,
        'bid_depth_1': 500000, 'ask_depth_1': 480000, 'quote_volume': 1_000_000,
        'wick_history': [{'high': 1.004, 'low': 0.996, 'open': 1.0, 'close': 1.0}] * 12,
        'oi_change_after_wick_pct': 0.0,
    }
    weights = {'oi_depth_ratio': 0.30, 'slippage': 0.25, 'depth_vol': 0.20,
               'wick': 0.15, 'oi_sticky': 0.10}
    score, labels = calc_control_risk(tick, weights)
    assert score < 20
