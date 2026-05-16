"""Tests for evaluate_managed_exit_short — the inverted-OI mirror of the
long managed-exit overlay.

Two-axis matrix vs the long suite:

  - Direction inversion: short failures are OI/price rising (not falling)
    and CVD turning net-buyer (not net-seller).
  - Profit semantics: TradeContext exposes profit-based current_pct so
    drawdown / breakeven / trail comparisons mirror the long evaluator
    without needing extra sign juggling.

Like the long suite, every threshold defaults to 0 so the contract is
"shipping this PR does not change short behavior unless an overlay opts
in." The first test locks that — any future regression that silently
fires the overlay on stale shorts configs blows up here.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from auto_trader.risk import (
    AutoTraderConfig,
    TradeState,
    build_trade_context,
    evaluate_managed_exit_short,
)


def _cfg(**overrides) -> AutoTraderConfig:
    base = {
        "enabled": True,
        "dry_run": True,
        "enable_short": True,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "leverage": 3,
        "position_margin_usdt": 20.0,
        "min_opportunity": 60.0,
        "max_control_risk": 55.0,
        "max_short_build_risk": 50.0,
        "max_short_opportunity": 50.0,
        "min_position_safety": 60.0,
        "max_slippage_buy_pct": 3.0,
        "max_slippage_sell_pct": 3.0,
        "max_entry_chase_pct": 0.5,
        "one_symbol_cooldown_hours": 24,
        "max_hold_hours": 24,
        "min_short_risk": 60.0,
        "min_control_risk": 999.0,
        "daily_loss_stop_usdt": 0.0,
        "weekly_loss_stop_usdt": 0.0,
        "consecutive_loss_stop": 0,
        "stale_bar_minutes": 15.0,
    }
    base.update(overrides)
    return AutoTraderConfig.from_mapping(base)


def _trade(**overrides) -> TradeState:
    data = {
        "trade_id": 17,
        "symbol": "NILUSDT",
        "side": "SELL",
        "entry_price": 1.0,
        "stop_loss_price": 1.04,
        "take_profit_price": 0.94,
        "opened_at": datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc),
        "quantity": 60.0,
    }
    data.update(overrides)
    return TradeState(**data)


def _ctx(trade: TradeState, *, age_minutes: float, price: float,
         oi_pct: float | None = None, cvd: float | None = None,
         high: float | None = None, low: float | None = None):
    """Build a profit-based TradeContext via the production helper so the
    same MFE/MAE math callers see at runtime is exercised here."""
    now = trade.opened_at + timedelta(minutes=age_minutes)
    return build_trade_context(
        trade,
        now_ts=now,
        current_price=price,
        bar_high=high if high is not None else max(price, trade.entry_price),
        bar_low=low if low is not None else min(price, trade.entry_price),
        oi_pct_since_open=oi_pct,
        cvd_since_open=cvd,
    )


def test_long_evaluator_rejects_short_trades():
    """evaluate_managed_exit must refuse to manage a SELL trade — the OI
    follow-through assumption is inverted. The caller in main.py dispatches
    by trade.side, so an accidental call here is a programming error."""
    from auto_trader.risk import evaluate_managed_exit
    cfg = _cfg()
    trade = _trade()
    ctx = _ctx(trade, age_minutes=30, price=1.0)
    with pytest.raises(ValueError, match="evaluate_managed_exit_short"):
        evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)


def test_short_evaluator_rejects_long_trades():
    """Mirror: evaluate_managed_exit_short refuses BUY trades."""
    cfg = _cfg()
    trade = _trade(side="BUY", entry_price=0.05,
                   stop_loss_price=0.048, take_profit_price=0.053)
    ctx = _ctx(trade, age_minutes=30, price=0.05)
    with pytest.raises(ValueError, match="evaluate_managed_exit"):
        evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)


def test_overlay_is_off_by_default_for_shorts():
    """With every _short threshold = 0, the evaluator must not fire — same
    safety contract as the long overlay."""
    cfg = _cfg()
    trade = _trade()
    # Price punched up 3% (catastrophic for a short), OI also pumping, CVD
    # net buyer: every direction is "trade going wrong" and yet the
    # overlay must stay silent until thresholds are explicitly set.
    ctx = _ctx(trade, age_minutes=120, price=1.03, oi_pct=10.0, cvd=9999.0)

    result = evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is None
    assert result.actions == ()


def test_short_early_exit_fires_on_price_rise_after_window():
    """Inverse of long early_price_fail: price rising past the threshold
    means the short is bleeding. Threshold is in "drawdown%" so the same
    1.0 value the long side uses gets the same magnitude of protection."""
    cfg = _cfg(early_exit_minutes_short=15, early_exit_price_rise_pct=1.0)
    trade = _trade()
    # 16m in, price up 1.2% — past the early_exit_price_rise_pct=1.0 line.
    ctx = _ctx(trade, age_minutes=16, price=1.012)

    result = evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is not None
    assert result.outcome.exit_reason == "early_price_fail"
    assert result.outcome.status == "managed_exit"


def test_short_early_exit_does_not_fire_inside_window():
    """Before early_exit_minutes_short elapses, a 1.2% rise must NOT abort
    — post-fill wicks would otherwise close every short on entry noise."""
    cfg = _cfg(early_exit_minutes_short=15, early_exit_price_rise_pct=1.0)
    trade = _trade()
    ctx = _ctx(trade, age_minutes=10, price=1.012)

    result = evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is None


def test_short_early_exit_oi_cvd_requires_both_signals():
    """OI alone or CVD alone is not enough. The confluence rule catches the
    failed-distribution pattern: OI keeps climbing AND buyers take over.
    Either signal alone would close on noise."""
    cfg = _cfg(early_exit_minutes_short=15, early_exit_oi_rise_pct=1.0)
    trade = _trade()

    only_oi = _ctx(trade, age_minutes=20, price=0.999, oi_pct=1.5, cvd=-1.0)
    only_cvd = _ctx(trade, age_minutes=20, price=0.999, oi_pct=-0.5, cvd=1.0)
    both = _ctx(trade, age_minutes=20, price=0.999, oi_pct=1.5, cvd=1.0)

    assert evaluate_managed_exit_short(trade, ctx=only_oi, cfg=cfg).outcome is None
    assert evaluate_managed_exit_short(trade, ctx=only_cvd, cfg=cfg).outcome is None
    fired = evaluate_managed_exit_short(trade, ctx=both, cfg=cfg)
    assert fired.outcome is not None
    assert fired.outcome.exit_reason == "early_oi_cvd_fail"


def test_short_early_exit_oi_pct_none_is_treated_as_no_signal():
    """Missing OI coverage must skip the OI/CVD branch silently — fallback
    to price-only protection. Otherwise illiquid alts (where OI is often
    NULL) close on every poll."""
    cfg = _cfg(early_exit_minutes_short=15, early_exit_oi_rise_pct=1.0)
    trade = _trade()
    ctx = _ctx(trade, age_minutes=20, price=0.999, oi_pct=None, cvd=1.0)

    assert evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg).outcome is None


def test_short_aging_exit_fires_when_oi_keeps_rising_and_no_payout():
    """Aging analog: 60m in, the short hasn't paid out (profit <= 0) AND OI
    failed to deflate — it kept rising past `aging_exit_oi_rise_pct`. This
    catches the distribution-being-eaten shape on the short side."""
    cfg = _cfg(
        aging_exit_minutes_short=60,
        aging_exit_oi_rise_pct=1.0,
        aging_exit_mfe_floor_pct_short=2.0,
    )
    trade = _trade()
    # 65m in, price slightly above entry (profit < 0), OI up 3% (failed
    # deflation). Exact mirror of the long "aging_no_follow" pattern.
    ctx = _ctx(trade, age_minutes=65, price=1.002, oi_pct=3.0)

    result = evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is not None
    assert result.outcome.exit_reason == "aging_no_follow"


def test_short_aging_exit_skipped_when_oi_is_deflating():
    """A 60m hold with OI shrinking is the canonical TP setup for a short
    — must not be cut. Same flat-profit state but inverted OI."""
    cfg = _cfg(
        aging_exit_minutes_short=60,
        aging_exit_oi_rise_pct=1.0,
        aging_exit_mfe_floor_pct_short=2.0,
    )
    trade = _trade()
    ctx = _ctx(trade, age_minutes=65, price=1.002, oi_pct=-5.0)

    result = evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is None


def test_short_breakeven_arms_then_exits_on_breach():
    """Two-pass behavior: MFE +3.5% (price down 3.5% from entry) arms
    breakeven; price comes back to entry and exits at managed_exit."""
    cfg = _cfg(breakeven_arm_mfe_pct_short=3.0)
    trade = _trade()
    # Price 0.964 = profit +3.6% for short at entry 1.0
    arming_ctx = _ctx(trade, age_minutes=20, price=0.964)

    arm = evaluate_managed_exit_short(trade, ctx=arming_ctx, cfg=cfg)
    assert arm.outcome is None
    assert any(a.kind == "breakeven_arm" for a in arm.actions)

    armed_trade = _trade(
        breakeven_armed=True,
        max_favorable_pct=arm.new_max_favorable_pct,
    )
    # Price 1.002 = profit -0.2% for short
    breach_ctx = _ctx(armed_trade, age_minutes=40, price=1.002)

    breach = evaluate_managed_exit_short(armed_trade, ctx=breach_ctx, cfg=cfg)
    assert breach.outcome is not None
    assert breach.outcome.exit_reason == "breakeven_stop"


def test_short_trail_arms_then_exits_on_giveback():
    """Same trail logic as longs, keyed off `_short` config. Peak profit
    +5.5% (price down 5.5% from entry), giveback 2.0% trigger."""
    cfg = _cfg(trail_arm_mfe_pct_short=5.0, trail_giveback_pct_short=2.0)
    trade = _trade()
    # Profit +5.5% for short at entry 1.0 means price 0.945
    arming_ctx = _ctx(trade, age_minutes=30, price=0.945)

    arm = evaluate_managed_exit_short(trade, ctx=arming_ctx, cfg=cfg)
    assert any(a.kind == "trail_arm" for a in arm.actions)
    trail_action = next(a for a in arm.actions if a.kind == "trail_arm")
    assert trail_action.new_stop_pct == pytest.approx(3.5)

    armed_trade = _trade(
        trail_armed=True,
        trail_peak_pct=arm.new_max_favorable_pct,
        max_favorable_pct=arm.new_max_favorable_pct,
    )
    # Pulled back from +5.5% peak to +3.2% — giveback 2.3% > 2.0%, close.
    # Profit +3.2% means price 0.968.
    breach_ctx = _ctx(armed_trade, age_minutes=45, price=0.968)

    breach = evaluate_managed_exit_short(armed_trade, ctx=breach_ctx, cfg=cfg)
    assert breach.outcome is not None
    assert breach.outcome.exit_reason == "trail_giveback"


def test_short_trail_partial_close_fraction_does_not_emit_unimplemented_action():
    """Partial close is not implemented for shorts either; a non-zero
    fraction must not mark the row as partial_closed without a real fill."""
    cfg = _cfg(
        trail_arm_mfe_pct_short=5.0,
        trail_giveback_pct_short=2.0,
        trail_partial_close_fraction_short=0.5,
    )
    trade = _trade()
    arming_ctx = _ctx(trade, age_minutes=30, price=0.945)

    result = evaluate_managed_exit_short(trade, ctx=arming_ctx, cfg=cfg)

    assert any(a.kind == "trail_arm" for a in result.actions)
    assert all(a.kind != "partial_close" for a in result.actions)


def test_short_mfe_mae_tracking_uses_profit_semantics():
    """For a short, MFE grows when *price falls* (favorable). The builder
    must sign-flip so a +6% stored MFE survives a quiet bar at entry —
    otherwise breakeven/trail would dis-arm between polls."""
    cfg = _cfg(trail_arm_mfe_pct_short=5.0, trail_giveback_pct_short=2.0)
    trade = _trade(max_favorable_pct=6.0, max_adverse_pct=-1.2)

    # Current bar is quiet at entry, but stored MFE is +6%. Builder must
    # preserve the +6% peak.
    ctx = _ctx(trade, age_minutes=30, price=1.0)

    result = evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)
    assert result.new_max_favorable_pct == 6.0
    assert result.new_max_adverse_pct == -1.2


def test_short_build_trade_context_sign_flips_for_bar_extremes():
    """Per-bar high/low must be sign-flipped before being folded into MFE.
    A bar with high=1.04 (bad for short) and low=0.96 (good for short)
    contributes adverse_pct=-4.0% and favorable_pct=+4.0% — the opposite
    of how the long evaluator interprets the same numbers.
    """
    trade = _trade()
    now = trade.opened_at + timedelta(minutes=10)
    ctx = build_trade_context(
        trade,
        now_ts=now,
        current_price=1.0,
        bar_high=1.04,
        bar_low=0.96,
        oi_pct_since_open=0.0,
        cvd_since_open=0.0,
    )
    assert ctx.current_pct == pytest.approx(0.0)
    # +4% favorable, -4% adverse — both flipped from the raw bar pcts.
    assert ctx.new_max_favorable_pct == pytest.approx(4.0)
    assert ctx.new_max_adverse_pct == pytest.approx(-4.0)
