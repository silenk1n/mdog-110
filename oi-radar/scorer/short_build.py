from __future__ import annotations


def calc_short_build_risk(tick: dict, weights: dict) -> tuple[float, list[str]]:
    labels = []
    subs = {}

    cvd_d = tick['cvd_delta']
    cvd_mean = tick['cvd_mean_24h']
    price_chg = tick['price_change_15m_pct']
    oi_chg = tick['oi_change_15m_pct']
    norm_cvd = cvd_d / abs(cvd_mean) if abs(cvd_mean) > 1e-9 else 0
    if norm_cvd > 0.5 and abs(price_chg) < 0.5 and oi_chg > 3:
        absorb_s = min(100, norm_cvd * 40 + oi_chg * 5)
        labels.append('CVD Absorption')
    elif norm_cvd > 0.3 and abs(price_chg) < 1.0:
        absorb_s = min(60, norm_cvd * 30)
    else:
        absorb_s = 0
    subs['absorption'] = absorb_s

    if oi_chg > 3 and abs(price_chg) < 1.0:
        flat_s = min(100, oi_chg * 12)
        if flat_s > 60:
            labels.append('Hidden Short Build')
    else:
        flat_s = max(0, oi_chg * 5 - abs(price_chg) * 10)
    subs['oi_flat_build'] = flat_s

    ask_hist = tick.get('ask_depth_1_history', [])
    if len(ask_hist) >= 3 and cvd_d > 0:
        not_decreasing = all(ask_hist[i] <= ask_hist[i+1] for i in range(len(ask_hist)-1))
        reload_s = 80 if not_decreasing else 20
        if not_decreasing:
            labels.append('Ask Reload')
    else:
        reload_s = 0
    subs['ask_reload'] = reload_s

    close = tick['close']
    vwap = tick['oi_build_vwap']
    if vwap > 0 and close < vwap:
        gap_pct = (vwap - close) / vwap * 100
        vwap_s = min(100, gap_pct * 20)
    else:
        vwap_s = 0
    subs['price_vs_vwap'] = vwap_s

    prev_rates = tick.get('prev_funding_rates', [])
    fr = tick['funding_rate']
    if len(prev_rates) >= 2 and prev_rates[0] > 0:
        growth = fr / prev_rates[0]
        fund_s = min(100, max(0, (growth - 1) * 100)) if growth > 1.5 else 0
    else:
        fund_s = 0
    subs['funding_trend'] = fund_s

    bid_d = tick['bid_depth_1']
    oi_val = tick['oi_value']
    if bid_d > 0:
        fuel_ratio = oi_val / bid_d
        fuel_s = min(100, max(0, (fuel_ratio - 20) * 2))
    else:
        fuel_s = 0
    subs['liq_fuel'] = fuel_s

    total = sum(subs[k] * weights[k] for k in weights)
    return round(total, 1), labels
