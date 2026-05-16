from __future__ import annotations

from datetime import datetime, timedelta, timezone

from auto_trader.main import _entry_transition_allowed
from auto_trader.risk import (
    AutoTraderConfig,
    SignalSnapshot,
    TradeState,
    build_trade_plan,
    evaluate_paper_exit,
    should_open_signal,
)


def _cfg_data(**overrides):
    data = {
        "enabled": True,
        "dry_run": True,
        "account_equity_usdt": 600.0,
        "position_margin_usdt": 20.0,
        "position_notional_usdt": 0.0,
        "risk_per_trade_usdt": 4.5,
        "stop_loss_pct": 4.0,
        "take_profit_pct": 6.0,
        "leverage": 3,
        "max_open_trades": 5,
        "min_opportunity": 60.0,
        "max_control_risk": 55.0,
        "max_short_build_risk": 50.0,
        "max_short_opportunity": 50.0,
        "min_position_safety": 60.0,
        "max_slippage_buy_pct": 3.0,
        "max_slippage_sell_pct": 3.0,
        "max_entry_chase_pct": 0.5,
        "enable_short": False,
        "min_short_risk": 60.0,
        "min_control_risk": 60.0,
        "one_symbol_cooldown_hours": 24,
        "max_hold_hours": 24,
        "daily_loss_stop_usdt": 12.0,
        "consecutive_loss_stop": 3,
        "weekly_loss_stop_usdt": 30.0,
        "stale_bar_minutes": 15,
    }
    data.update(overrides)
    return data


def _cfg(**overrides):
    return AutoTraderConfig.from_mapping(_cfg_data(**overrides))


def _cfg_without_short_thresholds(**overrides):
    data = _cfg_data(**overrides)
    data.pop("min_short_risk")
    data.pop("min_control_risk")
    return AutoTraderConfig.from_mapping(data)


def _signal(**overrides):
    data = {
        "signal_id": 42,
        "symbol": "NILUSDT",
        "transition": "watching->candidate",
        "signal_type": "opportunity",
        "status": "candidate",
        "signal_ts": datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc),
        "entry_price": 0.05,
        "latest_price": 0.05,
        "opportunity": 76.0,
        "short_build_risk": 38.0,
        "control_risk": 31.0,
        "position_safety": 68.0,
        "slippage_buy_100k": 1.2,
        "slippage_sell_100k": 1.2,
        "has_active_risk_alert": False,
        "symbol_cooldown_active": False,
        "symbol_open_trade_active": False,
        "open_trade_count": 0,
        "daily_realized_pnl": -1.0,
        "weekly_realized_pnl": -3.0,
        "consecutive_losses": 0,
        "latest_bar_lag_minutes": 5.0,
    }
    data.update(overrides)
    return SignalSnapshot(**data)


def test_opportunity_signal_builds_20u_margin_3x_trade_plan():
    cfg = _cfg()
    signal = _signal()

    decision = should_open_signal(signal, cfg)
    plan = build_trade_plan(signal, cfg)

    assert decision.allowed is True
    assert decision.reasons == []
    assert plan.side == "BUY"
    assert plan.notional_usdt == 60.0
    assert plan.margin_usdt == 20.0
    assert plan.entry_price == 0.05
    assert plan.stop_loss_price == 0.048
    assert plan.take_profit_price == 0.053
    assert plan.max_loss_usdt == 2.4
    assert plan.target_profit_usdt == 3.6


def test_entry_transition_listener_matches_short_gate_exactly():
    cfg = _cfg(enable_short=True)

    assert _entry_transition_allowed("watching->candidate", cfg) is True
    assert _entry_transition_allowed("watching->risk_alert", cfg) is True
    assert _entry_transition_allowed("candidate->risk_alert", cfg) is False
    assert _entry_transition_allowed("pullback_watch->risk_alert", cfg) is False


def test_risk_alert_builds_short_trade_plan_when_short_enabled():
    cfg = _cfg(enable_short=True)
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        entry_price=1.0,
        latest_price=1.0,
        opportunity=30.0,
        short_build_risk=76.0,
        control_risk=44.0,
        position_safety=20.0,
    )

    decision = should_open_signal(signal, cfg)
    plan = build_trade_plan(signal, cfg)

    assert decision.allowed is True
    assert decision.reasons == []
    assert plan.side == "SELL"
    assert plan.notional_usdt == 60.0
    assert plan.margin_usdt == 20.0
    assert plan.entry_price == 1.0
    assert plan.stop_loss_price == 1.04
    assert plan.take_profit_price == 0.94
    assert plan.max_loss_usdt == 2.4
    assert plan.target_profit_usdt == 3.6


def test_control_risk_only_does_not_open_short_trade():
    cfg = _cfg(
        enable_short=True,
        min_opportunity=60.0,
        min_short_risk=60.0,
        min_control_risk=60.0,
    )
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="control_risk",
        status="risk_alert",
        opportunity=22.6,
        short_build_risk=18.0,
        control_risk=85.5,
        position_safety=58.2,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    # New reason format carries the offending type for easier triage.
    assert any(
        r.startswith("short_signal_type_not_accepted:") for r in decision.reasons
    )


def test_hidden_short_threshold_defaults_follow_long_min_opportunity():
    cfg = _cfg_without_short_thresholds(
        enable_short=True,
        min_opportunity=60.0,
    )
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=22.6,
        short_build_risk=65.0,
        control_risk=45.5,
        position_safety=58.2,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is True
    assert "short_risk_too_low" not in decision.reasons


def test_bullish_opportunity_blocks_hidden_short_trade():
    cfg = _cfg(enable_short=True, max_short_opportunity=50.0)
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=58.0,
        short_build_risk=72.0,
        control_risk=44.0,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "opportunity_too_high_for_short" in decision.reasons


def test_control_risk_is_filter_not_short_trigger():
    cfg = _cfg(enable_short=True, max_control_risk=55.0)
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=20.0,
        short_build_risk=72.0,
        control_risk=66.0,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "control_risk_too_high" in decision.reasons


def test_risk_alert_is_rejected_when_short_disabled():
    cfg = _cfg(enable_short=False)
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        short_build_risk=76.0,
        control_risk=44.0,
        position_safety=20.0,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "short_disabled" in decision.reasons


def test_short_chase_and_sell_slippage_are_checked_for_risk_alerts():
    cfg = _cfg(enable_short=True, max_slippage_sell_pct=3.0)
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        entry_price=1.0,
        latest_price=0.99,
        short_build_risk=76.0,
        control_risk=44.0,
        slippage_sell_100k=3.5,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "sell_slippage_too_high" in decision.reasons
    assert "entry_chase_too_far" in decision.reasons


def test_non_candidate_or_risky_signal_is_rejected_with_reasons():
    cfg = _cfg()
    signal = _signal(
        transition="candidate->launched",
        control_risk=61.0,
        short_build_risk=52.0,
        position_safety=48.0,
        slippage_buy_100k=4.5,
        has_active_risk_alert=True,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "transition_not_first_candidate" in decision.reasons
    assert "control_risk_too_high" in decision.reasons
    assert "short_build_risk_too_high" in decision.reasons
    assert "position_safety_too_low" in decision.reasons
    assert "buy_slippage_too_high" in decision.reasons
    assert "active_risk_alert" in decision.reasons


def test_portfolio_circuit_breakers_reject_new_entries():
    cfg = _cfg()
    signal = _signal(
        open_trade_count=5,
        daily_realized_pnl=-12.01,
        weekly_realized_pnl=-30.01,
        consecutive_losses=3,
        latest_bar_lag_minutes=16.0,
        symbol_cooldown_active=True,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "max_open_trades_reached" in decision.reasons
    assert "daily_loss_stop" in decision.reasons
    assert "weekly_loss_stop" in decision.reasons
    assert "consecutive_loss_stop" in decision.reasons
    assert "market_data_stale" in decision.reasons
    assert "symbol_cooldown_active" in decision.reasons


def test_same_symbol_open_trade_rejects_even_when_cooldown_disabled():
    """A live open trade already has exchange SL/TP working for this symbol.
    A second entry would trip Binance margin/order-mode guards before entry."""
    cfg = _cfg(one_symbol_cooldown_hours=0, max_open_trades=999)
    signal = _signal(symbol_open_trade_active=True)

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "symbol_open_trade_active" in decision.reasons
    assert "symbol_cooldown_active" not in decision.reasons


def test_zero_disables_each_portfolio_circuit_breaker():
    """0 means the circuit breaker is off, not "trip on any loss"."""
    cfg = _cfg(daily_loss_stop_usdt=0, weekly_loss_stop_usdt=0, consecutive_loss_stop=0)
    # Account is deeply red on every dimension; the *only* gate left is whatever
    # else might trip. Each disabled breaker must not appear in reasons.
    signal = _signal(
        daily_realized_pnl=-200.0,
        weekly_realized_pnl=-400.0,
        consecutive_losses=10,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is True
    assert "daily_loss_stop" not in decision.reasons
    assert "weekly_loss_stop" not in decision.reasons
    assert "consecutive_loss_stop" not in decision.reasons


def test_zero_only_disables_the_breaker_it_targets():
    """Each breaker is independently switchable; the others still fire."""
    cfg = _cfg(daily_loss_stop_usdt=0, weekly_loss_stop_usdt=30, consecutive_loss_stop=3)
    signal = _signal(
        daily_realized_pnl=-200.0,
        weekly_realized_pnl=-31.0,
        consecutive_losses=4,
    )

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "daily_loss_stop" not in decision.reasons
    assert "weekly_loss_stop" in decision.reasons
    assert "consecutive_loss_stop" in decision.reasons


def test_mid_tier_chase_ceiling_blocks_far_entries():
    """Score-tiered chase: at opp 64, the mid-tier ceiling kicks in and
    rejects entries that would have passed the high-tier 0.5% ceiling."""
    cfg = _cfg(max_entry_chase_pct=0.5, chase_pct_high_tier=0.5,
               chase_pct_mid_tier=0.2, high_tier_opportunity=70.0)
    # signal opportunity 64.0, latest 0.4% above signal → high-tier would
    # allow this, mid-tier must reject.
    signal = _signal(opportunity=64.0, entry_price=0.05, latest_price=0.0502)

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is False
    assert "entry_chase_too_far" in decision.reasons


def test_high_tier_chase_ceiling_still_allows_borderline_entries():
    cfg = _cfg(max_entry_chase_pct=0.5, chase_pct_high_tier=0.5,
               chase_pct_mid_tier=0.2, high_tier_opportunity=70.0)
    signal = _signal(opportunity=82.0, entry_price=0.05, latest_price=0.0502)

    decision = should_open_signal(signal, cfg)

    assert decision.allowed is True
    assert "entry_chase_too_far" not in decision.reasons


def test_paper_exit_uses_conservative_stop_when_bar_hits_both_sides():
    opened_at = datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc)
    state = TradeState(
        trade_id=7,
        symbol="NILUSDT",
        side="BUY",
        entry_price=0.05,
        stop_loss_price=0.048,
        take_profit_price=0.053,
        opened_at=opened_at,
        quantity=1200.0,
    )

    outcome = evaluate_paper_exit(
        state,
        bar_ts=datetime(2026, 5, 10, 5, 5, tzinfo=timezone.utc),
        high=0.054,
        low=0.047,
        close=0.052,
        max_hold_hours=24,
    )

    assert outcome is not None
    assert outcome.status == "sl_hit"
    assert outcome.exit_price == 0.048
    assert outcome.realized_pnl_usdt == -2.4


def test_short_sl_tp_override_applies_when_per_side_config_is_set():
    """stop_loss_pct_short / take_profit_pct_short narrow the short risk
    profile relative to the long side. Long SL/TP must stay at 4/6 while
    SELL plan uses 3/5."""
    cfg = _cfg(
        enable_short=True,
        stop_loss_pct=4.0,
        take_profit_pct=6.0,
        stop_loss_pct_short=3.0,
        take_profit_pct_short=5.0,
    )
    short_signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        entry_price=1.0,
        latest_price=1.0,
        opportunity=30.0,
        short_build_risk=76.0,
        control_risk=44.0,
    )
    long_signal = _signal()

    short_plan = build_trade_plan(short_signal, cfg)
    long_plan = build_trade_plan(long_signal, cfg)

    # Short uses 3% SL above entry, 5% TP below entry.
    assert short_plan.side == "SELL"
    assert short_plan.stop_loss_price == 1.03
    assert short_plan.take_profit_price == 0.95
    assert short_plan.max_loss_usdt == 1.8  # notional 60 * 3%
    assert short_plan.target_profit_usdt == 3.0  # notional 60 * 5%
    # Long keeps the original 4/6 envelope.
    assert long_plan.side == "BUY"
    assert long_plan.stop_loss_price == 0.048
    assert long_plan.take_profit_price == 0.053
    assert long_plan.max_loss_usdt == 2.4
    assert long_plan.target_profit_usdt == 3.6


def test_short_sl_tp_override_falls_back_to_long_when_zero():
    """When the _short knobs are 0 (the default), shorts inherit the long
    risk envelope so legacy configs see no behavior change after
    enable_short flips on."""
    cfg = _cfg(
        enable_short=True,
        stop_loss_pct=4.0,
        take_profit_pct=6.0,
        # stop_loss_pct_short / take_profit_pct_short omitted => 0
    )
    signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        entry_price=1.0,
        latest_price=1.0,
        opportunity=30.0,
        short_build_risk=76.0,
        control_risk=44.0,
    )

    plan = build_trade_plan(signal, cfg)

    assert plan.stop_loss_price == 1.04
    assert plan.take_profit_price == 0.94


def test_max_hold_hours_short_overrides_for_short_paper_exit():
    """A shorter max_hold_hours_short clamps time-based exit for SELL only.
    Cover the path where the per-side override fires the time_exit while
    the long-side hold would still keep running."""
    cfg = _cfg(
        enable_short=True,
        max_hold_hours=24,
        max_hold_hours_short=6,
    )
    opened_at = datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc)
    state = TradeState(
        trade_id=12,
        symbol="NILUSDT",
        side="SELL",
        entry_price=1.0,
        stop_loss_price=1.04,
        take_profit_price=0.94,
        opened_at=opened_at,
        quantity=60.0,
    )

    # 7h later the short-side override (6h) has elapsed; long-side hold (24h) has not.
    bar_ts = opened_at + timedelta(hours=7)
    short_hold = cfg.max_hold_hours_for("SELL")
    long_hold = cfg.max_hold_hours_for("BUY")
    outcome = evaluate_paper_exit(
        state,
        bar_ts=bar_ts,
        high=1.005,  # not enough to hit SL
        low=0.995,   # not enough to hit TP
        close=1.0,
        max_hold_hours=short_hold,
    )

    assert short_hold == 6
    assert long_hold == 24
    assert outcome is not None
    assert outcome.status == "time_exit"


def test_short_paper_exit_uses_stop_above_and_tp_below_entry():
    opened_at = datetime(2026, 5, 10, 5, 0, tzinfo=timezone.utc)
    state = TradeState(
        trade_id=8,
        symbol="NILUSDT",
        side="SELL",
        entry_price=1.0,
        stop_loss_price=1.04,
        take_profit_price=0.94,
        opened_at=opened_at,
        quantity=60.0,
    )

    stop = evaluate_paper_exit(
        state,
        bar_ts=datetime(2026, 5, 10, 5, 5, tzinfo=timezone.utc),
        high=1.041,
        low=0.96,
        close=1.02,
        max_hold_hours=24,
    )
    take_profit = evaluate_paper_exit(
        state,
        bar_ts=datetime(2026, 5, 10, 5, 10, tzinfo=timezone.utc),
        high=1.01,
        low=0.939,
        close=0.95,
        max_hold_hours=24,
    )

    assert stop is not None
    assert stop.status == "sl_hit"
    assert stop.exit_price == 1.04
    assert stop.realized_pnl_usdt == -2.4
    assert take_profit is not None
    assert take_profit.status == "tp_hit"
    assert take_profit.exit_price == 0.94
    assert take_profit.realized_pnl_usdt == 3.6
