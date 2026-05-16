from __future__ import annotations


def calc_opportunity(tick: dict, weights: dict) -> tuple[float, list[str]]:
    labels = []
    subs = {}

    oi15 = tick['oi_change_15m_pct']
    oi5 = tick['oi_change_5m_pct']
    oi_s = min(100, max(0, oi15 * 10)) if oi15 > 0 and oi5 > 0 else 0
    if oi15 > 5:
        labels.append('OI Build')
    subs['oi'] = oi_s

    z6 = tick['vol_zscore_6h']
    z24 = tick['vol_zscore_24h']
    vol_s = min(100, max(0, z6 * 25 + z24 * 15))
    if z6 > 3:
        labels.append('Volume Spike')
    subs['vol'] = vol_s

    cvd_d = tick['cvd_delta']
    cvd_mean = tick['cvd_mean_24h']
    price_chg = tick['price_change_15m_pct']
    if abs(cvd_mean) > 1e-9 and abs(cvd_d) > 1e-9:
        norm_cvd = cvd_d / abs(cvd_mean)
        if norm_cvd > 0 and price_chg > 0:
            cvd_s = min(100, max(0, abs(norm_cvd) * 35 + price_chg * 15))
        else:
            cvd_s = 0
    else:
        cvd_s = 0
    if cvd_s >= 60 and price_chg > 1.0:
        labels.append('CVD Push')
    subs['cvd'] = cvd_s

    fr = tick['funding_rate']
    if -0.0001 <= fr <= 0.0002:
        fund_s = 80
    elif fr < 0.0005:
        fund_s = 50
    elif fr < 0.001:
        fund_s = 20
    else:
        fund_s = 0
        labels.append('Funding Overheated')
    subs['funding'] = fund_s

    vwap = tick['oi_build_vwap']
    close = tick['close']
    above_vwap = close > vwap if vwap > 0 else False
    price_chg_abs = abs(price_chg)
    if above_vwap and price_chg_abs < 15:
        price_s = min(100, 60 + (10 - price_chg_abs) * 4) if price_chg_abs < 10 else 30
    else:
        price_s = max(0, 40 - price_chg_abs * 2)
    subs['price'] = price_s

    ratio = tick['oi_depth_ratio_1']
    slip = tick['slippage_sell_100k']
    if ratio < 30 and slip < 1.5:
        depth_s = 80
    elif ratio < 80 and slip < 3:
        depth_s = 40
    else:
        depth_s = 0
    subs['depth'] = depth_s

    total = sum(subs[k] * weights[k] for k in weights)
    activity_score = max(oi_s, vol_s, cvd_s)
    high_24h = tick.get('high_24h') or close
    low_24h = tick.get('low_24h') or close
    range_24h_pct = (high_24h - low_24h) / low_24h * 100 if low_24h > 0 else 0
    has_structure = oi15 >= 5 or z6 >= 3 or cvd_s >= 60
    has_momentum = price_chg > 0.8 or (tick.get('close', 0) >= high_24h * 0.98)
    has_impulse = price_chg >= 1.5 or oi15 >= 8 or (z6 >= 4 and price_chg >= 0.8)
    if fund_s >= 80 and activity_score >= 45 and price_chg > -0.5:
        labels.append('Low Funding')
    if has_structure and has_momentum:
        labels.append('Breakout Setup')
    if activity_score < 45:
        total = min(total, 58)
    if not has_structure:
        total = min(total, 55)
    if not has_momentum and oi15 < 8:
        total = min(total, 58)
    if not has_impulse:
        total = min(total, 58)
    if range_24h_pct < 8 and oi15 < 10:
        total = min(total, 58)
    return round(total, 1), labels
