from cleaner.cvd import calc_cvd_delta


def test_cvd_delta_all_buyers():
    result = calc_cvd_delta(taker_buy_quote=1000.0, quote_volume=1000.0)
    assert result == 1000.0


def test_cvd_delta_all_sellers():
    result = calc_cvd_delta(taker_buy_quote=0.0, quote_volume=1000.0)
    assert result == -1000.0


def test_cvd_delta_balanced():
    result = calc_cvd_delta(taker_buy_quote=500.0, quote_volume=1000.0)
    assert result == 0.0
