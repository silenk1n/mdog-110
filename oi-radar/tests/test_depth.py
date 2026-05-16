from cleaner.depth import calc_depth


def test_bid_depth_1pct():
    mid = 100.0
    bids = [[99.5, 10.0], [99.0, 20.0], [98.5, 30.0], [98.0, 40.0]]
    result = calc_depth(bids, mid, 0.01, side='bid')
    assert abs(result - 2975.0) < 0.01


def test_ask_depth_1pct():
    mid = 100.0
    asks = [[100.5, 10.0], [101.0, 20.0], [101.5, 30.0], [102.0, 40.0]]
    result = calc_depth(asks, mid, 0.01, side='ask')
    assert abs(result - 3025.0) < 0.01


def test_empty_levels():
    result = calc_depth([], 100.0, 0.01, side='bid')
    assert result == 0.0
