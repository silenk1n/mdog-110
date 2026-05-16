"""Phase A2 short-side sandbox + relaxation coverage.

Three concerns:
  - accepted_short_signal_types whitelist replaces the strict
    signal_type=='hidden_short' check.
  - max_open_shorts / daily_loss_stop_usdt_short / position_margin_usdt_short
    / max_entry_chase_pct_short act as per-side overrides that 0=inherit.
  - chase_pct_for(side='SELL') picks the short override when set.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from auto_trader.risk import (
    AutoTraderConfig,
    SignalSnapshot,
    _coerce_short_signal_types,
    build_trade_plan,
    should_open_signal,
)


def _short_cfg(**overrides) -> AutoTraderConfig:
    data = {
        "enabled": True,
        "dry_run": False,
        "enable_short": True,
        "position_margin_usdt": 20,
        "leverage": 3,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "max_open_trades": 5,
        "min_opportunity": 60.0,
        "min_short_risk": 50.0,
        "max_short_opportunity": 60.0,
        "max_control_risk": 70.0,
        "max_slippage_sell_pct": 5.0,
    }
    data.update(overrides)
    return AutoTraderConfig.from_mapping(data)


def _short_signal(**overrides) -> SignalSnapshot:
    data = {
        "signal_id": 42,
        "symbol": "NILUSDT",
        "transition": "watching->risk_alert",
        "signal_type": "hidden_short",
        "status": "risk_alert",
        "signal_ts": datetime(2026, 5, 14, 5, tzinfo=timezone.utc),
        "entry_price": 0.05,
        "latest_price": 0.05,
        "opportunity": 30.0,
        "short_build_risk": 70.0,
        "control_risk": 25.0,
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
        "open_short_trade_count": 0,
        "daily_short_realized_pnl": 0.0,
    }
    data.update(overrides)
    return SignalSnapshot(**data)


# ---------------------------------------------------------------------------
# _coerce_short_signal_types
# ---------------------------------------------------------------------------

def test_coerce_short_signal_types_defaults_to_hidden_short_only():
    """None / empty / [] all collapse to the legacy ("hidden_short",) so
    existing configs are behavior-neutral after upgrade."""
    assert _coerce_short_signal_types(None) == ("hidden_short",)
    assert _coerce_short_signal_types("") == ("hidden_short",)
    assert _coerce_short_signal_types([]) == ("hidden_short",)
    assert _coerce_short_signal_types(()) == ("hidden_short",)


def test_coerce_short_signal_types_accepts_list_and_csv():
    assert _coerce_short_signal_types(
        ["hidden_short", "control_risk"]
    ) == ("hidden_short", "control_risk")
    assert _coerce_short_signal_types(
        "hidden_short, control_risk"
    ) == ("hidden_short", "control_risk")


def test_coerce_short_signal_types_dedupes_and_preserves_order():
    """Operator-specified priority order is kept; duplicates dropped."""
    assert _coerce_short_signal_types(
        ["control_risk", "hidden_short", "control_risk"]
    ) == ("control_risk", "hidden_short")


# ---------------------------------------------------------------------------
# Whitelist replaces strict signal_type check
# ---------------------------------------------------------------------------

def test_default_short_whitelist_still_blocks_control_risk():
    # scorer state_machine emits control_risk only when sbr < 55 (the
    # watching_to_risk_sbr threshold), so a realistic control_risk
    # signal has sbr ~ 35. With the default whitelist it must be
    # rejected on the type gate.
    cfg = _short_cfg()  # accepted_short_signal_types defaults to ("hidden_short",)
    signal = _short_signal(signal_type="control_risk", short_build_risk=35.0)

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is False
    assert "short_signal_type_not_accepted:control_risk" in decision.reasons


def test_widening_whitelist_without_sbr_override_still_blocks_real_control_risk():
    """Codex review of PR #29: widening accepted_short_signal_types
    alone is unreachable because state_machine guarantees
    control_risk sbr < 55, and the single min_short_risk gate
    rejects anything below it. Without the per-type sbr override,
    the operator THINKS they enabled control_risk shorts but the
    gate keeps blocking on `short_risk_too_low`. Lock this in so a
    future regression that re-couples the gate is loud."""
    cfg = _short_cfg(
        accepted_short_signal_types=["hidden_short", "control_risk"],
        min_short_risk=50.0,  # below state_machine's 55 ceiling
    )
    realistic_signal = _short_signal(
        signal_type="control_risk",
        short_build_risk=35.0,  # what state_machine actually emits
    )
    decision = should_open_signal(realistic_signal, cfg)
    assert decision.allowed is False
    assert "short_risk_too_low" in decision.reasons
    # type gate passes — the relaxation is wired correctly, only the
    # sbr floor is biting.
    assert all(
        not r.startswith("short_signal_type_not_accepted")
        for r in decision.reasons
    )


def test_widening_whitelist_with_per_type_override_admits_control_risk():
    """The full Phase A2 relaxation: type whitelist + per-type sbr
    override. control_risk sbr 35 now lands a SELL trade; the
    hidden_short side keeps its higher 60 floor independently."""
    cfg = _short_cfg(
        accepted_short_signal_types=["hidden_short", "control_risk"],
        min_short_risk=60.0,                          # hidden_short floor
        min_short_risk_overrides={"control_risk": 30.0},
    )
    realistic_signal = _short_signal(
        signal_type="control_risk",
        short_build_risk=35.0,                        # > control_risk override 30
        control_risk=25.0,                            # < max_control_risk
        opportunity=30.0,                             # < max_short_opportunity
    )
    decision = should_open_signal(realistic_signal, cfg)
    assert decision.allowed is True


def test_per_type_override_does_not_relax_hidden_short_floor():
    """Setting an override for control_risk must not bleed into
    hidden_short. A weak hidden_short (sbr 50) still fails the
    main 60 floor."""
    cfg = _short_cfg(
        accepted_short_signal_types=["hidden_short", "control_risk"],
        min_short_risk=60.0,
        min_short_risk_overrides={"control_risk": 30.0},
    )
    weak_hidden_short = _short_signal(
        signal_type="hidden_short", short_build_risk=50.0,
    )
    decision = should_open_signal(weak_hidden_short, cfg)
    assert "short_risk_too_low" in decision.reasons


def test_widening_whitelist_still_blocks_very_low_sbr_control_risk():
    """Real production control_risk distribution clusters at sbr 15-30.
    With the override at 30, signals below 30 must still be filtered;
    setting a non-trivial floor is the point of the override."""
    cfg = _short_cfg(
        accepted_short_signal_types=["hidden_short", "control_risk"],
        min_short_risk_overrides={"control_risk": 30.0},
    )
    too_weak = _short_signal(signal_type="control_risk", short_build_risk=20.0)

    decision = should_open_signal(too_weak, cfg)
    assert "short_risk_too_low" in decision.reasons


# ---------------------------------------------------------------------------
# Per-side breakers (max_open_shorts, daily_loss_stop_usdt_short)
# ---------------------------------------------------------------------------

def test_max_open_shorts_blocks_when_count_reached():
    cfg = _short_cfg(max_open_shorts=1)
    signal = _short_signal(open_short_trade_count=1, open_trade_count=2)

    decision = should_open_signal(signal, cfg)
    assert "max_open_shorts_reached" in decision.reasons


def test_max_open_shorts_zero_inherits_portfolio_cap():
    """0 = inherit; an open SELL does not block when portfolio cap
    still has room."""
    cfg = _short_cfg(max_open_shorts=0, max_open_trades=5)
    signal = _short_signal(open_short_trade_count=3, open_trade_count=3)

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is True
    assert all("max_open_shorts" not in r for r in decision.reasons)


def test_daily_loss_stop_usdt_short_independent_from_long():
    """Short daily loss past threshold trips the short breaker without
    halting longs — the portfolio-wide daily_loss_stop_usdt is untouched."""
    cfg = _short_cfg(daily_loss_stop_usdt_short=10.0, daily_loss_stop_usdt=0)
    signal = _short_signal(daily_short_realized_pnl=-11.0)

    decision = should_open_signal(signal, cfg)
    assert "daily_short_loss_stop" in decision.reasons


def test_daily_loss_stop_usdt_short_zero_disables_breaker():
    cfg = _short_cfg(daily_loss_stop_usdt_short=0.0)
    signal = _short_signal(daily_short_realized_pnl=-100.0)

    decision = should_open_signal(signal, cfg)
    assert all("daily_short_loss_stop" not in r for r in decision.reasons)


# ---------------------------------------------------------------------------
# Per-side margin override (position_margin_usdt_short)
# ---------------------------------------------------------------------------

def test_short_margin_override_uses_half_size():
    """SELL trade with position_margin_usdt_short=10 sizes to half the
    long notional. Long-side trades unaffected."""
    cfg = _short_cfg(
        position_margin_usdt=20,
        position_margin_usdt_short=10,
        leverage=3,
    )
    plan = build_trade_plan(_short_signal(), cfg)
    assert plan.notional_usdt == pytest.approx(30.0)  # 10 * 3
    assert plan.margin_usdt == pytest.approx(10.0)


def test_short_margin_override_zero_inherits_long_margin():
    cfg = _short_cfg(
        position_margin_usdt=20,
        position_margin_usdt_short=0,
        leverage=3,
    )
    plan = build_trade_plan(_short_signal(), cfg)
    assert plan.notional_usdt == pytest.approx(60.0)


def test_short_margin_override_does_not_change_long_sizing():
    """Override is per-side: BUY trades use position_margin_usdt only."""
    cfg = _short_cfg(
        position_margin_usdt=20,
        position_margin_usdt_short=10,
        leverage=3,
    )
    buy_signal = _short_signal(
        transition="watching->candidate",
        signal_type="opportunity",
        status="candidate",
        opportunity=72.0,
    )
    plan = build_trade_plan(buy_signal, cfg)
    assert plan.notional_usdt == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# Per-side chase override (max_entry_chase_pct_short)
# ---------------------------------------------------------------------------

def test_chase_pct_for_short_override_overrides_tier():
    cfg = _short_cfg(
        max_entry_chase_pct=0.5,
        chase_pct_high_tier=0.5,
        chase_pct_mid_tier=0.5,
        max_entry_chase_pct_short=0.2,
    )
    # SELL with high opp would get 0.5 from the tier, but the short
    # override pins it to 0.2.
    assert cfg.chase_pct_for(80.0, "SELL") == 0.2
    # BUY still gets the tier value.
    assert cfg.chase_pct_for(80.0, "BUY") == 0.5


def test_chase_pct_for_short_override_zero_inherits():
    cfg = _short_cfg(
        max_entry_chase_pct=0.5,
        chase_pct_high_tier=0.4,
        chase_pct_mid_tier=0.2,
        max_entry_chase_pct_short=0,
        high_tier_opportunity=70,
    )
    # SELL falls back to the tier ceiling (BUY-style).
    assert cfg.chase_pct_for(80.0, "SELL") == 0.4
    assert cfg.chase_pct_for(50.0, "SELL") == 0.2


# ---------------------------------------------------------------------------
# Default-neutrality: nothing changes for legacy configs
# ---------------------------------------------------------------------------

def test_legacy_short_config_behavior_unchanged():
    """A SELL signal that would have opened a year ago still opens with
    all the new knobs at their defaults. Guards against accidentally
    breaking the existing path by tightening defaults."""
    cfg = _short_cfg()  # all sandbox knobs at 0/default
    signal = _short_signal()

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is True
