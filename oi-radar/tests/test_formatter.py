from telegram_bot.formatter import (
    format_auto_trade_close,
    format_auto_trade_open,
    format_auto_trade_reject,
    format_candidate,
    format_risk_alert,
    format_system_alert,
)


def test_format_candidate():
    msg = format_candidate('XAIUSDT', opp=85.2, sbr=45, ctl=58,
                           oi_15m=8.3, cvd_dir='↑', price_chg=1.2,
                           depth_1=320000, slip_100k=1.8, ratio=62,
                           labels=['OI Build', 'Volume Spike', 'Low Funding'])
    assert '🟢' in msg
    assert '🚀' in msg
    assert '🔥' in msg
    assert 'XAIUSDT' in msg
    assert '做多' in msg
    assert '85.2' in msg
    assert 'OI Build' in msg
    assert '·' in msg


def test_format_risk_alert():
    msg = format_risk_alert('BBBUSDT', sbr=78, ctl=71,
                            explanation="CVD 上升但价格仅变动 0.3%。100K 卖出滑点 3.2%。")
    assert '🔴' in msg
    assert 'BBBUSDT' in msg
    assert '做空' in msg
    assert '78' in msg


def test_format_system_alert():
    msg = format_system_alert('collector', 'critical', 'rate limit')
    assert 'collector' in msg
    assert 'CRITICAL' in msg
    assert 'rate limit' in msg


def test_format_auto_trade_open_includes_position_and_targets():
    msg = format_auto_trade_open(
        'NILUSDT', signal_id=42,
        entry_price=0.05, quantity=1200, notional_usdt=60.0, leverage=3,
        stop_loss_price=0.048, take_profit_price=0.053,
        side='BUY',
        margin_usdt=20.0, max_loss_usdt=2.4, target_profit_usdt=3.6,
        opportunity=72.0, short_build_risk=19.0, control_risk=18.0,
        labels=['OI Build', 'Volume Spike'],
    )
    assert '已开仓' in msg
    assert 'NILUSDT' in msg
    assert '#42' in msg
    assert '信号依据' in msg
    assert '机会' in msg
    assert '72.0' in msg
    assert '3x' in msg
    assert '60.00 U' in msg
    assert '20.00 U' in msg
    assert '-2.40 U' in msg or '-2.4' in msg
    assert '+3.60 U' in msg or '+3.6' in msg


def test_format_auto_trade_close_tp_hit_shows_profit_and_green():
    msg = format_auto_trade_close(
        'NILUSDT', signal_id=42, status='tp_hit',
        entry_price=0.05, exit_price=0.053,
        realized_pnl_usdt=3.6, side='BUY', margin_usdt=20.0,
        notional_usdt=60.0, leverage=3, error=None,
    )
    assert '🟢' in msg
    assert msg.startswith('🟢 止盈 NILUSDT +3.60U (+18.0%) 做多')


def test_format_auto_trade_close_sl_hit_shows_loss_and_red():
    msg = format_auto_trade_close(
        'NILUSDT', signal_id=42, status='sl_hit',
        entry_price=0.05, exit_price=0.048,
        realized_pnl_usdt=-2.4, side='BUY', margin_usdt=20.0,
        notional_usdt=60.0, leverage=3, error=None,
    )
    assert '🔴' in msg
    assert msg.startswith('🔴 止损 NILUSDT -2.40U (-12.0%) 做多')


def test_format_auto_trade_close_protect_failed_includes_error():
    msg = format_auto_trade_close(
        'NILUSDT', signal_id=42, status='protect_failed',
        entry_price=0.05, exit_price=0.0498,
        realized_pnl_usdt=-0.24, side='BUY', margin_usdt=20.0,
        notional_usdt=60.0, leverage=3,
        error='sl/tp submission failed: -1111',
    )
    assert '保护单失败已强平' in msg
    assert 'sl/tp submission failed' in msg


def test_format_auto_trade_open_and_close_show_short_direction():
    open_msg = format_auto_trade_open(
        'NILUSDT', signal_id=43,
        entry_price=0.05, quantity=1200, notional_usdt=60.0, leverage=3,
        stop_loss_price=0.052, take_profit_price=0.047,
        side='SELL',
        margin_usdt=20.0, max_loss_usdt=2.4, target_profit_usdt=3.6,
        opportunity=22.0, short_build_risk=73.0, control_risk=19.0,
        labels=['Hidden Short'],
    )
    close_msg = format_auto_trade_close(
        'NILUSDT', signal_id=43, status='tp_hit',
        entry_price=0.05, exit_price=0.047,
        realized_pnl_usdt=3.6, side='SELL', margin_usdt=20.0,
        notional_usdt=60.0, leverage=3, error=None,
    )
    assert '做空' in open_msg
    assert '做空' in close_msg


def test_format_auto_trade_reject_lists_reasons():
    msg = format_auto_trade_reject(
        'NILUSDT', signal_id=42,
        reasons=['control_risk_too_high', 'buy_slippage_too_high'],
    )
    assert '拒单' in msg
    assert 'NILUSDT' in msg
    assert 'control_risk_too_high' in msg
    assert 'buy_slippage_too_high' in msg


def test_format_auto_trade_reject_handles_empty_reasons():
    msg = format_auto_trade_reject('NILUSDT', signal_id=None, reasons=[])
    assert '拒单' in msg
    assert '#-' in msg
