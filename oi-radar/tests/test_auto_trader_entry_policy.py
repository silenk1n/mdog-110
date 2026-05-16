"""Coverage for the P1 entry-policy bundle:
  - Session filter (blocked_hours_utc)
  - Volatility-adaptive sizing (vol_adaptive_sizing_enabled + ATR-like floor)
  - Score-tier notional multipliers
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from auto_trader.risk import (
    AutoTraderConfig,
    SignalSnapshot,
    _coerce_hour_tuple,
    build_trade_plan,
    should_open_signal,
)


def _cfg(**overrides) -> AutoTraderConfig:
    data = {
        "enabled": True,
        "dry_run": False,
        "position_margin_usdt": 20,
        "leverage": 3,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "max_open_trades": 5,
        "min_opportunity": 60.0,
        "min_short_risk": 60.0,
    }
    data.update(overrides)
    return AutoTraderConfig.from_mapping(data)


def _signal(**overrides) -> SignalSnapshot:
    data = {
        "signal_id": 42,
        "symbol": "NILUSDT",
        "transition": "watching->candidate",
        "signal_type": "opportunity",
        "status": "candidate",
        "signal_ts": datetime(2026, 5, 14, 5, 0, tzinfo=timezone.utc),
        "entry_price": 0.05,
        "latest_price": 0.05,
        "opportunity": 76.0,
        "short_build_risk": 30.0,
        "control_risk": 20.0,
        "position_safety": 80.0,
        "slippage_buy_100k": 0.5,
        "slippage_sell_100k": 0.5,
        "has_active_risk_alert": False,
        "symbol_cooldown_active": False,
        "symbol_open_trade_active": False,
        "open_trade_count": 0,
        "daily_realized_pnl": 0.0,
        "weekly_realized_pnl": 0.0,
        "consecutive_losses": 0,
        "latest_bar_lag_minutes": 1.0,
        "avg_bar_range_pct_1h": 0.0,
        "signal_hour_utc": 5,
    }
    data.update(overrides)
    return SignalSnapshot(**data)


# ---------------------------------------------------------------------------
# _coerce_hour_tuple
# ---------------------------------------------------------------------------

def test_coerce_hour_tuple_accepts_list():
    assert _coerce_hour_tuple([12, 13, 14]) == (12, 13, 14)


def test_coerce_hour_tuple_accepts_csv_string():
    assert _coerce_hour_tuple("12,13,14") == (12, 13, 14)


def test_coerce_hour_tuple_drops_out_of_range_and_dedupes():
    """Typos should not crash production signal flow: 24, -1, 'x' silently drop."""
    assert _coerce_hour_tuple([12, 12, 24, -1, "x", 5]) == (5, 12)


def test_coerce_hour_tuple_empty_inputs():
    assert _coerce_hour_tuple(None) == ()
    assert _coerce_hour_tuple("") == ()
    assert _coerce_hour_tuple([]) == ()


# ---------------------------------------------------------------------------
# Session filter (P1.5)
# ---------------------------------------------------------------------------

def test_session_filter_blocks_signals_in_blocked_hours():
    """2026-05-15 audit: US 12-16 UTC was the loss-heavy window. Operator
    sets blocked_hours_utc = [12,13,14,15,16] and any signal arriving in
    those hours gets rejected with a specific reason."""
    cfg = _cfg(blocked_hours_utc=[12, 13, 14, 15, 16])
    signal = _signal(signal_hour_utc=13)

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is False
    assert any(r.startswith("blocked_hour_utc:13") for r in decision.reasons)


def test_session_filter_passes_signals_in_allowed_hours():
    cfg = _cfg(blocked_hours_utc=[12, 13, 14, 15, 16])
    signal = _signal(signal_hour_utc=5)  # Asia session, allowed

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is True


def test_session_filter_empty_list_is_legacy_behavior():
    cfg = _cfg()  # blocked_hours_utc defaults to ()
    signal = _signal(signal_hour_utc=13)

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is True


def test_session_filter_unknown_hour_is_not_blocked():
    """signal_hour_utc=-1 means "no timestamp available" — never block
    in that case; the filter is opt-in for clean signals only."""
    cfg = _cfg(blocked_hours_utc=[12, 13])
    signal = _signal(signal_hour_utc=-1)

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is True


def test_session_filter_also_blocks_short_signals():
    cfg = _cfg(
        enable_short=True,
        blocked_hours_utc=[12, 13],
        max_short_opportunity=80.0,
    )
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=30.0,
        short_build_risk=72.0,
        signal_hour_utc=12,
    )
    decision = should_open_signal(signal, cfg)
    assert any(r.startswith("blocked_hour_utc:") for r in decision.reasons)


# ---------------------------------------------------------------------------
# Vol-adaptive sizing (P1.4)
# ---------------------------------------------------------------------------

def test_vol_adaptive_disabled_keeps_legacy_fixed_sl():
    """Default behavior must be unchanged: stop_loss_pct=4 -> 4% SL,
    notional from position_margin_usdt * leverage."""
    cfg = _cfg()
    signal = _signal(avg_bar_range_pct_1h=1.4)  # would change SL if enabled

    plan = build_trade_plan(signal, cfg)
    assert plan.notional_usdt == 60.0  # 20 * 3
    assert plan.stop_loss_price == pytest.approx(0.05 * 0.96)  # 4% below entry
    assert plan.take_profit_price == pytest.approx(0.05 * 1.06)  # 6% above


def test_vol_adaptive_sizes_to_fixed_risk_per_trade():
    """With vol-adaptive on: SL distance becomes 2.5 * avg_bar_range_pct_1h,
    notional becomes risk_per_trade_usdt / (sl_pct/100). High-vol symbols
    get smaller notional; low-vol symbols get larger notional. Either way
    max_loss_usdt is bounded near risk_per_trade_usdt when no margin cap is configured."""
    cfg = _cfg(
        position_margin_usdt=0,
        vol_adaptive_sizing_enabled=True,
        risk_per_trade_usdt=4.5,
        vol_sl_multiplier=2.5,
        stop_loss_pct_floor=2.0,
        tp_to_sl_ratio=1.5,
        take_profit_pct_floor=3.0,
    )
    # bar range 1.4% -> sl = max(2.0, 2.5*1.4) = 3.5%
    signal = _signal(avg_bar_range_pct_1h=1.4)

    plan = build_trade_plan(signal, cfg)
    expected_sl_pct = 3.5
    expected_notional = 4.5 / (expected_sl_pct / 100)  # ~128.57
    assert plan.notional_usdt == pytest.approx(expected_notional, rel=1e-4)
    assert plan.stop_loss_price == pytest.approx(0.05 * (1 - expected_sl_pct / 100))
    # tp = max(3.0, 3.5 * 1.5) = 5.25
    assert plan.take_profit_price == pytest.approx(0.05 * (1 + 5.25 / 100))
    # Risk-equalized: max_loss_usdt close to risk_per_trade_usdt
    assert plan.max_loss_usdt == pytest.approx(4.5, abs=0.01)


def test_vol_adaptive_low_vol_symbol_uses_floor():
    """avg_bar_range_pct_1h=0.2 -> 2.5*0.2 = 0.5%, below floor 2.0.
    Effective SL = 2.0% (the floor)."""
    cfg = _cfg(
        position_margin_usdt=0,
        vol_adaptive_sizing_enabled=True,
        risk_per_trade_usdt=4.5,
        vol_sl_multiplier=2.5,
        stop_loss_pct_floor=2.0,
        tp_to_sl_ratio=1.5,
        take_profit_pct_floor=3.0,
    )
    signal = _signal(avg_bar_range_pct_1h=0.2)

    plan = build_trade_plan(signal, cfg)
    expected_notional = 4.5 / 0.02
    assert plan.notional_usdt == pytest.approx(expected_notional)
    assert plan.stop_loss_price == pytest.approx(0.05 * 0.98)


def test_tier_multiplier_still_differentiates_when_vol_cap_binds():
    """Regression: an earlier version of _resolve_notional ran
    `notional *= tier_mult` BEFORE the margin cap. On calm symbols
    where the cap binds, every tier collapsed to the same capped value
    (low/mid/high all → 60), silently disabling P1.6 in exactly the
    regime where the cap fires most often. Cap-first / tier-last
    keeps the tier semantics intact.
    """
    base = dict(
        position_margin_usdt=20,
        leverage=3,
        vol_adaptive_sizing_enabled=True,
        risk_per_trade_usdt=4.5,
        vol_sl_multiplier=2.5,
        stop_loss_pct_floor=2.0,
        take_profit_pct_floor=3.0,
        tp_to_sl_ratio=1.5,
        size_tier_high_opportunity=80,
        size_tier_mid_opportunity=70,
        size_tier_high_multiplier=1.0,
        size_tier_mid_multiplier=0.6,
        size_tier_low_multiplier=0.3,
    )
    cfg = _cfg(**base)
    # Calm symbol: vol-adaptive wants notional 4.5 / 0.02 = 225;
    # cap = 20 * 3 = 60. Cap binds for every tier.
    cap = 60.0
    cases = [
        (85.0, 1.0),  # high tier
        (75.0, 0.6),  # mid tier
        (65.0, 0.3),  # low tier
    ]
    seen_notional: set[float] = set()
    for opp, tier_mult in cases:
        plan = build_trade_plan(
            _signal(opportunity=opp, avg_bar_range_pct_1h=0.2), cfg,
        )
        expected = cap * tier_mult
        assert plan.notional_usdt == pytest.approx(expected), (
            f"opp={opp} tier={tier_mult}: got {plan.notional_usdt}, "
            f"want {expected}"
        )
        seen_notional.add(round(plan.notional_usdt, 4))
    # Three distinct tier multipliers must produce three distinct
    # notionals; if they collapse to one value, the cap-then-tier order
    # has regressed.
    assert len(seen_notional) == 3, (
        f"tier multiplier collapsed: distinct notionals={seen_notional}"
    )


def test_vol_adaptive_respects_position_margin_cap():
    """Vol-adaptive can ask for a large notional on calm symbols, but live
    risk must still respect the configured per-symbol margin budget.

    With position_margin_usdt=20 and leverage=3, final notional is capped at 60.
    """
    cfg = _cfg(
        position_margin_usdt=20,
        leverage=3,
        vol_adaptive_sizing_enabled=True,
        risk_per_trade_usdt=4.5,
        vol_sl_multiplier=2.5,
        stop_loss_pct_floor=2.0,
        tp_to_sl_ratio=1.5,
        take_profit_pct_floor=3.0,
    )
    signal = _signal(avg_bar_range_pct_1h=0.2)

    plan = build_trade_plan(signal, cfg)
    assert plan.notional_usdt == pytest.approx(60.0)
    assert plan.margin_usdt == pytest.approx(20.0)
    assert plan.max_loss_usdt == pytest.approx(1.2)


def test_vol_adaptive_missing_kline_data_degrades_to_floor():
    """avg_bar_range_pct_1h=0 (no recent kline data) must not divide by
    zero or pick nonsense values; falls back to the floor."""
    cfg = _cfg(
        vol_adaptive_sizing_enabled=True,
        risk_per_trade_usdt=4.5,
        stop_loss_pct_floor=2.0,
        take_profit_pct_floor=3.0,
        tp_to_sl_ratio=1.5,
    )
    signal = _signal(avg_bar_range_pct_1h=0.0)

    plan = build_trade_plan(signal, cfg)
    assert plan.stop_loss_price == pytest.approx(0.05 * 0.98)  # 2.0% floor
    assert plan.take_profit_price == pytest.approx(0.05 * 1.03)  # 3.0% floor


def test_vol_adaptive_short_side_uses_override_when_set():
    """Operator can pin short SL/TP at a specific value while letting
    long flex with vol. stop_loss_pct_short=3.0 wins over the vol formula."""
    cfg = _cfg(
        enable_short=True,
        vol_adaptive_sizing_enabled=True,
        risk_per_trade_usdt=4.5,
        vol_sl_multiplier=2.5,
        stop_loss_pct_floor=2.0,
        stop_loss_pct_short=3.0,
        take_profit_pct_short=5.0,
        max_short_opportunity=80.0,
    )
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=20.0,
        short_build_risk=72.0,
        avg_bar_range_pct_1h=4.0,  # would give sl=10% via formula
    )
    plan = build_trade_plan(signal, cfg)
    # SHORT: stop loss is ABOVE entry. With override 3.0% pin.
    assert plan.stop_loss_price == pytest.approx(0.05 * 1.03)
    assert plan.take_profit_price == pytest.approx(0.05 * 0.95)


# ---------------------------------------------------------------------------
# Score-tier sizing (P1.6)
# ---------------------------------------------------------------------------

def test_tier_multiplier_high_at_or_above_threshold():
    cfg = _cfg(
        size_tier_high_opportunity=80,
        size_tier_mid_opportunity=70,
        size_tier_high_multiplier=1.0,
        size_tier_mid_multiplier=0.6,
        size_tier_low_multiplier=0.3,
    )
    assert cfg.tier_multiplier_for(85.0) == 1.0
    assert cfg.tier_multiplier_for(80.0) == 1.0


def test_tier_multiplier_mid_band():
    cfg = _cfg(
        size_tier_high_opportunity=80,
        size_tier_mid_opportunity=70,
        size_tier_high_multiplier=1.0,
        size_tier_mid_multiplier=0.6,
        size_tier_low_multiplier=0.3,
    )
    assert cfg.tier_multiplier_for(70.0) == 0.6
    assert cfg.tier_multiplier_for(75.0) == 0.6


def test_tier_multiplier_low_band():
    cfg = _cfg(
        size_tier_high_opportunity=80,
        size_tier_mid_opportunity=70,
        size_tier_high_multiplier=1.0,
        size_tier_mid_multiplier=0.6,
        size_tier_low_multiplier=0.3,
    )
    assert cfg.tier_multiplier_for(65.0) == 0.3


def test_tier_sizing_scales_notional_for_buy():
    cfg = _cfg(
        size_tier_high_opportunity=80,
        size_tier_mid_opportunity=70,
        size_tier_high_multiplier=1.0,
        size_tier_mid_multiplier=0.6,
        size_tier_low_multiplier=0.3,
    )
    # opportunity 65 -> low tier -> 0.3x
    plan = build_trade_plan(_signal(opportunity=65.0), cfg)
    assert plan.notional_usdt == pytest.approx(60.0 * 0.3)


def test_tier_sizing_uses_short_build_risk_for_short_side():
    """SELL trades key tier off short_build_risk, not opportunity."""
    cfg = _cfg(
        enable_short=True,
        max_short_opportunity=80.0,
        size_tier_high_opportunity=80,
        size_tier_mid_opportunity=70,
        size_tier_high_multiplier=1.0,
        size_tier_mid_multiplier=0.6,
        size_tier_low_multiplier=0.3,
    )
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=20.0,  # would be "low" if used for tier
        short_build_risk=85.0,  # but tier should key off this -> high
    )
    plan = build_trade_plan(signal, cfg)
    assert plan.notional_usdt == pytest.approx(60.0 * 1.0)


def test_tier_sizing_defaults_are_legacy_neutral():
    """All multipliers default to 1.0: signals at any tier get the
    same fixed-margin notional as before the feature shipped."""
    cfg = _cfg()
    for opp in (65.0, 75.0, 85.0):
        plan = build_trade_plan(_signal(opportunity=opp), cfg)
        assert plan.notional_usdt == 60.0
