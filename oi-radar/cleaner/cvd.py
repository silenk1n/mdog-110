def calc_cvd_delta(taker_buy_quote: float, quote_volume: float) -> float:
    return 2 * taker_buy_quote - quote_volume
