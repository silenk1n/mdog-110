TEMPLATES = {
    'CVD Absorption': lambda m: f"CVD 上升但价格仅变动 {m.get('price_change_15m_pct', 0):.1f}%，主动买盘疑似被吸收",
    'OI Depth Mismatch': lambda m: f"OI {m.get('oi_value', 0)/1e6:.0f}M 与 1% 双边深度比值 {m.get('oi_depth_ratio_1', 0):.0f}",
    'Thin Orderbook': lambda m: f"100K 卖出滑点 {m.get('slippage_sell_100k', 0):.1f}%，盘口偏薄",
    'OI Build': lambda m: f"OI 15m 增长 {m.get('oi_change_15m_pct', 0):.1f}%",
    'Volume Spike': lambda m: f"成交量 z-score {m.get('vol_zscore_6h', 0):.1f}",
    'Hidden Short Build': lambda m: "仓位在窄区间堆积，警惕踩踏",
    'Ask Reload': lambda m: "上方卖单反复补，疑似隐藏卖压",
    'Funding Overheated': lambda m: f"funding {m.get('funding_rate', 0)*100:.3f}%，多头拥挤",
    'Low Funding': lambda m: "funding 中性，未过热",
    'High Control Risk': lambda m: "真实流动性差，谨慎大仓位",
    'CVD Push': lambda m: f"CVD 异常放大，配合价格 {m.get('price_change_15m_pct', 0):.1f}% 上涨",
    'Breakout Setup': lambda m: "OI + 量 + CVD 结构共振，突破形态",
}


def build_explanation(metrics: dict, labels: list[str]) -> str:
    parts = []
    for label in labels:
        tpl = TEMPLATES.get(label)
        if tpl:
            parts.append(tpl(metrics))
    if not parts:
        return "结构正常。"
    return "。".join(parts) + "。"
