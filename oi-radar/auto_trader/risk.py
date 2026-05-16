from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


def _round_money(value: float) -> float:
    return round(float(value), 8)


_DEFAULT_SHORT_SIGNAL_TYPES: tuple[str, ...] = ("hidden_short",)


def _coerce_min_short_risk_overrides(raw) -> dict[str, float]:
    """Normalize per-signal_type sbr overrides. None / {} / non-dict =
    empty (legacy single min_short_risk for all types). Keys are
    stringified, values coerced to float; bad rows silently dropped
    so a TOML typo never crashes signal processing.
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    cleaned: dict[str, float] = {}
    for k, v in raw.items():
        try:
            cleaned[str(k).strip()] = float(v)
        except (TypeError, ValueError):
            continue
    return cleaned


def _coerce_short_signal_types(raw) -> tuple[str, ...]:
    """Normalize accepted_short_signal_types input. None / "" / [] all fall
    back to the legacy ("hidden_short",) so existing configs see no change.
    Strings come from TOML as either list-of-string or comma-string; both
    are accepted. Empty/whitespace entries are dropped."""
    if raw is None or raw == "":
        return _DEFAULT_SHORT_SIGNAL_TYPES
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw if str(item).strip()]
    else:
        return _DEFAULT_SHORT_SIGNAL_TYPES
    if not parts:
        return _DEFAULT_SHORT_SIGNAL_TYPES
    # Dedupe + preserve order so e.g. ("hidden_short", "control_risk")
    # stays in operator-specified priority.
    seen: dict[str, None] = {}
    for item in parts:
        if item not in seen:
            seen[item] = None
    return tuple(seen.keys())


def _coerce_hour_tuple(raw) -> tuple[int, ...]:
    """Normalize blocked_hours_utc input: accept TOML list, comma string,
    or already-tuple. Hours outside 0-23 are silently dropped so a
    typo doesn't crash signal processing in production. Dedupe + sort
    so equivalence is order-independent for tests."""
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        return ()
    cleaned: set[int] = set()
    for item in parts:
        try:
            hour = int(item)
        except (TypeError, ValueError):
            continue
        if 0 <= hour <= 23:
            cleaned.add(hour)
    return tuple(sorted(cleaned))


@dataclass(frozen=True)
class AutoTraderConfig:
    enabled: bool
    dry_run: bool
    account_equity_usdt: float
    position_margin_usdt: float
    position_notional_usdt: float
    risk_per_trade_usdt: float
    stop_loss_pct: float
    take_profit_pct: float
    leverage: int
    max_open_trades: int
    min_opportunity: float
    max_control_risk: float
    max_short_build_risk: float
    max_short_opportunity: float
    min_position_safety: float
    max_slippage_buy_pct: float
    max_slippage_sell_pct: float
    max_entry_chase_pct: float
    enable_short: bool
    min_short_risk: float
    min_control_risk: float
    # Score-tiered chase: tighter when opportunity is borderline. Both default to
    # max_entry_chase_pct so legacy configs see no behavior change unless the
    # tiered fields are explicitly set.
    chase_pct_high_tier: float
    chase_pct_mid_tier: float
    high_tier_opportunity: float
    one_symbol_cooldown_hours: int
    max_hold_hours: int
    daily_loss_stop_usdt: float
    consecutive_loss_stop: int
    weekly_loss_stop_usdt: float
    stale_bar_minutes: float
    # Managed-exit knobs. 0 / negative on each disables that branch so the
    # service keeps the legacy SL/TP-only behavior unless explicitly opted in.
    early_exit_minutes: float
    early_exit_price_drop_pct: float
    early_exit_oi_drop_pct: float
    aging_exit_minutes: float
    aging_exit_oi_drop_pct: float
    aging_exit_mfe_floor_pct: float
    breakeven_arm_mfe_pct: float
    trail_arm_mfe_pct: float
    trail_giveback_pct: float
    trail_partial_close_fraction: float
    # Short-side managed-exit knobs. Independent from long because the
    # follow-through signal is inverted: a successful short sees OI deflate
    # while a failed short sees OI keep rising as the distribution gets
    # absorbed. Each threshold also defaults to 0 = off, so the service is
    # bare-SL/TP for shorts unless an environment overlay opts in.
    early_exit_minutes_short: float
    early_exit_price_rise_pct: float
    early_exit_oi_rise_pct: float
    aging_exit_minutes_short: float
    aging_exit_oi_rise_pct: float
    aging_exit_mfe_floor_pct_short: float
    breakeven_arm_mfe_pct_short: float
    trail_arm_mfe_pct_short: float
    trail_giveback_pct_short: float
    trail_partial_close_fraction_short: float
    # Per-side SL/TP/max_hold overrides. 0 = inherit from the unsuffixed
    # long value so legacy configs see no change after enable_short=true.
    stop_loss_pct_short: float
    take_profit_pct_short: float
    max_hold_hours_short: int
    # Margin pre-flight + cool-down. Live-only: paper executor short-circuits.
    # margin_buffer_pct <= 0 disables the pre-flight check (legacy behavior).
    # When the pre-flight rejects `pause_threshold` signals in a row, the
    # service writes an alert and stops processing new signals for
    # `pause_minutes` minutes so we don't burn rate limits + audit rows
    # while the account is empty.
    margin_buffer_pct: float
    insufficient_margin_pause_threshold: int
    insufficient_margin_pause_minutes: float
    # entry_unknown sweep cadence. The reconcile loop visits stuck
    # entry_unknown rows older than `_sweep_after_minutes` and uses
    # positionRisk to classify them as entry_failed (no exposure on
    # exchange) vs orphan_position (open exposure with no audit row).
    # `_expire_after_hours` is an alert-escalation ceiling, NOT a hard
    # release: rows that hit it AND still cannot be classified (positionRisk
    # error) get an ERROR alert, but the row stays entry_unknown and the
    # symbol_open lock is preserved — releasing the lock without proof of
    # zero exposure was the original bug. _sweep_after_minutes = 0
    # disables the sweep entirely; _expire_after_hours = 0 disables only
    # the alert escalation.
    entry_unknown_sweep_after_minutes: float
    entry_unknown_expire_after_hours: float
    # Session-of-day filter. UTC hours (0-23) at which new entries are
    # blocked. Empty tuple = no filter (legacy). Sourced from the
    # 2026-05-10..05-15 audit: hours 12-16 UTC (US morning) net -$26 vs
    # Asia 04-08 UTC net +$40. Applies to both BUY and SELL.
    blocked_hours_utc: tuple[int, ...]
    # Volatility-adaptive sizing. When enabled, build_trade_plan picks the
    # effective SL distance from realized intra-bar range (avg of last 12
    # 5m bars = 1h) and sizes notional to a fixed dollar risk
    # (risk_per_trade_usdt). The fixed `stop_loss_pct` becomes a FLOOR
    # rather than the exact value. Off by default — legacy fixed margin /
    # SL behavior is preserved unless explicitly enabled.
    vol_adaptive_sizing_enabled: bool
    vol_sl_multiplier: float
    stop_loss_pct_floor: float
    take_profit_pct_floor: float
    tp_to_sl_ratio: float
    # Score-tier notional multipliers. Applied AFTER base sizing
    # (fixed-margin OR vol-adaptive). For BUY trades the tier key is
    # opportunity; for SELL trades it is short_build_risk. All defaults
    # are 1.0 so legacy configs see no change. To activate tiered sizing
    # set mid/low multipliers below 1.0 and configure the boundaries.
    size_tier_high_opportunity: float
    size_tier_mid_opportunity: float
    size_tier_high_multiplier: float
    size_tier_mid_multiplier: float
    size_tier_low_multiplier: float
    # Short-side sandbox knobs (Phase A2 of the 2026-05-15 retrospective).
    # The intent is to let the live short channel collect ~30 closed trades
    # of empirical data without risking long-side capital. Defaults are all
    # "inherit unless explicitly overridden" so existing configs are
    # behavior-neutral after upgrade.
    #
    # accepted_short_signal_types: signal_type values that should_open_signal
    # is willing to take on a SELL transition. Empty / default = ("hidden_short",),
    # the original strict behavior. Operators wanting more samples can extend
    # this with e.g. ("hidden_short", "control_risk") and rely on the sbr /
    # opportunity / control_risk numeric gates to keep junk out.
    accepted_short_signal_types: tuple[str, ...]
    # max_open_shorts: per-side concurrency cap. 0 = inherit max_open_trades
    # (legacy). >0 = enforce a separate ceiling on SELL trades regardless of
    # how many longs are open. Set to 1 for the Phase A2 sandbox.
    max_open_shorts: int
    # daily_loss_stop_usdt_short: independent daily loss breaker for the
    # SELL channel. 0 = inherit daily_loss_stop_usdt. Set to a small value
    # (e.g. 10) for Phase A2 so a bad short day cannot bleed the long P&L.
    daily_loss_stop_usdt_short: float
    # position_margin_usdt_short: short-side fixed margin override. 0 =
    # inherit position_margin_usdt. Set lower (e.g. half) for Phase A2 so
    # a single short cannot match the full long sizing while we're still
    # gathering data.
    position_margin_usdt_short: float
    # max_entry_chase_pct_short: short-side chase ceiling override. 0 =
    # inherit max_entry_chase_pct / chase_pct_for. Phase B suggests 0.2
    # because fading a still-grinding pump tolerates less drift.
    max_entry_chase_pct_short: float
    # Per-signal-type sbr override for the SELL min_short_risk gate.
    # Codex review of PR #29 surfaced the issue: scorer state_machine
    # tags risk_alert signals as 'hidden_short' when sbr >=
    # watching_to_risk_sbr (default 55) and 'control_risk' otherwise.
    # So real 'control_risk' signals always have sbr < 55. A single
    # min_short_risk = 60 then rejects every real control_risk signal
    # with `short_risk_too_low`, making the widened
    # accepted_short_signal_types whitelist unreachable.
    #
    # Set per-type thresholds here to land control_risk signals with a
    # lower sbr floor (e.g. 30) while keeping hidden_short at 60.
    # Empty dict (default) = legacy single min_short_risk for all
    # types.
    min_short_risk_overrides: dict[str, float]
    # Universe filters (Phase D of the 2026-05-15 retrospective).
    # All defaults are 0 = no filter, so legacy configs are
    # behavior-neutral. Set non-zero to gate signals at fetch time.
    #
    # min_quote_volume_24h_usdt: skip symbols whose trailing 24h
    # quote_volume is below this floor. Avoids thin alts that look
    # like good edge but suffer 3%+ slippage on fills.
    min_quote_volume_24h_usdt: float
    # min_bid_depth_usdt: skip when bid_depth_1 < threshold. Same
    # liquidity defense from the book side.
    min_bid_depth_usdt: float
    # max_oi_burst_pct_1h: skip when OI rose more than this % over
    # the trailing hour. 5x = 400; the retrospective flagged these
    # as gamma-trap squeezable.
    max_oi_burst_pct_1h: float
    # min_avg_bar_range_pct_1h: P2.10 in spirit — skip symbols too
    # calm to produce edge. Pairs with vol_adaptive_sizing so the
    # operator can both filter low-vol AND size adaptively.
    min_avg_bar_range_pct_1h: float
    # Per-side funding filters. Funding far from neutral signals
    # crowding on that side; entering with the crowd has worse R:R.
    # max_funding_rate_pct_long: skip BUY when funding > this
    # (everyone is paying to be long; bearish for new longs).
    # min_funding_rate_pct_short: skip SELL when funding < this
    # (everyone is paying to be short; squeeze risk for new shorts).
    # 0 / very-negative defaults effectively disable each.
    max_funding_rate_pct_long: float
    min_funding_rate_pct_short: float

    @classmethod
    def from_mapping(cls, data: dict) -> "AutoTraderConfig":
        chase = float(data.get("max_entry_chase_pct", 0.5))
        min_opportunity = float(data.get("min_opportunity", 70.0))
        return cls(
            enabled=bool(data.get("enabled", False)),
            dry_run=bool(data.get("dry_run", True)),
            account_equity_usdt=float(data.get("account_equity_usdt", 600.0)),
            position_margin_usdt=float(data.get("position_margin_usdt", 0.0)),
            position_notional_usdt=float(data.get("position_notional_usdt", 0.0)),
            risk_per_trade_usdt=float(data.get("risk_per_trade_usdt", 4.5)),
            stop_loss_pct=float(data.get("stop_loss_pct", 4.0)),
            take_profit_pct=float(data.get("take_profit_pct", 6.0)),
            leverage=int(data.get("leverage", 2)),
            max_open_trades=int(data.get("max_open_trades", 2)),
            min_opportunity=min_opportunity,
            max_control_risk=float(data.get("max_control_risk", 55.0)),
            max_short_build_risk=float(data.get("max_short_build_risk", 50.0)),
            max_short_opportunity=float(
                data.get("max_short_opportunity", data.get("max_short_build_risk", 50.0))
            ),
            min_position_safety=float(data.get("min_position_safety", 60.0)),
            max_slippage_buy_pct=float(data.get("max_slippage_buy_pct", 3.0)),
            max_slippage_sell_pct=float(data.get("max_slippage_sell_pct", 3.0)),
            max_entry_chase_pct=chase,
            enable_short=bool(data.get("enable_short", False)),
            min_short_risk=float(data.get("min_short_risk", min_opportunity)),
            min_control_risk=float(data.get("min_control_risk", min_opportunity)),
            chase_pct_high_tier=float(data.get("chase_pct_high_tier", chase)),
            chase_pct_mid_tier=float(data.get("chase_pct_mid_tier", chase)),
            high_tier_opportunity=float(data.get("high_tier_opportunity", 70.0)),
            one_symbol_cooldown_hours=int(data.get("one_symbol_cooldown_hours", 24)),
            max_hold_hours=int(data.get("max_hold_hours", 24)),
            daily_loss_stop_usdt=float(data.get("daily_loss_stop_usdt", 12.0)),
            consecutive_loss_stop=int(data.get("consecutive_loss_stop", 3)),
            weekly_loss_stop_usdt=float(data.get("weekly_loss_stop_usdt", 30.0)),
            stale_bar_minutes=float(data.get("stale_bar_minutes", 15.0)),
            early_exit_minutes=float(data.get("early_exit_minutes", 0.0)),
            early_exit_price_drop_pct=float(data.get("early_exit_price_drop_pct", 0.0)),
            early_exit_oi_drop_pct=float(data.get("early_exit_oi_drop_pct", 0.0)),
            aging_exit_minutes=float(data.get("aging_exit_minutes", 0.0)),
            aging_exit_oi_drop_pct=float(data.get("aging_exit_oi_drop_pct", 0.0)),
            aging_exit_mfe_floor_pct=float(data.get("aging_exit_mfe_floor_pct", 0.0)),
            breakeven_arm_mfe_pct=float(data.get("breakeven_arm_mfe_pct", 0.0)),
            trail_arm_mfe_pct=float(data.get("trail_arm_mfe_pct", 0.0)),
            trail_giveback_pct=float(data.get("trail_giveback_pct", 0.0)),
            trail_partial_close_fraction=float(data.get("trail_partial_close_fraction", 0.0)),
            early_exit_minutes_short=float(data.get("early_exit_minutes_short", 0.0)),
            early_exit_price_rise_pct=float(data.get("early_exit_price_rise_pct", 0.0)),
            early_exit_oi_rise_pct=float(data.get("early_exit_oi_rise_pct", 0.0)),
            aging_exit_minutes_short=float(data.get("aging_exit_minutes_short", 0.0)),
            aging_exit_oi_rise_pct=float(data.get("aging_exit_oi_rise_pct", 0.0)),
            aging_exit_mfe_floor_pct_short=float(data.get("aging_exit_mfe_floor_pct_short", 0.0)),
            breakeven_arm_mfe_pct_short=float(data.get("breakeven_arm_mfe_pct_short", 0.0)),
            trail_arm_mfe_pct_short=float(data.get("trail_arm_mfe_pct_short", 0.0)),
            trail_giveback_pct_short=float(data.get("trail_giveback_pct_short", 0.0)),
            trail_partial_close_fraction_short=float(data.get("trail_partial_close_fraction_short", 0.0)),
            stop_loss_pct_short=float(data.get("stop_loss_pct_short", 0.0)),
            take_profit_pct_short=float(data.get("take_profit_pct_short", 0.0)),
            max_hold_hours_short=int(data.get("max_hold_hours_short", 0)),
            margin_buffer_pct=float(data.get("margin_buffer_pct", 1.2)),
            insufficient_margin_pause_threshold=int(
                data.get("insufficient_margin_pause_threshold", 3)
            ),
            insufficient_margin_pause_minutes=float(
                data.get("insufficient_margin_pause_minutes", 60.0)
            ),
            entry_unknown_sweep_after_minutes=float(
                data.get("entry_unknown_sweep_after_minutes", 5.0)
            ),
            entry_unknown_expire_after_hours=float(
                data.get("entry_unknown_expire_after_hours", 24.0)
            ),
            blocked_hours_utc=_coerce_hour_tuple(data.get("blocked_hours_utc", [])),
            vol_adaptive_sizing_enabled=bool(
                data.get("vol_adaptive_sizing_enabled", False)
            ),
            vol_sl_multiplier=float(data.get("vol_sl_multiplier", 2.5)),
            stop_loss_pct_floor=float(data.get("stop_loss_pct_floor", 2.0)),
            take_profit_pct_floor=float(data.get("take_profit_pct_floor", 3.0)),
            tp_to_sl_ratio=float(data.get("tp_to_sl_ratio", 1.5)),
            size_tier_high_opportunity=float(
                data.get("size_tier_high_opportunity", 80.0)
            ),
            size_tier_mid_opportunity=float(
                data.get("size_tier_mid_opportunity", 70.0)
            ),
            size_tier_high_multiplier=float(
                data.get("size_tier_high_multiplier", 1.0)
            ),
            size_tier_mid_multiplier=float(
                data.get("size_tier_mid_multiplier", 1.0)
            ),
            size_tier_low_multiplier=float(
                data.get("size_tier_low_multiplier", 1.0)
            ),
            accepted_short_signal_types=_coerce_short_signal_types(
                data.get("accepted_short_signal_types")
            ),
            max_open_shorts=int(data.get("max_open_shorts", 0)),
            daily_loss_stop_usdt_short=float(
                data.get("daily_loss_stop_usdt_short", 0.0)
            ),
            position_margin_usdt_short=float(
                data.get("position_margin_usdt_short", 0.0)
            ),
            max_entry_chase_pct_short=float(
                data.get("max_entry_chase_pct_short", 0.0)
            ),
            min_short_risk_overrides=_coerce_min_short_risk_overrides(
                data.get("min_short_risk_overrides")
            ),
            min_quote_volume_24h_usdt=float(
                data.get("min_quote_volume_24h_usdt", 0.0)
            ),
            min_bid_depth_usdt=float(data.get("min_bid_depth_usdt", 0.0)),
            max_oi_burst_pct_1h=float(data.get("max_oi_burst_pct_1h", 0.0)),
            min_avg_bar_range_pct_1h=float(
                data.get("min_avg_bar_range_pct_1h", 0.0)
            ),
            max_funding_rate_pct_long=float(
                data.get("max_funding_rate_pct_long", 0.0)
            ),
            min_funding_rate_pct_short=float(
                data.get("min_funding_rate_pct_short", -100.0)
            ),
        )

    def chase_pct_for(self, opportunity: float, side: str = "BUY") -> float:
        """Returns the entry-chase ceiling.

        SELL with max_entry_chase_pct_short>0 takes the short override
        directly — chase tiering was only ever calibrated against the
        long opportunity score, so applying it to short_build_risk would
        be unsupported. BUY (or SELL without override) follows the
        score-tiered long ceiling.

        High-tier (>= high_tier_opportunity) gets the legacy ceiling;
        mid-tier (between min_opportunity and high_tier_opportunity) gets
        a tighter one because the historical edge in that band only shows
        up when the entry is close to the signal price."""
        if side == "SELL" and self.max_entry_chase_pct_short > 0:
            return self.max_entry_chase_pct_short
        if opportunity >= self.high_tier_opportunity:
            return self.chase_pct_high_tier
        return self.chase_pct_mid_tier

    def stop_loss_pct_for(self, side: str) -> float:
        if side == "SELL" and self.stop_loss_pct_short > 0:
            return self.stop_loss_pct_short
        return self.stop_loss_pct

    def take_profit_pct_for(self, side: str) -> float:
        if side == "SELL" and self.take_profit_pct_short > 0:
            return self.take_profit_pct_short
        return self.take_profit_pct

    def max_hold_hours_for(self, side: str) -> int:
        if side == "SELL" and self.max_hold_hours_short > 0:
            return self.max_hold_hours_short
        return self.max_hold_hours

    def min_short_risk_for(self, signal_type: str) -> float:
        """sbr threshold for a SELL signal of this type.

        Layers on top of the single `min_short_risk` gate: when an
        override is set for the type, use it; otherwise fall back to
        the legacy single threshold. Operator's main lever for
        actually trading 'control_risk' signals — without this,
        widening accepted_short_signal_types is purely cosmetic
        because state_machine guarantees control_risk sbr < 55 while
        min_short_risk defaults to 60.
        """
        override = self.min_short_risk_overrides.get(signal_type)
        if override is not None:
            return float(override)
        return self.min_short_risk

    def position_margin_for(self, side: str) -> float:
        """SELL-side margin override (Phase A2 sandbox).

        0 = inherit `position_margin_usdt`. >0 = enforce a separate
        per-side margin for shorts so the Phase A2 sandbox can run with
        e.g. half the long size without changing long-side knobs."""
        if side == "SELL" and self.position_margin_usdt_short > 0:
            return self.position_margin_usdt_short
        return self.position_margin_usdt

    def tier_multiplier_for(self, strength: float) -> float:
        """Notional multiplier from the score-tier table.

        For BUY trades pass `signal.opportunity`; for SELL trades pass
        `signal.short_build_risk`. Both are 0-100 strength scores keyed
        off the same gate (`min_opportunity` / `min_short_risk` are both
        configured at 60). Tier boundaries are:
          strength >= size_tier_high_opportunity -> high multiplier
          size_tier_mid_opportunity <= strength < high -> mid
          else (down to min gate) -> low
        Defaults are all 1.0, so legacy configs do not change sizing.
        """
        if strength >= self.size_tier_high_opportunity:
            return self.size_tier_high_multiplier
        if strength >= self.size_tier_mid_opportunity:
            return self.size_tier_mid_multiplier
        return self.size_tier_low_multiplier


@dataclass(frozen=True)
class SignalSnapshot:
    signal_id: int
    symbol: str
    transition: str
    signal_type: str
    status: str
    signal_ts: datetime
    entry_price: float
    latest_price: float
    opportunity: float
    short_build_risk: float
    control_risk: float
    position_safety: float
    slippage_buy_100k: float
    slippage_sell_100k: float
    has_active_risk_alert: bool
    symbol_cooldown_active: bool
    symbol_open_trade_active: bool
    open_trade_count: int
    daily_realized_pnl: float
    weekly_realized_pnl: float
    consecutive_losses: int
    latest_bar_lag_minutes: float
    # Avg of (high-low)/close * 100 over the last 12 closed 5m bars
    # (~1 hour). Used by vol-adaptive sizing to derive a per-symbol SL
    # distance. 0.0 means "no recent bar data available" and the
    # vol-adaptive path falls back to the legacy fixed SL.
    avg_bar_range_pct_1h: float = 0.0
    # UTC hour of the signal timestamp, snapshotted at fetch time so
    # the session filter does not have to peek at signal_ts again. -1
    # means "unknown" (very short transitions or test fixtures); the
    # session filter accepts those rather than blocking on missing data.
    signal_hour_utc: int = -1
    # Universe-filter inputs (Phase D from the 2026-05-15 retrospective).
    # All optional with safe defaults so existing fixtures see no
    # change. None on quote_volume_24h / bid_depth_1 / funding_rate
    # means "no data" — the corresponding gate skips rather than
    # fires on missing inputs.
    quote_volume_24h_usdt: float | None = None
    bid_depth_1_usdt: float | None = None
    funding_rate_pct: float | None = None
    # oi_burst_pct_1h: percentage change in OI over the trailing
    # hour at signal time. None when there is no 1h-ago row to
    # anchor against (cold-started symbol).
    oi_burst_pct_1h: float | None = None
    # Per-side open trade count + daily PnL, snapshotted at fetch time
    # so the per-side gates (max_open_shorts, daily_loss_stop_usdt_short)
    # do not need a second DB round-trip in should_open_signal. Default
    # 0/0 keeps legacy fixtures behaving exactly as before.
    open_short_trade_count: int = 0
    daily_short_realized_pnl: float = 0.0


@dataclass(frozen=True)
class TradeDecision:
    allowed: bool
    reasons: list[str]


@dataclass(frozen=True)
class TradePlan:
    signal_id: int
    symbol: str
    side: str
    entry_price: float
    notional_usdt: float
    margin_usdt: float
    quantity: float
    stop_loss_price: float
    take_profit_price: float
    max_loss_usdt: float
    target_profit_usdt: float
    leverage: int


@dataclass(frozen=True)
class TradeState:
    trade_id: int
    symbol: str
    side: str
    entry_price: float
    stop_loss_price: float
    take_profit_price: float
    opened_at: datetime
    quantity: float
    # Managed-exit state persisted on the trade row. Mutable in DB; here
    # we just snapshot the latest values for this evaluation pass.
    breakeven_armed: bool = False
    trail_armed: bool = False
    trail_peak_pct: float = 0.0
    max_favorable_pct: float = 0.0
    max_adverse_pct: float = 0.0
    partial_closed: bool = False


@dataclass(frozen=True)
class TradeContext:
    """Inputs derived from market data since the trade opened.

    Centralizes the OI/CVD continuation signal so it can be reused across the
    paper exit loop and the live manage loop. Values default to "no signal" so
    that callers without OI/CVD coverage degrade to price-only checks rather
    than mis-firing on null data.
    """
    age_minutes: float
    current_price: float
    current_pct: float  # profit %, side-aware: +1.0 means trade is up 1%
    new_max_favorable_pct: float
    new_max_adverse_pct: float
    oi_pct_since_open: float | None
    cvd_since_open: float | None


@dataclass(frozen=True)
class ExitOutcome:
    status: str
    exit_price: float
    realized_pnl_usdt: float
    exit_reason: str


@dataclass(frozen=True)
class ManageAction:
    """Non-exit instruction returned by evaluate_managed_exit.

    `kind` is one of:
      - 'breakeven_arm': lift the software-side SL to entry. No exchange call
        is needed in this PR; the manage loop just records breakeven_armed=true
        so the next bar with price <= entry exits at market.
      - 'trail_arm': record the trailing-peak baseline; subsequent peaks update
        trail_peak_pct in the row.
    Reason is for the audit row so we can attribute behavior changes later.
    """
    kind: str
    reason: str
    new_stop_pct: float | None = None  # for breakeven_arm / trail_arm
    fraction: float | None = None  # for partial_close


@dataclass(frozen=True)
class ManagedExitResult:
    """One pass of the managed exit evaluator returns at most one outcome and
    zero or more state mutations. Outcome wins over actions when both fire so
    the caller never tries to manage a position it just closed."""
    outcome: ExitOutcome | None
    actions: tuple[ManageAction, ...]
    new_max_favorable_pct: float
    new_max_adverse_pct: float


def should_open_signal(signal: SignalSnapshot, cfg: AutoTraderConfig) -> TradeDecision:
    reasons: list[str] = []
    side = signal_trade_side(signal)

    if not cfg.enabled:
        reasons.append("auto_trader_disabled")
    if side == "BUY":
        if signal.transition != "watching->candidate":
            reasons.append("transition_not_first_candidate")
        if signal.signal_type != "opportunity":
            reasons.append("signal_type_not_opportunity")
        if signal.status not in ("candidate", "launched"):
            reasons.append("signal_status_not_tradeable")
        if signal.opportunity < cfg.min_opportunity:
            reasons.append("opportunity_too_low")
        if signal.control_risk >= cfg.max_control_risk:
            reasons.append("control_risk_too_high")
        if signal.short_build_risk >= cfg.max_short_build_risk:
            reasons.append("short_build_risk_too_high")
        if signal.position_safety < cfg.min_position_safety:
            reasons.append("position_safety_too_low")
        if signal.slippage_buy_100k > cfg.max_slippage_buy_pct:
            reasons.append("buy_slippage_too_high")
        if signal.has_active_risk_alert:
            reasons.append("active_risk_alert")
    elif side == "SELL":
        if not cfg.enable_short:
            reasons.append("short_disabled")
        if signal.transition != "watching->risk_alert":
            reasons.append("transition_not_short_risk_alert")
        # Type whitelist replaces the strict 'hidden_short' equality. Empty
        # default = ('hidden_short',), so legacy configs see the original
        # behavior. Operators can widen to e.g. ('hidden_short','control_risk')
        # to flow more samples while the numeric gates (sbr, opportunity,
        # control_risk) keep the obviously-bad signals out.
        if signal.signal_type not in cfg.accepted_short_signal_types:
            reasons.append(
                f"short_signal_type_not_accepted:{signal.signal_type}"
            )
        if signal.status != "risk_alert":
            reasons.append("signal_status_not_short_tradeable")
        if signal.short_build_risk < cfg.min_short_risk_for(signal.signal_type):
            reasons.append("short_risk_too_low")
        if signal.opportunity >= cfg.max_short_opportunity:
            reasons.append("opportunity_too_high_for_short")
        if signal.control_risk >= cfg.max_control_risk:
            reasons.append("control_risk_too_high")
        if signal.slippage_sell_100k > cfg.max_slippage_sell_pct:
            reasons.append("sell_slippage_too_high")
        # Phase A2 per-side breakers. 0 = inherit the unsuffixed gate.
        # When set, these fire INDEPENDENTLY of the portfolio-wide caps
        # below so a runaway short channel can be bounded without
        # halting longs (and vice versa).
        if (cfg.max_open_shorts > 0
                and signal.open_short_trade_count >= cfg.max_open_shorts):
            reasons.append("max_open_shorts_reached")
        if (cfg.daily_loss_stop_usdt_short > 0
                and signal.daily_short_realized_pnl
                <= -cfg.daily_loss_stop_usdt_short):
            reasons.append("daily_short_loss_stop")
    else:
        reasons.append("signal_side_unsupported")

    if (cfg.blocked_hours_utc and signal.signal_hour_utc >= 0
            and signal.signal_hour_utc in cfg.blocked_hours_utc):
        reasons.append(f"blocked_hour_utc:{signal.signal_hour_utc}")
    # Universe filters (Phase D). Each gate is no-op when the
    # threshold is 0/default OR the input data is None (cold-started
    # symbol). Missing data never auto-blocks — the operator opted in
    # to a filter, so we want the filter to fail closed only when we
    # actually have evidence the condition is violated.
    if (cfg.min_quote_volume_24h_usdt > 0
            and signal.quote_volume_24h_usdt is not None
            and signal.quote_volume_24h_usdt < cfg.min_quote_volume_24h_usdt):
        reasons.append("quote_volume_too_low")
    if (cfg.min_bid_depth_usdt > 0
            and signal.bid_depth_1_usdt is not None
            and signal.bid_depth_1_usdt < cfg.min_bid_depth_usdt):
        reasons.append("bid_depth_too_low")
    if (cfg.max_oi_burst_pct_1h > 0
            and signal.oi_burst_pct_1h is not None
            and signal.oi_burst_pct_1h > cfg.max_oi_burst_pct_1h):
        reasons.append(
            f"oi_burst_too_high:{signal.oi_burst_pct_1h:.0f}pct"
        )
    if (cfg.min_avg_bar_range_pct_1h > 0
            and signal.avg_bar_range_pct_1h > 0
            and signal.avg_bar_range_pct_1h < cfg.min_avg_bar_range_pct_1h):
        reasons.append("symbol_too_calm")
    # Funding-rate filters are per-side and have asymmetric defaults:
    # max_funding_rate_pct_long > 0 means "block BUY when funding is
    # too high"; min_funding_rate_pct_short = -100 is effectively
    # "off". Both check the live funding_rate from the latest 5m row;
    # None means we have no funding data so we don't block.
    if (side == "BUY" and cfg.max_funding_rate_pct_long > 0
            and signal.funding_rate_pct is not None
            and signal.funding_rate_pct > cfg.max_funding_rate_pct_long):
        reasons.append(
            f"funding_too_high_for_long:{signal.funding_rate_pct:.4f}"
        )
    if (side == "SELL"
            and cfg.min_funding_rate_pct_short > -100.0
            and signal.funding_rate_pct is not None
            and signal.funding_rate_pct < cfg.min_funding_rate_pct_short):
        reasons.append(
            f"funding_too_low_for_short:{signal.funding_rate_pct:.4f}"
        )
    if signal.symbol_cooldown_active:
        reasons.append("symbol_cooldown_active")
    if signal.symbol_open_trade_active:
        reasons.append("symbol_open_trade_active")
    if signal.open_trade_count >= cfg.max_open_trades:
        reasons.append("max_open_trades_reached")
    # 0 disables each portfolio circuit breaker. Without this, "0" would parse
    # as "halt on any red," because abs(0)==0 and pnl<=0 is true for every loss.
    if cfg.daily_loss_stop_usdt > 0 and signal.daily_realized_pnl <= -cfg.daily_loss_stop_usdt:
        reasons.append("daily_loss_stop")
    if cfg.weekly_loss_stop_usdt > 0 and signal.weekly_realized_pnl <= -cfg.weekly_loss_stop_usdt:
        reasons.append("weekly_loss_stop")
    if cfg.consecutive_loss_stop > 0 and signal.consecutive_losses >= cfg.consecutive_loss_stop:
        reasons.append("consecutive_loss_stop")
    if signal.latest_bar_lag_minutes > cfg.stale_bar_minutes:
        reasons.append("market_data_stale")
    if signal.entry_price <= 0 or signal.latest_price <= 0:
        reasons.append("invalid_price")
    else:
        chase_pct = cfg.chase_pct_for(signal.opportunity, side)
        if _entry_chase_pct(signal, side) > chase_pct:
            reasons.append("entry_chase_too_far")

    return TradeDecision(allowed=not reasons, reasons=reasons)


def _resolve_sl_tp_pct(
    signal: SignalSnapshot, cfg: AutoTraderConfig, side: str,
) -> tuple[float, float]:
    """Effective SL/TP percentages for this trade.

    Legacy path (vol_adaptive_sizing_enabled=False): use the per-side
    fixed values exactly as before.

    Vol-adaptive path: derive SL distance from realized 1h bar range.
      sl_pct = max(stop_loss_pct_floor, vol_sl_multiplier * avg_bar_range_pct_1h)
      tp_pct = max(take_profit_pct_floor, sl_pct * tp_to_sl_ratio)
    A fixed per-side stop_loss_pct_short / take_profit_pct_short override
    still wins if set — operator escape hatch for one specific side.
    If avg_bar_range_pct_1h is 0 (no kline coverage yet) the formula
    collapses to the floor, so vol-adaptive degrades safely on cold start.
    """
    side_sl = cfg.stop_loss_pct_for(side)
    side_tp = cfg.take_profit_pct_for(side)
    if side_sl <= 0:
        raise ValueError(f"stop_loss_pct for {side} must be positive")
    if side_tp <= 0:
        raise ValueError(f"take_profit_pct for {side} must be positive")

    if not cfg.vol_adaptive_sizing_enabled:
        return side_sl, side_tp

    # Per-side override beats vol-derived value: lets the operator pin
    # short SL/TP at e.g. 3.0/5.0 while letting longs flex with vol.
    if side == "SELL" and cfg.stop_loss_pct_short > 0:
        sl_pct = cfg.stop_loss_pct_short
    else:
        vol_sl = max(cfg.vol_sl_multiplier, 0.0) * max(signal.avg_bar_range_pct_1h, 0.0)
        sl_pct = max(cfg.stop_loss_pct_floor, vol_sl)
        if sl_pct <= 0:
            sl_pct = side_sl  # last-resort fallback to legacy fixed value

    if side == "SELL" and cfg.take_profit_pct_short > 0:
        tp_pct = cfg.take_profit_pct_short
    else:
        ratio_tp = sl_pct * max(cfg.tp_to_sl_ratio, 0.0)
        tp_pct = max(cfg.take_profit_pct_floor, ratio_tp)
        if tp_pct <= 0:
            tp_pct = side_tp

    return sl_pct, tp_pct


def _resolve_notional(
    signal: SignalSnapshot, cfg: AutoTraderConfig, sl_pct: float, side: str,
) -> float:
    """Notional in USDT for this trade.

    Vol-adaptive path: notional = risk_per_trade_usdt / (sl_pct / 100)
      so every trade risks the same dollar amount at SL hit, regardless
      of symbol vol. This is the whole point of vol-adaptive sizing —
      without it, fixed-margin × wider-SL on volatile symbols means
      bigger absolute losses.

    Legacy path: keep the original margin → notional → risk-per-trade
      fallback chain unchanged.

    Vol-adaptive sizing is then capped by position_margin_usdt * leverage
    when that explicit per-symbol margin budget is configured, so calm
    symbols cannot expand past the operator's max position size.

    The score-tier multiplier (high/mid/low) is applied LAST, AFTER the
    cap. Order matters: if we multiplied by tier first and then capped,
    every tier on a calm symbol would collapse to the same capped
    notional (low/mid/high * 225 → all min'd to 60), silently disabling
    tier sizing in exactly the regime where the cap binds. Cap-first /
    tier-last preserves the "weak signals get smaller size" semantic
    even when the cap is in play.
    """
    side_margin = cfg.position_margin_for(side)
    if cfg.vol_adaptive_sizing_enabled and sl_pct > 0 and cfg.risk_per_trade_usdt > 0:
        notional = cfg.risk_per_trade_usdt / (sl_pct / 100)
    elif side_margin > 0:
        notional = side_margin * cfg.leverage
    elif cfg.position_notional_usdt > 0:
        notional = cfg.position_notional_usdt
    else:
        notional = cfg.risk_per_trade_usdt / (sl_pct / 100)

    if cfg.vol_adaptive_sizing_enabled and side_margin > 0:
        notional = min(notional, side_margin * cfg.leverage)

    strength = (
        signal.short_build_risk if side == "SELL" else signal.opportunity
    )
    notional *= cfg.tier_multiplier_for(strength)
    return notional


def build_trade_plan(signal: SignalSnapshot, cfg: AutoTraderConfig) -> TradePlan:
    if cfg.stop_loss_pct <= 0:
        raise ValueError("stop_loss_pct must be positive")
    if cfg.take_profit_pct <= 0:
        raise ValueError("take_profit_pct must be positive")
    if cfg.leverage <= 0:
        raise ValueError("leverage must be positive")
    if signal.latest_price <= 0:
        raise ValueError("latest_price must be positive")

    side = signal_trade_side(signal)
    if side not in ("BUY", "SELL"):
        raise ValueError(f"Unsupported trade side: {side}")

    sl_pct, tp_pct = _resolve_sl_tp_pct(signal, cfg, side)
    notional = _resolve_notional(signal, cfg, sl_pct, side)
    margin = notional / cfg.leverage
    quantity = notional / signal.latest_price
    if side == "BUY":
        stop_loss = signal.latest_price * (1 - sl_pct / 100)
        take_profit = signal.latest_price * (1 + tp_pct / 100)
    else:
        stop_loss = signal.latest_price * (1 + sl_pct / 100)
        take_profit = signal.latest_price * (1 - tp_pct / 100)
    max_loss = notional * sl_pct / 100
    target_profit = notional * tp_pct / 100

    return TradePlan(
        signal_id=signal.signal_id,
        symbol=signal.symbol,
        side=side,
        entry_price=_round_money(signal.latest_price),
        notional_usdt=_round_money(notional),
        margin_usdt=_round_money(margin),
        quantity=_round_money(quantity),
        stop_loss_price=_round_money(stop_loss),
        take_profit_price=_round_money(take_profit),
        max_loss_usdt=_round_money(max_loss),
        target_profit_usdt=_round_money(target_profit),
        leverage=cfg.leverage,
    )


def evaluate_paper_exit(
    trade: TradeState,
    *,
    bar_ts: datetime,
    high: float,
    low: float,
    close: float,
    max_hold_hours: int,
) -> ExitOutcome | None:
    """Legacy SL/TP/max-hold paper evaluator.

    Retained for the existing paper exit loop's intra-bar SL/TP check and for
    callers that have no OI/CVD context. The managed-exit logic lives in
    evaluate_managed_exit and runs *in addition to* this one — that function
    handles 15m failure, 60m aging, breakeven, and trailing.
    """
    if trade.side == "BUY":
        if low <= trade.stop_loss_price:
            return _exit(trade, "sl_hit", trade.stop_loss_price, "stop_loss")
        if high >= trade.take_profit_price:
            return _exit(trade, "tp_hit", trade.take_profit_price, "take_profit")
    elif trade.side == "SELL":
        if high >= trade.stop_loss_price:
            return _exit(trade, "sl_hit", trade.stop_loss_price, "stop_loss")
        if low <= trade.take_profit_price:
            return _exit(trade, "tp_hit", trade.take_profit_price, "take_profit")
    else:
        raise ValueError(f"Unsupported paper side: {trade.side}")

    age_hours = _age_minutes(trade.opened_at, bar_ts) / 60.0
    if age_hours >= max_hold_hours:
        return _exit(trade, "time_exit", close, "max_hold")
    return None


def evaluate_managed_exit(
    trade: TradeState,
    *,
    ctx: TradeContext,
    cfg: AutoTraderConfig,
) -> ManagedExitResult:
    """Apply the managed-exit overlays for *long* trades: 15m failure, 60m
    aging, breakeven, trailing partial-close.

    Returns at most one ExitOutcome plus zero or more ManageActions. The
    caller (paper exit loop / live manage loop) is responsible for cancelling
    SL/TP orders, issuing market closes, and persisting MFE/MAE/state. All
    thresholds default to 0/false in AutoTraderConfig so this function is a
    no-op for callers that have not opted in. Shorts must use
    `evaluate_managed_exit_short` — the OI/CVD follow-through signal is
    inverted there.
    """
    if trade.side != "BUY":
        raise ValueError(
            f"evaluate_managed_exit expects long trades; got side={trade.side!r}. "
            "Use evaluate_managed_exit_short for SELL."
        )

    actions: list[ManageAction] = []

    # 1) Software breakeven: once MFE crossed the arm threshold, treat entry
    # price as the new floor. The exchange SL stays in place as a backstop;
    # this overlay fires earlier so we don't give back the full SL distance.
    if (
        cfg.breakeven_arm_mfe_pct > 0
        and trade.breakeven_armed
        and ctx.current_pct <= 0
    ):
        return ManagedExitResult(
            outcome=_exit(trade, "managed_exit", ctx.current_price, "breakeven_stop"),
            actions=(),
            new_max_favorable_pct=ctx.new_max_favorable_pct,
            new_max_adverse_pct=ctx.new_max_adverse_pct,
        )

    # Trailing-arm exit: peak crossed trail_arm_mfe_pct and current has
    # given back trail_giveback_pct from peak.
    if (
        cfg.trail_arm_mfe_pct > 0
        and cfg.trail_giveback_pct > 0
        and trade.trail_armed
        and trade.trail_peak_pct - ctx.current_pct >= cfg.trail_giveback_pct
    ):
        return ManagedExitResult(
            outcome=_exit(trade, "managed_exit", ctx.current_price, "trail_giveback"),
            actions=(),
            new_max_favorable_pct=ctx.new_max_favorable_pct,
            new_max_adverse_pct=ctx.new_max_adverse_pct,
        )

    # 2) 15m failure exit: only after the configured window so we don't punish
    # normal noise immediately post-fill. Two independent triggers:
    #   - price drop alone (decisive)
    #   - OI drop AND CVD turning net seller (confluence)
    if (
        cfg.early_exit_minutes > 0
        and ctx.age_minutes >= cfg.early_exit_minutes
    ):
        if (
            cfg.early_exit_price_drop_pct > 0
            and ctx.current_pct <= -cfg.early_exit_price_drop_pct
        ):
            return ManagedExitResult(
                outcome=_exit(trade, "managed_exit", ctx.current_price, "early_price_fail"),
                actions=(),
                new_max_favorable_pct=ctx.new_max_favorable_pct,
                new_max_adverse_pct=ctx.new_max_adverse_pct,
            )
        if (
            cfg.early_exit_oi_drop_pct > 0
            and ctx.oi_pct_since_open is not None
            and ctx.oi_pct_since_open <= -cfg.early_exit_oi_drop_pct
            and ctx.cvd_since_open is not None
            and ctx.cvd_since_open < 0
        ):
            return ManagedExitResult(
                outcome=_exit(trade, "managed_exit", ctx.current_price, "early_oi_cvd_fail"),
                actions=(),
                new_max_favorable_pct=ctx.new_max_favorable_pct,
                new_max_adverse_pct=ctx.new_max_adverse_pct,
            )

    # 3) 60m aging exit: price stuck non-positive AND OI has retreated, or
    # the trade hasn't built any meaningful MFE while OI is leaking. The
    # cutoff in the analysis was "median SL hold = 142m"; 60m is the first
    # honest checkpoint to stop bleeding.
    if (
        cfg.aging_exit_minutes > 0
        and ctx.age_minutes >= cfg.aging_exit_minutes
        and ctx.oi_pct_since_open is not None
        and ctx.oi_pct_since_open <= -cfg.aging_exit_oi_drop_pct
        and (
            ctx.current_pct <= 0
            or ctx.new_max_favorable_pct < cfg.aging_exit_mfe_floor_pct
        )
    ):
        return ManagedExitResult(
            outcome=_exit(trade, "managed_exit", ctx.current_price, "aging_no_follow"),
            actions=(),
            new_max_favorable_pct=ctx.new_max_favorable_pct,
            new_max_adverse_pct=ctx.new_max_adverse_pct,
        )

    # 4) State arms (no exit). Order matters: breakeven arms first so the
    # trail-arm path can still fire later in the same pass once MFE keeps
    # climbing.
    if (
        cfg.breakeven_arm_mfe_pct > 0
        and not trade.breakeven_armed
        and ctx.new_max_favorable_pct >= cfg.breakeven_arm_mfe_pct
    ):
        actions.append(ManageAction(
            kind="breakeven_arm",
            reason=f"mfe_{ctx.new_max_favorable_pct:.2f}_ge_{cfg.breakeven_arm_mfe_pct:.2f}",
            new_stop_pct=0.0,
        ))

    if (
        cfg.trail_arm_mfe_pct > 0
        and not trade.trail_armed
        and ctx.new_max_favorable_pct >= cfg.trail_arm_mfe_pct
    ):
        actions.append(ManageAction(
            kind="trail_arm",
            reason=f"mfe_{ctx.new_max_favorable_pct:.2f}_ge_{cfg.trail_arm_mfe_pct:.2f}",
            new_stop_pct=max(0.0, ctx.new_max_favorable_pct - cfg.trail_giveback_pct),
        ))

    return ManagedExitResult(
        outcome=None,
        actions=tuple(actions),
        new_max_favorable_pct=ctx.new_max_favorable_pct,
        new_max_adverse_pct=ctx.new_max_adverse_pct,
    )


def evaluate_managed_exit_short(
    trade: TradeState,
    *,
    ctx: TradeContext,
    cfg: AutoTraderConfig,
) -> ManagedExitResult:
    """Managed-exit overlays for *short* trades.

    Mirrors the long evaluator with two structural inversions:

      - OI follow-through: a successful short sees OI deflate as crowded
        longs unwind; a failing short sees OI keep rising as the
        distribution gets absorbed. So early/aging exits trigger on OI
        *rising* (not dropping) and the confluence CVD signal flips to
        net-buyer (cvd > 0, not < 0).
      - Price-direction: `ctx.current_pct` is already profit-based (positive
        means the short is winning), so the breakeven / trail / drawdown
        comparisons are the same shape as the long version, just keyed off
        `_short` config knobs so the two sides can be tuned independently.

    All thresholds default to 0 = off; an environment overlay must opt in.
    """
    if trade.side != "SELL":
        raise ValueError(
            f"evaluate_managed_exit_short expects short trades; got side={trade.side!r}. "
            "Use evaluate_managed_exit for BUY."
        )

    actions: list[ManageAction] = []

    # 1) Software breakeven: once profit MFE crossed the arm threshold,
    # treat entry price as the new floor. The exchange SL (price > entry)
    # stays as the hard backstop; this overlay fires earlier so we don't
    # give back the full SL distance on a covered short.
    if (
        cfg.breakeven_arm_mfe_pct_short > 0
        and trade.breakeven_armed
        and ctx.current_pct <= 0
    ):
        return ManagedExitResult(
            outcome=_exit(trade, "managed_exit", ctx.current_price, "breakeven_stop"),
            actions=(),
            new_max_favorable_pct=ctx.new_max_favorable_pct,
            new_max_adverse_pct=ctx.new_max_adverse_pct,
        )

    # Trailing-arm exit: profit peak crossed trail_arm_mfe_pct_short and
    # current profit has given back trail_giveback_pct_short from peak.
    if (
        cfg.trail_arm_mfe_pct_short > 0
        and cfg.trail_giveback_pct_short > 0
        and trade.trail_armed
        and trade.trail_peak_pct - ctx.current_pct >= cfg.trail_giveback_pct_short
    ):
        return ManagedExitResult(
            outcome=_exit(trade, "managed_exit", ctx.current_price, "trail_giveback"),
            actions=(),
            new_max_favorable_pct=ctx.new_max_favorable_pct,
            new_max_adverse_pct=ctx.new_max_adverse_pct,
        )

    # 2) Early failure exit (price-side). Independent from the OI confluence
    # below: a quick adverse move alone is decisive enough to abort even if
    # OI hasn't reacted yet. Threshold is in profit-drawdown terms — for a
    # short that means price rose by `early_exit_price_rise_pct`.
    if (
        cfg.early_exit_minutes_short > 0
        and ctx.age_minutes >= cfg.early_exit_minutes_short
    ):
        if (
            cfg.early_exit_price_rise_pct > 0
            and ctx.current_pct <= -cfg.early_exit_price_rise_pct
        ):
            return ManagedExitResult(
                outcome=_exit(trade, "managed_exit", ctx.current_price, "early_price_fail"),
                actions=(),
                new_max_favorable_pct=ctx.new_max_favorable_pct,
                new_max_adverse_pct=ctx.new_max_adverse_pct,
            )
        # OI / CVD confluence: distribution absorbed. OI continues to climb
        # AND CVD turned net-buyer after entry — the exact opposite of the
        # long-side "OI deflates + sellers take over" pattern.
        if (
            cfg.early_exit_oi_rise_pct > 0
            and ctx.oi_pct_since_open is not None
            and ctx.oi_pct_since_open >= cfg.early_exit_oi_rise_pct
            and ctx.cvd_since_open is not None
            and ctx.cvd_since_open > 0
        ):
            return ManagedExitResult(
                outcome=_exit(trade, "managed_exit", ctx.current_price, "early_oi_cvd_fail"),
                actions=(),
                new_max_favorable_pct=ctx.new_max_favorable_pct,
                new_max_adverse_pct=ctx.new_max_adverse_pct,
            )

    # 3) Aging exit: the short hasn't paid out (profit <= 0 or peak below
    # MFE floor) AND OI failed to deflate — i.e. it kept rising past
    # `aging_exit_oi_rise_pct`. This catches the equivalent of "dragging
    # out a loss" on the short side: the distribution is being eaten and
    # we've already lost the follow-through window.
    if (
        cfg.aging_exit_minutes_short > 0
        and ctx.age_minutes >= cfg.aging_exit_minutes_short
        and ctx.oi_pct_since_open is not None
        and ctx.oi_pct_since_open >= cfg.aging_exit_oi_rise_pct
        and (
            ctx.current_pct <= 0
            or ctx.new_max_favorable_pct < cfg.aging_exit_mfe_floor_pct_short
        )
    ):
        return ManagedExitResult(
            outcome=_exit(trade, "managed_exit", ctx.current_price, "aging_no_follow"),
            actions=(),
            new_max_favorable_pct=ctx.new_max_favorable_pct,
            new_max_adverse_pct=ctx.new_max_adverse_pct,
        )

    # 4) State arms (no exit). Same ordering as the long evaluator so a
    # single pass can arm breakeven now and trail on the next poll once
    # MFE keeps climbing.
    if (
        cfg.breakeven_arm_mfe_pct_short > 0
        and not trade.breakeven_armed
        and ctx.new_max_favorable_pct >= cfg.breakeven_arm_mfe_pct_short
    ):
        actions.append(ManageAction(
            kind="breakeven_arm",
            reason=f"mfe_{ctx.new_max_favorable_pct:.2f}_ge_{cfg.breakeven_arm_mfe_pct_short:.2f}",
            new_stop_pct=0.0,
        ))

    if (
        cfg.trail_arm_mfe_pct_short > 0
        and not trade.trail_armed
        and ctx.new_max_favorable_pct >= cfg.trail_arm_mfe_pct_short
    ):
        actions.append(ManageAction(
            kind="trail_arm",
            reason=f"mfe_{ctx.new_max_favorable_pct:.2f}_ge_{cfg.trail_arm_mfe_pct_short:.2f}",
            new_stop_pct=max(0.0, ctx.new_max_favorable_pct - cfg.trail_giveback_pct_short),
        ))

    return ManagedExitResult(
        outcome=None,
        actions=tuple(actions),
        new_max_favorable_pct=ctx.new_max_favorable_pct,
        new_max_adverse_pct=ctx.new_max_adverse_pct,
    )


def build_trade_context(
    trade: TradeState,
    *,
    now_ts: datetime,
    current_price: float,
    bar_high: float,
    bar_low: float,
    oi_pct_since_open: float | None,
    cvd_since_open: float | None,
) -> TradeContext:
    """Bundles the per-bar inputs into a TradeContext, including the running
    MFE/MAE update. Callers pass the latest bar high/low so intra-bar peaks
    are not dropped between polls.

    All percentages are *profit-based* (positive = winning) regardless of
    side. For longs that matches the legacy price-change math 1:1; for shorts
    we sign-flip so the managed-exit evaluator can reuse the same
    `current_pct <= -threshold` comparisons across both sides.
    """
    if trade.entry_price <= 0:
        raise ValueError("entry_price must be positive")
    sign = 1.0 if trade.side == "BUY" else -1.0
    high_pct_raw = (bar_high / trade.entry_price - 1) * 100 if bar_high > 0 else 0.0
    low_pct_raw = (bar_low / trade.entry_price - 1) * 100 if bar_low > 0 else 0.0
    cur_pct = (current_price / trade.entry_price - 1) * 100 * sign if current_price > 0 else 0.0
    # For shorts, the bar's *low* is the best (most favorable) price and the
    # *high* is the worst. Compute the per-side favorable / adverse pcts so
    # MFE/MAE bookkeeping stays direction-agnostic at storage time.
    if trade.side == "BUY":
        favorable_pct = high_pct_raw
        adverse_pct = low_pct_raw
    else:
        favorable_pct = -low_pct_raw
        adverse_pct = -high_pct_raw
    new_mfe = max(trade.max_favorable_pct, favorable_pct, cur_pct)
    new_mae = min(trade.max_adverse_pct, adverse_pct, cur_pct)
    return TradeContext(
        age_minutes=_age_minutes(trade.opened_at, now_ts),
        current_price=float(current_price),
        current_pct=cur_pct,
        new_max_favorable_pct=new_mfe,
        new_max_adverse_pct=new_mae,
        oi_pct_since_open=oi_pct_since_open,
        cvd_since_open=cvd_since_open,
    )


def _age_minutes(opened_at: datetime, now_ts: datetime) -> float:
    opened = opened_at if opened_at.tzinfo else opened_at.replace(tzinfo=timezone.utc)
    now = now_ts if now_ts.tzinfo else now_ts.replace(tzinfo=timezone.utc)
    return (now - opened).total_seconds() / 60.0


def _exit(trade: TradeState, status: str, exit_price: float, reason: str) -> ExitOutcome:
    if trade.side == "BUY":
        pnl = (float(exit_price) - trade.entry_price) * trade.quantity
    elif trade.side == "SELL":
        pnl = (trade.entry_price - float(exit_price)) * trade.quantity
    else:
        raise ValueError(f"Unsupported trade side: {trade.side}")
    return ExitOutcome(
        status=status,
        exit_price=_round_money(exit_price),
        realized_pnl_usdt=_round_money(pnl),
        exit_reason=reason,
    )


def signal_trade_side(signal: SignalSnapshot) -> str:
    if signal.signal_type == "opportunity":
        return "BUY"
    if signal.signal_type in ("hidden_short", "control_risk"):
        return "SELL"
    return ""


def _entry_chase_pct(signal: SignalSnapshot, side: str) -> float:
    if side == "SELL":
        return max(0.0, (signal.entry_price / signal.latest_price - 1) * 100)
    return max(0.0, (signal.latest_price / signal.entry_price - 1) * 100)
