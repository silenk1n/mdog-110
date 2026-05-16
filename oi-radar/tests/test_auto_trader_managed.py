"""Tests for the managed-exit overlay introduced after the 2026-05-12
trade-edge analysis.

These cover the rules that the SL/TP-only evaluator can't express:

  - 15m failure exit (price drop or OI/CVD confluence)
  - 60m aging exit (OI retreat + no MFE)
  - software breakeven arm + breach
  - trailing arm + giveback close
  - MFE/MAE tracking across polls

The rules are intentionally off-by-default (every threshold = 0). The first
test locks that contract so any future regression that silently fires the
overlay on stale configs blows up here, not in production.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from auto_trader.risk import (
    AutoTraderConfig,
    TradeState,
    build_trade_context,
    evaluate_managed_exit,
)


def _cfg(**overrides) -> AutoTraderConfig:
    base = {
        "enabled": True,
        "dry_run": True,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "leverage": 3,
        "position_margin_usdt": 20.0,
        "min_opportunity": 60.0,
        "max_control_risk": 55.0,
        "max_short_build_risk": 50.0,
        "min_position_safety": 60.0,
        "max_slippage_buy_pct": 3.0,
        "max_entry_chase_pct": 0.5,
        "one_symbol_cooldown_hours": 24,
        "max_hold_hours": 24,
        "daily_loss_stop_usdt": 0.0,
        "weekly_loss_stop_usdt": 0.0,
        "consecutive_loss_stop": 0,
        "stale_bar_minutes": 15.0,
    }
    base.update(overrides)
    return AutoTraderConfig.from_mapping(base)


def _trade(**overrides) -> TradeState:
    data = {
        "trade_id": 7,
        "symbol": "NILUSDT",
        "side": "BUY",
        "entry_price": 0.05,
        "stop_loss_price": 0.048,
        "take_profit_price": 0.053,
        "opened_at": datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc),
        "quantity": 1200.0,
    }
    data.update(overrides)
    return TradeState(**data)


def _ctx(trade: TradeState, *, age_minutes: float, price: float,
         oi_pct: float | None = None, cvd: float | None = None,
         high: float | None = None, low: float | None = None):
    """Build a TradeContext via the production helper so we test the same
    MFE/MAE math callers see at runtime."""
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


def test_overlay_is_off_by_default():
    """With all thresholds = 0, the evaluator must never fire — that's the
    "ship this PR without changing behavior" contract."""
    cfg = _cfg()
    trade = _trade()
    ctx = _ctx(trade, age_minutes=120, price=0.045, oi_pct=-10.0, cvd=-9999.0)

    result = evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is None
    assert result.actions == ()


def test_early_exit_fires_on_price_drop_after_window():
    cfg = _cfg(early_exit_minutes=15, early_exit_price_drop_pct=1.0)
    trade = _trade()
    # Just past the 15m window, price down 1.2% — the SL group's median
    # 15m drop was -0.61%, so 1.0% is comfortably inside SL distance but
    # decisive enough to abort early.
    ctx = _ctx(trade, age_minutes=16, price=0.0494)

    result = evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is not None
    assert result.outcome.exit_reason == "early_price_fail"
    assert result.outcome.status == "managed_exit"


def test_early_exit_does_not_fire_inside_the_window():
    """Before early_exit_minutes elapses, normal post-fill noise must not
    abort the trade — otherwise we'd cut every entry with a one-bar wick."""
    cfg = _cfg(early_exit_minutes=15, early_exit_price_drop_pct=1.0)
    trade = _trade()
    ctx = _ctx(trade, age_minutes=10, price=0.0494)

    result = evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is None


def test_early_exit_oi_cvd_requires_both_signals():
    """OI alone is not enough; CVD alone is not enough. The point of the
    confluence rule is to catch the SL pattern from the analysis where OI
    retreats AND sellers take over — either signal alone is too noisy."""
    cfg = _cfg(early_exit_minutes=15, early_exit_oi_drop_pct=1.0)
    trade = _trade()

    only_oi = _ctx(trade, age_minutes=20, price=0.0501, oi_pct=-1.5, cvd=1.0)
    only_cvd = _ctx(trade, age_minutes=20, price=0.0501, oi_pct=0.5, cvd=-1.0)
    both = _ctx(trade, age_minutes=20, price=0.0501, oi_pct=-1.5, cvd=-1.0)

    assert evaluate_managed_exit(trade, ctx=only_oi, cfg=cfg).outcome is None
    assert evaluate_managed_exit(trade, ctx=only_cvd, cfg=cfg).outcome is None
    fired = evaluate_managed_exit(trade, ctx=both, cfg=cfg)
    assert fired.outcome is not None
    assert fired.outcome.exit_reason == "early_oi_cvd_fail"


def test_early_exit_oi_pct_none_is_treated_as_no_signal():
    """When OI coverage is missing for a symbol, the OI/CVD branch must
    silently skip — falling back to price-only protection. The alternative
    (firing on None) would close every paper trade on illiquid alts."""
    cfg = _cfg(early_exit_minutes=15, early_exit_oi_drop_pct=1.0)
    trade = _trade()
    ctx = _ctx(trade, age_minutes=20, price=0.0501, oi_pct=None, cvd=-1.0)

    assert evaluate_managed_exit(trade, ctx=ctx, cfg=cfg).outcome is None


def test_aging_exit_fires_when_oi_leaks_and_price_is_flat():
    cfg = _cfg(
        aging_exit_minutes=60,
        aging_exit_oi_drop_pct=1.0,
        aging_exit_mfe_floor_pct=2.0,
    )
    # current price slightly negative (no MFE), OI retreated meaningfully —
    # the canonical "dragging out a loss" shape from SL median hold=142m.
    trade = _trade()
    ctx = _ctx(trade, age_minutes=65, price=0.0498, oi_pct=-3.0)

    result = evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is not None
    assert result.outcome.exit_reason == "aging_no_follow"


def test_aging_exit_skipped_when_oi_is_still_expanding():
    """A 60m hold with OI still growing is exactly the TP pattern in the
    analysis — must not be cut early. Same MFE-zero state, different OI."""
    cfg = _cfg(
        aging_exit_minutes=60,
        aging_exit_oi_drop_pct=1.0,
        aging_exit_mfe_floor_pct=2.0,
    )
    trade = _trade()
    ctx = _ctx(trade, age_minutes=65, price=0.0498, oi_pct=+5.0)

    result = evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)

    assert result.outcome is None


def test_breakeven_arms_then_exits_on_breach():
    """Two-pass behavior: first pass at MFE +3.5% arms breakeven; second
    pass once price falls back to entry exits at managed_exit. This is the
    fix for BANANAS31USDT (MFE +5.68% → SL) class of trades."""
    cfg = _cfg(breakeven_arm_mfe_pct=3.0)
    trade = _trade()
    arming_ctx = _ctx(trade, age_minutes=20, price=0.0518)  # +3.6%

    arm = evaluate_managed_exit(trade, ctx=arming_ctx, cfg=cfg)
    assert arm.outcome is None
    assert any(a.kind == "breakeven_arm" for a in arm.actions)

    # Persist the armed state into the next pass and let price come back.
    armed_trade = _trade(
        breakeven_armed=True,
        max_favorable_pct=arm.new_max_favorable_pct,
    )
    breach_ctx = _ctx(armed_trade, age_minutes=40, price=0.0499)  # -0.2%

    breach = evaluate_managed_exit(armed_trade, ctx=breach_ctx, cfg=cfg)
    assert breach.outcome is not None
    assert breach.outcome.exit_reason == "breakeven_stop"


def test_trail_arms_then_exits_on_giveback():
    cfg = _cfg(trail_arm_mfe_pct=5.0, trail_giveback_pct=2.0)
    trade = _trade()
    arming_ctx = _ctx(trade, age_minutes=30, price=0.05275)  # +5.5%

    arm = evaluate_managed_exit(trade, ctx=arming_ctx, cfg=cfg)
    assert any(a.kind == "trail_arm" for a in arm.actions)
    trail_action = next(a for a in arm.actions if a.kind == "trail_arm")
    # +5.5% peak minus 2.0% giveback => arm at +3.5%.
    assert trail_action.new_stop_pct == pytest.approx(3.5)

    armed_trade = _trade(
        trail_armed=True,
        trail_peak_pct=arm.new_max_favorable_pct,
        max_favorable_pct=arm.new_max_favorable_pct,
    )
    # Drop from peak 5.5% down to 3.2% — giveback 2.3% > 2.0%, so close.
    breach_ctx = _ctx(armed_trade, age_minutes=45, price=0.0516)

    breach = evaluate_managed_exit(armed_trade, ctx=breach_ctx, cfg=cfg)
    assert breach.outcome is not None
    assert breach.outcome.exit_reason == "trail_giveback"


def test_trail_partial_close_fraction_does_not_emit_unimplemented_action():
    """Partial close is not implemented yet. A non-zero config value must not
    mark the row as partial_closed without placing a real reducing order."""
    cfg = _cfg(
        trail_arm_mfe_pct=5.0,
        trail_giveback_pct=2.0,
        trail_partial_close_fraction=0.5,
    )
    trade = _trade()
    arming_ctx = _ctx(trade, age_minutes=30, price=0.05275)

    result = evaluate_managed_exit(trade, ctx=arming_ctx, cfg=cfg)

    assert any(a.kind == "trail_arm" for a in result.actions)
    assert all(a.kind != "partial_close" for a in result.actions)


def test_mfe_mae_tracking_is_monotonic_across_polls():
    """MFE only grows; MAE only shrinks. The evaluator must not 'reset' on
    a quiet bar that prints between the peak and the next poll — otherwise
    the trail-arm threshold would re-trigger forever."""
    cfg = _cfg(trail_arm_mfe_pct=5.0, trail_giveback_pct=2.0)
    trade = _trade(max_favorable_pct=6.0, max_adverse_pct=-1.2)

    # Current bar is quiet at entry, but stored MFE is +6%. Builder must
    # preserve the +6% peak.
    ctx = _ctx(trade, age_minutes=30, price=0.05)

    result = evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)
    assert result.new_max_favorable_pct == 6.0
    assert result.new_max_adverse_pct == -1.2


def test_chase_tier_high_uses_high_tier_ceiling():
    """Score-tiered chase: opportunity >= high_tier_opportunity gets the
    permissive ceiling. Locks the contract that scoring at 70+ keeps the
    fast-track behavior the strategy already relies on."""
    cfg = _cfg(
        max_entry_chase_pct=0.5,
        chase_pct_high_tier=0.5,
        chase_pct_mid_tier=0.2,
        high_tier_opportunity=70.0,
    )
    assert cfg.chase_pct_for(82.0) == 0.5


def test_chase_tier_mid_uses_tighter_ceiling():
    """The 60-69 band — where the analysis shows entries only win when
    they're close to signal price — must use the tighter ceiling."""
    cfg = _cfg(
        max_entry_chase_pct=0.5,
        chase_pct_high_tier=0.5,
        chase_pct_mid_tier=0.2,
        high_tier_opportunity=70.0,
    )
    assert cfg.chase_pct_for(64.0) == 0.2


def test_legacy_chase_config_keeps_single_value():
    """Configs that have not been updated still parse: both tiers default
    to max_entry_chase_pct so behavior is identical to pre-PR."""
    cfg = _cfg(max_entry_chase_pct=0.5)
    assert cfg.chase_pct_for(64.0) == cfg.chase_pct_for(82.0) == 0.5
