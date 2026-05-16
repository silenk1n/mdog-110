from scorer.hit_judge import judge_hit


def test_opportunity_hit():
    sig = {'signal_type': 'opportunity', 'max_return_pct': 9.0, 'min_return_pct': -1.0}
    assert judge_hit(sig, '4h', opportunity_pct=8.0, risk_pct=-10.0) == '4h_full_hit'


def test_opportunity_early_hit():
    sig = {'signal_type': 'opportunity', 'max_return_pct': 6.5, 'min_return_pct': -1.0}
    assert judge_hit(sig, '4h', opportunity_pct=8.0, risk_pct=-10.0) == '4h_early_hit'


def test_opportunity_24h_full_uses_higher_bar():
    sig = {'signal_type': 'opportunity', 'max_return_pct': 10.0, 'min_return_pct': -1.0}
    assert judge_hit(sig, '24h', opportunity_pct=8.0, risk_pct=-10.0) == '24h_early_hit'


def test_opportunity_miss():
    sig = {'signal_type': 'opportunity', 'max_return_pct': 5.0, 'min_return_pct': -1.0}
    assert judge_hit(sig, '4h', opportunity_pct=8.0, risk_pct=-10.0) == '4h_miss'


def test_risk_hit():
    sig = {'signal_type': 'hidden_short', 'max_return_pct': 1.0, 'min_return_pct': -12.0}
    assert judge_hit(sig, '24h', opportunity_pct=8.0, risk_pct=-10.0) == '24h_hit'
