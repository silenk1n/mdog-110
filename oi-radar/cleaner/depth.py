from __future__ import annotations


def calc_depth(levels: list[list[float]], mid: float, pct: float, side: str) -> float:
    if not levels or mid <= 0:
        return 0.0
    if side == 'bid':
        threshold = mid * (1 - pct)
        total = 0.0
        for price, qty in levels:
            if price < threshold:
                break
            total += price * qty
        return total
    else:
        threshold = mid * (1 + pct)
        total = 0.0
        for price, qty in levels:
            if price > threshold:
                break
            total += price * qty
        return total


def simulate_slippage(levels: list[list[float]], notional: float, side: str) -> float:
    """模拟名义值订单的滑点百分比。

    盘口不够吃时返回实际滑点（而非 99%），
    仅在完全没有流动性时返回 99.0。
    """
    if not levels:
        return 99.0
    best = levels[0][0]
    remaining = notional
    filled_value = 0.0
    filled_qty = 0.0
    for price, qty in levels:
        level_value = price * qty
        if level_value >= remaining:
            filled_qty += remaining / price
            filled_value += remaining
            remaining = 0
            break
        filled_qty += qty
        filled_value += level_value
        remaining -= level_value
    if filled_qty == 0:
        return 99.0
    avg_price = filled_value / filled_qty
    if side == 'buy':
        return (avg_price / best - 1) * 100
    else:
        return (1 - avg_price / best) * 100
