from scorer.explainer import build_explanation


def test_build_explanation_with_labels():
    metrics = {'price_change_15m_pct': 0.3, 'oi_value': 5_000_000,
               'depth_1': 50_000, 'oi_depth_ratio_1': 100,
               'slippage_sell_100k': 4.0}
    labels = ['CVD Absorption', 'Thin Orderbook', 'OI Depth Mismatch']
    text = build_explanation(metrics, labels)
    assert 'CVD' in text or '吸收' in text
    assert '滑点' in text
    assert text.endswith('。')


def test_empty_labels():
    text = build_explanation({}, [])
    assert '正常' in text
