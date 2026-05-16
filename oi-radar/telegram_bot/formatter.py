from __future__ import annotations
import html
import unicodedata


def _visual_width(s: str) -> int:
    w = 0
    for ch in s:
        ea = unicodedata.east_asian_width(ch)
        w += 2 if ea in ('W', 'F') else 1
    return w


def _pad(s: str, target: int) -> str:
    pad = target - _visual_width(s)
    return s + ' ' * pad if pad > 0 else s


def _fmt_pct(value: float, signed: bool = True) -> str:
    return f"{value:+.1f}%" if signed else f"{value:.1f}%"


def _fmt_depth(depth: float | None) -> str:
    if depth is None or depth <= 0:
        return "N/A"
    if depth >= 1_000_000:
        return f"{depth/1_000_000:.1f}M"
    return f"{depth/1000:.0f}K"


# Tabular block uses HTML <pre>; client renders monospace so visual-width
# padding lines values up. Keep icons outside <pre> or use ASCII markers
# inside, since emojis stay proportional even in <pre>.
def _block(title: str, rows: list[tuple[str, str]], label_width: int = 12) -> str:
    body = "\n".join(f"{_pad(label, label_width)}{value}" for label, value in rows)
    return f"{title}\n<pre>{html.escape(body)}</pre>"


def format_candidate(symbol, opp, sbr, ctl, oi_15m, cvd_dir, price_chg,
                     depth_1, slip_100k, ratio, labels):
    tags = ' · '.join(labels[:6]) if labels else '暂无'
    heat = "🚀🔥" if float(opp) >= 80 else "🔎"
    cvd_text = "买入" if cvd_dir == '↑' else "卖出" if cvd_dir == '↓' else "持平"
    structure = _block("📈 多头结构", [
        ("• OI 15m",  _fmt_pct(oi_15m)),
        ("• CVD",     cvd_text),
        ("• 价格",    _fmt_pct(price_chg)),
    ])
    liquidity = _block("💧 流动性", [
        ("• 1%深度",   _fmt_depth(depth_1)),
        ("• 100K滑点", _fmt_pct(float(slip_100k or 0), signed=False)),
        ("• OI/深度",  f"{float(ratio or 0):.0f}"),
    ])
    summary = _block("💚 评分", [
        ("• 机会",     f"{float(opp):.1f}"),
        ("• 建空风险", f"{float(sbr):.1f}"),
        ("• 控盘风险", f"{float(ctl):.1f}"),
    ])
    return (
        f"🟢 {heat} {html.escape(str(symbol))}\n"
        f"重点做多候选\n\n"
        f"{summary}\n\n"
        f"{structure}\n\n"
        f"{liquidity}\n\n"
        f"🏷 标签\n"
        f"{html.escape(tags)}"
    )


def format_risk_alert(symbol, sbr, ctl, explanation):
    summary = _block("🔥 风险评分", [
        ("• 建空风险", f"{float(sbr):.1f}"),
        ("• 控盘风险", f"{float(ctl):.1f}"),
    ])
    return (
        f"🔴 🧨 {html.escape(str(symbol))}\n"
        f"做空 / 风险警报\n\n"
        f"{summary}\n\n"
        f"📉 风险说明\n"
        f"{html.escape(explanation or '')}"
    )


def format_system_alert(source, level, message):
    icon = "🚨" if level in ("critical", "error") else "⚠️"
    return (f"{icon} 系统告警 [{level.upper()}]\n\n"
            f"来源: {html.escape(source)}\n"
            f"{html.escape(message)}")


_CLOSE_LABELS = {
    "tp_hit": ("🎯", "止盈"),
    "sl_hit": ("🛑", "止损"),
    "managed_exit": ("🧭", "主动离场"),
    "time_exit": ("⌛", "超时离场"),
    "protect_failed": ("⚠️", "保护单失败已强平"),
    "entry_unknown": ("❓", "入场状态未知"),
    "panic_failed": ("🚨", "强平失败"),
}


def _fmt_price(value: float | None) -> str:
    if value is None:
        return "—"
    v = float(value)
    if v == 0:
        return "0"
    if abs(v) >= 100:
        return f"{v:.2f}"
    if abs(v) >= 1:
        return f"{v:.4f}"
    return f"{v:.6f}"


def _fmt_money(value: float | None, signed: bool = False) -> str:
    if value is None:
        return "—"
    v = float(value)
    return f"{v:+.2f} U" if signed else f"{v:.2f} U"


def _fmt_money_compact(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{float(value):+.2f}U"


def _margin_roi(realized_pnl_usdt, margin_usdt, notional_usdt, leverage) -> float | None:
    pnl = float(realized_pnl_usdt or 0)
    margin = float(margin_usdt or 0)
    if margin <= 0:
        lev = float(leverage or 0)
        notional = float(notional_usdt or 0)
        if notional > 0 and lev > 0:
            margin = notional / lev
    if margin <= 0:
        return None
    return pnl / margin * 100


def _fmt_score(value) -> str:
    if value is None:
        return "—"
    return f"{float(value):.1f}"


def _labels_text(labels) -> str:
    if not labels:
        return "—"
    if isinstance(labels, str):
        try:
            import json
            labels = json.loads(labels)
        except Exception:
            return labels
    if isinstance(labels, (list, tuple)):
        return " · ".join(str(x) for x in labels[:6]) or "—"
    return str(labels)


def format_auto_trade_open(symbol, signal_id, entry_price, quantity, notional_usdt,
                           leverage, stop_loss_price, take_profit_price,
                           side,
                           margin_usdt=None,
                           max_loss_usdt=None, target_profit_usdt=None,
                           opportunity=None, short_build_risk=None,
                           control_risk=None, labels=None) -> str:
    direction = _trade_direction(side)
    signal_direction = "风险/偏做空观察" if str(side or "").upper() == "SELL" else "做多候选"
    basis = _block("📌 信号依据", [
        ("• 方向",     signal_direction),
        ("• 机会",     _fmt_score(opportunity)),
        ("• 建空风险", _fmt_score(short_build_risk)),
        ("• 控盘风险", _fmt_score(control_risk)),
        ("• 标签",     _labels_text(labels)),
    ])
    plan = _block("📋 仓位", [
        ("• 入场价",  _fmt_price(entry_price)),
        ("• 数量",    f"{float(quantity or 0):g}"),
        ("• 名义",    _fmt_money(notional_usdt)),
        ("• 保证金",  _fmt_money(margin_usdt)),
        ("• 杠杆",    f"{int(leverage or 0)}x"),
    ])
    risk = _block("🎯 止盈止损", [
        ("• 止损",    f"{_fmt_price(stop_loss_price)}  ({_fmt_money(-abs(float(max_loss_usdt or 0)), signed=True)})"),
        ("• 止盈",    f"{_fmt_price(take_profit_price)}  ({_fmt_money(abs(float(target_profit_usdt or 0)), signed=True)})"),
    ])
    return (
        f"🟢 已开仓 {html.escape(str(symbol))} {direction}\n"
        f"signal #{int(signal_id) if signal_id is not None else '-'}\n\n"
        f"{basis}\n\n"
        f"{plan}\n\n"
        f"{risk}"
    )


def format_auto_trade_close(symbol, signal_id, status, entry_price, exit_price,
                            realized_pnl_usdt, side,
                            margin_usdt=None, notional_usdt=None, leverage=None,
                            error: str | None = None) -> str:
    icon, label = _CLOSE_LABELS.get(status, ("ℹ️", status))
    direction = _trade_direction(side)
    pnl = float(realized_pnl_usdt or 0)
    if status == "protect_failed":
        head_icon = "⚠️"
    else:
        head_icon = "🟢" if pnl > 0 else "🔴" if pnl < 0 else "⚪"
    roi = _margin_roi(pnl, margin_usdt, notional_usdt, leverage)
    roi_text = f"{roi:+.1f}%" if roi is not None else "ROI N/A"
    rows = [
        ("• 入场",   _fmt_price(entry_price)),
        ("• 离场",   _fmt_price(exit_price)),
        ("• 盈亏",   _fmt_money(pnl, signed=True)),
        ("• 保证金ROI", roi_text),
    ]
    body = _block(f"{icon} {label}", rows)
    text = (
        f"{head_icon} {label} {html.escape(str(symbol))} "
        f"{_fmt_money_compact(pnl)} ({roi_text}) {direction}\n"
        f"signal #{int(signal_id) if signal_id is not None else '-'}\n\n"
        f"{body}"
    )
    if error:
        text += f"\n\n⚠️ {html.escape(str(error))}"
    return text


def format_auto_trade_reject(symbol, signal_id, reasons: list[str]) -> str:
    if reasons:
        body = "\n".join(f"• {html.escape(str(r))}" for r in reasons)
    else:
        body = "• （未提供原因）"
    return (
        f"⚪ 拒单 {html.escape(str(symbol))}\n"
        f"signal #{int(signal_id) if signal_id is not None else '-'}\n\n"
        f"过滤原因:\n{body}"
    )


def format_daily_review(stats: dict) -> str:
    lines = [f"📊 每日复盘 {stats['date']}\n",
             f"信号总数: {stats['total']}",
             f"  候选: {stats['candidates']} | 风险警报: {stats['alerts']}\n",
             "命中率:"]
    for w in ['1h', '4h', '24h']:
        h = stats.get(f'{w}_hits', 0)
        t = stats.get(f'{w}_total', 0)
        pct = h / t * 100 if t > 0 else 0
        lines.append(f"  {w}: {h}/{t} ({pct:.0f}%)")
    if stats.get('best'):
        lines.append(f"\n最佳: {stats['best']}")
    if stats.get('worst'):
        lines.append(f"最差: {stats['worst']}")
    return '\n'.join(lines)


def _trade_direction(side: str | None) -> str:
    if str(side or "").upper() == "SELL":
        return "做空"
    return "做多"
