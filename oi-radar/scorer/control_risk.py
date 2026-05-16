from __future__ import annotations


def calc_control_risk(tick: dict, weights: dict) -> tuple[float, list[str]]:
    labels = []
    subs = {}

    ratio = tick['oi_depth_ratio_1']
    if ratio > 150:
        ratio_s = 100
        labels.append('OI Depth Mismatch')
    elif ratio > 80:
        ratio_s = 80
        labels.append('OI Depth Mismatch')
    elif ratio > 30:
        ratio_s = 40
    elif ratio > 10:
        ratio_s = 15
    else:
        ratio_s = 0
    subs['oi_depth_ratio'] = ratio_s

    slip_b = tick['slippage_buy_100k']
    slip_s_val = tick['slippage_sell_100k']
    max_slip = max(slip_b, slip_s_val)
    if max_slip > 5:
        slip_s = 100
        labels.append('Thin Orderbook')
    elif max_slip > 3:
        slip_s = 80
        labels.append('Thin Orderbook')
    elif max_slip > 1.5:
        slip_s = 40
    elif max_slip > 0.5:
        slip_s = 15
    else:
        slip_s = 0
    subs['slippage'] = slip_s

    depth_total = tick['bid_depth_1'] + tick['ask_depth_1']
    qv = tick['quote_volume']
    if qv > 0 and depth_total > 0:
        dv_ratio = depth_total / qv
        dv_s = min(100, max(0, (0.5 - dv_ratio) * 200)) if dv_ratio < 0.5 else 0
    else:
        dv_s = 0
    subs['depth_vol'] = dv_s

    wick_hist = tick.get('wick_history', [])
    if wick_hist:
        big_wick = sum(1 for b in wick_hist
                       if (b['high'] - b['low']) / b['close'] > 0.01) if wick_hist else 0
        wick_pct = big_wick / len(wick_hist)
        wick_s = min(100, wick_pct * 200) if wick_pct > 0.3 else 0
    else:
        wick_s = 0
    subs['wick'] = wick_s

    oi_after_wick = tick.get('oi_change_after_wick_pct', 0)
    sticky_s = 80 if abs(oi_after_wick) < 1.0 and wick_s > 50 else 0
    subs['oi_sticky'] = sticky_s

    total = sum(subs[k] * weights[k] for k in weights)
    if total > 80:
        labels.append('High Control Risk')
    return round(total, 1), labels
