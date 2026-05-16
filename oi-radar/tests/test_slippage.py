from cleaner.depth import simulate_slippage


def test_buy_slippage_100k():
    asks = [[1.00, 50000], [1.01, 50000], [1.02, 50000]]
    slip = simulate_slippage(asks, 100_000, side='buy')
    assert 0.4 < slip < 0.6


def test_sell_slippage_100k():
    bids = [[1.00, 50000], [0.99, 50000], [0.98, 50000]]
    slip = simulate_slippage(bids, 100_000, side='sell')
    assert 0.4 < slip < 0.6


def test_slippage_book_exhausted():
    # Thin book: only $10 at best price, $100K order exhausts it.
    # Filled portion gets 0% slippage; unfilled is reflected via depth metrics.
    asks = [[1.00, 10]]
    slip = simulate_slippage(asks, 100_000, side='buy')
    assert slip == 0.0, f"slippage on filled portion should be 0%, got {slip}"


def test_slippage_empty_book():
    slip = simulate_slippage([], 100_000, side='buy')
    assert slip == 99.0


def test_slippage_zero_fill():
    # No fill at all (negative-sized levels edge case shouldn't happen,
    # but if filled_qty is 0 we return 99.0)
    asks = [[1.00, 0.0]]
    slip = simulate_slippage(asks, 100_000, side='buy')
    assert slip == 99.0
