"""Phase D + P2.10 universe-filter coverage.

Six filters layered on top of should_open_signal:
  - min_quote_volume_24h_usdt: thin-volume cutoff
  - min_bid_depth_usdt: thin-book cutoff
  - max_oi_burst_pct_1h: OI-squeeze guard (5x = 400)
  - min_avg_bar_range_pct_1h: too-calm-to-trade cutoff (P2.10 in spirit)
  - max_funding_rate_pct_long: crowded-long block for BUYs
  - min_funding_rate_pct_short: crowded-short block for SELLs

Each filter must:
  - Block when explicitly opted in AND data is in violation.
  - Pass when at default (off).
  - Pass when data is None (cold-started symbol — never block on missing input).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from auto_trader.risk import (
    AutoTraderConfig,
    SignalSnapshot,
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
        "signal_ts": datetime(2026, 5, 14, 5, tzinfo=timezone.utc),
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
        "avg_bar_range_pct_1h": 1.4,
        "signal_hour_utc": 5,
    }
    data.update(overrides)
    return SignalSnapshot(**data)


# ---------------------------------------------------------------------------
# quote_volume_24h
# ---------------------------------------------------------------------------

def test_min_quote_volume_blocks_thin_symbol():
    cfg = _cfg(min_quote_volume_24h_usdt=5_000_000)
    signal = _signal(quote_volume_24h_usdt=1_000_000)

    decision = should_open_signal(signal, cfg)
    assert "quote_volume_too_low" in decision.reasons


def test_min_quote_volume_passes_when_threshold_zero():
    cfg = _cfg(min_quote_volume_24h_usdt=0)
    signal = _signal(quote_volume_24h_usdt=1)

    decision = should_open_signal(signal, cfg)
    assert all("quote_volume" not in r for r in decision.reasons)


def test_min_quote_volume_passes_when_data_is_none():
    """Cold-started symbol → no data yet → never auto-block."""
    cfg = _cfg(min_quote_volume_24h_usdt=5_000_000)
    signal = _signal(quote_volume_24h_usdt=None)

    decision = should_open_signal(signal, cfg)
    assert all("quote_volume" not in r for r in decision.reasons)


# ---------------------------------------------------------------------------
# bid_depth_1
# ---------------------------------------------------------------------------

def test_min_bid_depth_blocks_thin_book():
    cfg = _cfg(min_bid_depth_usdt=100_000)
    signal = _signal(bid_depth_1_usdt=50_000)

    decision = should_open_signal(signal, cfg)
    assert "bid_depth_too_low" in decision.reasons


def test_min_bid_depth_passes_when_data_is_none():
    cfg = _cfg(min_bid_depth_usdt=100_000)
    signal = _signal(bid_depth_1_usdt=None)

    decision = should_open_signal(signal, cfg)
    assert all("bid_depth" not in r for r in decision.reasons)


# ---------------------------------------------------------------------------
# oi_burst_pct_1h
# ---------------------------------------------------------------------------

def test_max_oi_burst_blocks_squeezable_symbol():
    """5x OI rise in 1h = +400% → gamma trap. Operator's threshold 400."""
    cfg = _cfg(max_oi_burst_pct_1h=400)
    signal = _signal(oi_burst_pct_1h=500)

    decision = should_open_signal(signal, cfg)
    assert any(r.startswith("oi_burst_too_high:") for r in decision.reasons)


def test_max_oi_burst_passes_quiet_symbol():
    cfg = _cfg(max_oi_burst_pct_1h=400)
    signal = _signal(oi_burst_pct_1h=20.0)  # +20% rise is normal

    decision = should_open_signal(signal, cfg)
    assert all("oi_burst" not in r for r in decision.reasons)


def test_max_oi_burst_passes_when_data_is_none():
    cfg = _cfg(max_oi_burst_pct_1h=400)
    signal = _signal(oi_burst_pct_1h=None)

    decision = should_open_signal(signal, cfg)
    assert all("oi_burst" not in r for r in decision.reasons)


# ---------------------------------------------------------------------------
# avg_bar_range_pct_1h (P2.10 vol partition)
# ---------------------------------------------------------------------------

def test_min_avg_bar_range_blocks_calm_symbol():
    """Symbols too calm to produce meme/scalp edge are filtered out."""
    cfg = _cfg(min_avg_bar_range_pct_1h=1.0)
    signal = _signal(avg_bar_range_pct_1h=0.3)

    decision = should_open_signal(signal, cfg)
    assert "symbol_too_calm" in decision.reasons


def test_min_avg_bar_range_passes_when_input_zero():
    """avg_bar_range_pct_1h=0 means "no kline coverage yet" — same
    cold-start convention as the other filters."""
    cfg = _cfg(min_avg_bar_range_pct_1h=1.0)
    signal = _signal(avg_bar_range_pct_1h=0.0)

    decision = should_open_signal(signal, cfg)
    assert all("symbol_too_calm" not in r for r in decision.reasons)


# ---------------------------------------------------------------------------
# Funding rate filters (per-side)
# ---------------------------------------------------------------------------

def test_max_funding_rate_long_blocks_crowded_long():
    """Funding at +0.06% means everyone is paying to be long. New
    longs likely to fade — block when above threshold."""
    cfg = _cfg(max_funding_rate_pct_long=0.05)
    signal = _signal(funding_rate_pct=0.06)

    decision = should_open_signal(signal, cfg)
    assert any(
        r.startswith("funding_too_high_for_long:") for r in decision.reasons
    )


def test_max_funding_rate_long_does_not_block_short():
    """The long-side funding gate has no effect on SELL signals."""
    cfg = _cfg(
        enable_short=True,
        max_short_opportunity=80.0,
        max_funding_rate_pct_long=0.05,
    )
    short_signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=20.0,
        short_build_risk=72.0,
        funding_rate_pct=0.10,  # high funding, but irrelevant for SELL
    )

    decision = should_open_signal(short_signal, cfg)
    assert all(
        "funding_too_high_for_long" not in r for r in decision.reasons
    )


def test_min_funding_rate_short_blocks_crowded_short():
    """Funding at -0.10% means everyone paying to be short — squeeze
    risk for new shorts. Block when below threshold."""
    cfg = _cfg(
        enable_short=True,
        max_short_opportunity=80.0,
        min_funding_rate_pct_short=-0.05,
    )
    short_signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=20.0,
        short_build_risk=72.0,
        funding_rate_pct=-0.10,
    )

    decision = should_open_signal(short_signal, cfg)
    assert any(
        r.startswith("funding_too_low_for_short:") for r in decision.reasons
    )


def test_min_funding_rate_short_default_does_not_block():
    """Default = -100 effectively off; any funding admits the SELL."""
    cfg = _cfg(enable_short=True, max_short_opportunity=80.0)
    short_signal = _signal(
        transition="watching->risk_alert",
        signal_type="hidden_short",
        status="risk_alert",
        opportunity=20.0,
        short_build_risk=72.0,
        funding_rate_pct=-1.0,  # extreme negative funding
    )

    decision = should_open_signal(short_signal, cfg)
    assert all(
        "funding_too_low_for_short" not in r for r in decision.reasons
    )


def test_funding_filter_skips_when_data_is_none():
    """Cold-started symbol or funding lookup failure → don't auto-block."""
    cfg = _cfg(
        max_funding_rate_pct_long=0.05,
    )
    signal = _signal(funding_rate_pct=None)

    decision = should_open_signal(signal, cfg)
    assert all("funding" not in r for r in decision.reasons)


# ---------------------------------------------------------------------------
# Default neutrality
# ---------------------------------------------------------------------------

def test_all_filters_default_off_keeps_legacy_behavior():
    """A signal that would have opened on master before this PR still
    opens with all the new universe-filter knobs at their defaults."""
    cfg = _cfg()
    # Even with hostile data, nothing fires because no filter is on.
    signal = _signal(
        quote_volume_24h_usdt=100,
        bid_depth_1_usdt=100,
        oi_burst_pct_1h=10_000,
        avg_bar_range_pct_1h=0.01,
        funding_rate_pct=-5.0,
    )

    decision = should_open_signal(signal, cfg)
    assert decision.allowed is True
