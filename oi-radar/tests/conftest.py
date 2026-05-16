import pytest


@pytest.fixture
def sample_tick():
    return {
        'oi_change_15m_pct': 5.0, 'oi_change_5m_pct': 2.0, 'oi_change_1h_pct': 8.0,
        'vol_zscore_6h': 2.5, 'vol_zscore_12h': 2.0, 'vol_zscore_24h': 1.8,
        'cvd_delta': 5000, 'cvd_mean_24h': 2000,
        'price_change_15m_pct': 2.0,
        'funding_rate': 0.0001, 'prev_funding_rates': [0.0001, 0.0001],
        'close': 1.0, 'oi_build_vwap': 0.95, 'high_24h': 1.05, 'low_24h': 0.95,
        'oi_depth_ratio_1': 40, 'slippage_sell_100k': 1.5, 'slippage_buy_100k': 1.2,
        'bid_depth_1': 200000, 'ask_depth_1': 180000,
        'oi_value': 5000000, 'quote_volume': 1000000,
        'ask_depth_1_history': [180000, 175000, 170000],
        'wick_history': [{'high': 1.01, 'low': 0.99, 'open': 1.0, 'close': 1.0}] * 12,
        'oi_change_after_wick_pct': 0.5,
    }
