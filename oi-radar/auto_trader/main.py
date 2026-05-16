from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import asyncpg

from auto_trader.exchange import (
    BinanceFuturesExecutor,
    ExchangeError,
    InsufficientMarginError,
    PaperExecutor,
    close_side,
    hedge_position_side,
)
from auto_trader.risk import (
    AutoTraderConfig,
    ManageAction,
    TradeState,
    build_trade_context,
    evaluate_managed_exit_short,
    build_trade_plan,
    evaluate_managed_exit,
    evaluate_paper_exit,
    should_open_signal,
)
from auto_trader.store import (
    LiveTradeRow,
    StaleEntryUnknown,
    close_live_trade,
    close_trade,
    fetch_latest_bar_after_open,
    fetch_market_context_since_open,
    fetch_open_live_trades,
    fetch_open_paper_trades,
    fetch_signal_snapshot,
    fetch_stale_entry_unknown_trades,
    persist_managed_state,
    record_open_trade,
    record_pending_trade,
    record_rejection,
    update_trade_status,
)
from common.config import ConfigLoader, require_dsn
from common.db import get_pool, write_alert
from common.notify import send_notify


AUTO_TRADE_CHANNEL = "auto_trade_emit"

_ALGO_GONE = "gone"
_ALGO_FIRED = "fired"
_ALGO_UNKNOWN = "unknown"
_ALGO_FIRED_STATUSES = {"FILLED", "TRIGGERED"}
_ALGO_GONE_STATUSES = {"CANCELED", "EXPIRED", "REJECTED"}


log = logging.getLogger("auto_trader")


class AutoTraderService:
    def __init__(self, cfg: ConfigLoader):
        self._cfg = cfg
        # Pre-flight margin breaker. Counts consecutive InsufficientMarginError
        # rejections on live signals; trips a paused-until window after the
        # configured threshold. Pause prevents the bot from burning Binance
        # rate-limit + analytics.auto_trades rows while the account is empty.
        self._consecutive_insufficient_margin: int = 0
        self._paused_until: datetime | None = None

    async def run(self):
        dsn = require_dsn(self._cfg.get())
        pool = await get_pool(dsn)
        await asyncio.gather(
            self._listen_loop(pool, dsn),
            self._paper_exit_loop(pool),
            self._live_reconcile_loop(pool),
            self._live_manage_loop(pool),
        )

    async def _listen_loop(self, pool: asyncpg.Pool, dsn: str):
        while True:
            try:
                conn = await asyncpg.connect(dsn)
                try:
                    queue: asyncio.Queue[str] = asyncio.Queue()

                    def _on_notify(_conn, _pid, _channel, payload):
                        queue.put_nowait(payload)

                    await conn.add_listener('signal_emit', _on_notify)
                    log.info("Auto trader listening on signal_emit")
                    while True:
                        try:
                            payload = await asyncio.wait_for(queue.get(), timeout=30)
                        except asyncio.TimeoutError:
                            if conn.is_closed():
                                raise ConnectionError("LISTEN connection closed")
                            await conn.execute("SELECT 1")
                            continue
                        await self._process_signal(pool, payload)
                finally:
                    if not conn.is_closed():
                        await conn.close()
            except Exception as exc:
                log.error("Auto trader LISTEN connection lost: %s; reconnecting in 5s", exc)
                await asyncio.sleep(5)

    async def _process_signal(self, pool: asyncpg.Pool, payload_str: str):
        try:
            msg = json.loads(payload_str)
            transition = str(msg.get("transition") or "")
            symbol = str(msg.get("symbol") or "").upper()
            signal_id = int(msg.get("signal_id") or 0)
        except Exception as exc:
            log.warning("Ignoring invalid signal payload: %s", exc)
            return

        raw_cfg = self._cfg.get()
        cfg = AutoTraderConfig.from_mapping(raw_cfg.get("auto_trader", {}))
        if not cfg.enabled:
            return
        if not _entry_transition_allowed(transition, cfg) or not symbol or signal_id <= 0:
            return
        # Margin-pause: drop signals silently while the cool-down window is
        # active. We intentionally do NOT write rejection rows here —
        # otherwise a multi-hour empty-account event piles up dozens of
        # `rejected:margin_paused` records that swamp normal-edge analytics.
        if self._margin_paused_now():
            return

        schema = raw_cfg.get("db", {}).get("schema", "default")
        try:
            snapshot = await fetch_signal_snapshot(
                pool,
                signal_id=signal_id,
                symbol=symbol,
                transition=transition,
                target_ts=_parse_ts(msg.get("ts")),
                cfg=cfg,
                schema=schema,
            )
            if snapshot is None:
                await write_alert(pool, "auto_trader", "warning",
                                  f"{symbol} signal {signal_id} missing score/market rows", schema)
                return

            decision = should_open_signal(snapshot, cfg)
            if not decision.allowed:
                await record_rejection(pool, signal=snapshot, reasons=decision.reasons,
                                       dry_run=cfg.dry_run, schema=schema)
                log.info("Auto trader rejected %s signal %s: %s",
                         symbol, signal_id, ",".join(decision.reasons))
                await self._emit_auto_trade(
                    pool,
                    cfg=cfg,
                    event="reject",
                    trade_id=None,
                    signal_id=signal_id,
                    symbol=symbol,
                    status="rejected",
                )
                return

            plan = build_trade_plan(snapshot, cfg)
            mode = "dry_run" if cfg.dry_run else "live"
            executor = self._executor(raw_cfg, cfg)

            # Live-only margin pre-flight. The executor inspects free
            # margin BEFORE we record_pending_trade / fire MARKET, so a
            # margin miss looks like any other rejection: clean
            # auto_trades row with status='rejected', reason
            # 'insufficient_margin', no entry_unknown ghost on the books.
            if not cfg.dry_run and isinstance(executor, BinanceFuturesExecutor):
                try:
                    await executor.preflight_open(plan, cfg)
                except InsufficientMarginError as exc:
                    await self._handle_insufficient_margin(
                        pool, cfg=cfg, snapshot=snapshot, exc=exc, schema=schema,
                    )
                    return
                except ExchangeError as exc:
                    # If the balance call itself failed (rate limit, transient
                    # network), do NOT block the trade — let open_trade run
                    # its existing error path. The point of pre-flight is to
                    # catch the deterministic empty-account case, not to add
                    # a new single-point-of-failure on top of MARKET entry.
                    log.warning("Margin pre-flight unavailable for %s signal %s: %s",
                                snapshot.symbol, snapshot.signal_id, exc)
                else:
                    # Successful pre-flight resets the consecutive counter so
                    # a single recovered account doesn't keep us paused.
                    self._consecutive_insufficient_margin = 0

            # For live mode, write a pending audit row BEFORE touching the exchange
            # so a DB outage post-fill cannot leave the position completely off-record.
            pending_id: int | None = None
            if not cfg.dry_run:
                pending_id = await record_pending_trade(pool, plan=plan, mode=mode, schema=schema)

            try:
                result = await executor.open_trade(plan, cfg)
            except Exception as exc:
                if pending_id is not None:
                    status, error = _live_execution_error_status(exc)
                    await update_trade_status(pool, trade_id=pending_id, status=status,
                                              error=error, schema=schema)
                # -2019 at MARKET means preflight passed but free margin
                # changed under us. Trip the same breaker so a flapping
                # account still escalates to pause + alert.
                if not cfg.dry_run and _is_margin_insufficient_error(exc):
                    await self._record_margin_miss(
                        pool, cfg=cfg, schema=schema,
                        detail=f"-2019 at MARKET for {snapshot.symbol} "
                               f"signal {snapshot.signal_id}",
                    )
                raise

            trade_id = await record_open_trade(pool, plan=plan, result=result, schema=schema)
            log.info("Auto trader recorded %s trade %s for %s signal %s status=%s",
                     result.mode, trade_id, symbol, signal_id, result.status)
            if result.status == "protect_failed":
                await write_alert(pool, "auto_trader", "error",
                                  f"{symbol} signal {signal_id}: SL/TP attach failed; "
                                  f"position force-closed ({result.error})", schema)
                await self._emit_auto_trade(
                    pool,
                    cfg=cfg,
                    event="close",
                    trade_id=trade_id,
                    signal_id=signal_id,
                    symbol=symbol,
                    status="protect_failed",
                )
            elif result.status == "open":
                await self._emit_auto_trade(
                    pool,
                    cfg=cfg,
                    event="open",
                    trade_id=trade_id,
                    signal_id=signal_id,
                    symbol=symbol,
                    status="open",
                )
        except Exception as exc:
            log.exception("Auto trader failed for %s signal %s", symbol, signal_id)
            await write_alert(pool, "auto_trader", "error", f"{symbol} signal {signal_id}: {exc}", schema)

    def _margin_paused_now(self) -> bool:
        if self._paused_until is None:
            return False
        if datetime.now(timezone.utc) >= self._paused_until:
            self._paused_until = None
            self._consecutive_insufficient_margin = 0
            return False
        return True

    async def _handle_insufficient_margin(
        self,
        pool: asyncpg.Pool,
        *,
        cfg: AutoTraderConfig,
        snapshot,
        exc: InsufficientMarginError,
        schema: str,
    ) -> None:
        """Pre-flight rejection path: clean `rejected` row, increment
        breaker, maybe trip pause. Trades already gated out (cooldown,
        max_open, etc.) never reach pre-flight, so the counter genuinely
        measures "account is too small for the current sizing regime."""
        await record_rejection(
            pool, signal=snapshot,
            reasons=[f"insufficient_margin:avail={exc.available:.2f}/need={exc.required:.2f}"],
            dry_run=cfg.dry_run, schema=schema,
        )
        log.info("Auto trader rejected %s signal %s: insufficient_margin "
                 "(available=%.4f required=%.4f)",
                 snapshot.symbol, snapshot.signal_id, exc.available, exc.required)
        await self._emit_auto_trade(
            pool, cfg=cfg, event="reject", trade_id=None,
            signal_id=snapshot.signal_id, symbol=snapshot.symbol, status="rejected",
        )
        await self._record_margin_miss(
            pool, cfg=cfg, schema=schema,
            detail=f"available={exc.available:.2f} required={exc.required:.2f}",
        )

    async def _record_margin_miss(
        self, pool: asyncpg.Pool, *, cfg: AutoTraderConfig, schema: str, detail: str,
    ) -> None:
        """Bump the breaker counter and trip pause if threshold reached.
        Shared by the preflight-rejection path and the -2019 MARKET race
        path so a mix of both still arms the breaker correctly."""
        self._consecutive_insufficient_margin += 1
        threshold = max(int(cfg.insufficient_margin_pause_threshold), 0)
        if not threshold or self._consecutive_insufficient_margin < threshold:
            return
        pause_minutes = max(float(cfg.insufficient_margin_pause_minutes), 0.0)
        if pause_minutes <= 0:
            return
        self._paused_until = (
            datetime.now(timezone.utc) + _minutes_timedelta(pause_minutes)
        )
        await write_alert(
            pool, "auto_trader", "error",
            f"Auto trader paused for {pause_minutes:.0f} min after "
            f"{self._consecutive_insufficient_margin} consecutive "
            f"insufficient_margin events ({detail}). "
            f"Top up the futures wallet or reduce position_margin_usdt.",
            schema,
        )
        log.error("Auto trader paused until %s after %d consecutive "
                  "insufficient_margin", self._paused_until,
                  self._consecutive_insufficient_margin)

    async def _paper_exit_loop(self, pool: asyncpg.Pool):
        while True:
            try:
                raw_cfg = self._cfg.get()
                cfg = AutoTraderConfig.from_mapping(raw_cfg.get("auto_trader", {}))
                sleep_seconds = float(raw_cfg.get("auto_trader", {}).get("paper_exit_poll_seconds", 60))
                if not cfg.enabled or not cfg.dry_run:
                    await asyncio.sleep(sleep_seconds)
                    continue
                schema = raw_cfg.get("db", {}).get("schema", "default")
                trades = await fetch_open_paper_trades(pool, schema=schema)
                for trade in trades:
                    await self._paper_exit_one(pool, trade, cfg, schema=schema)
                await asyncio.sleep(sleep_seconds)
            except Exception as exc:
                log.error("Paper exit loop error: %s", exc)
                await asyncio.sleep(60)

    async def _paper_exit_one(self, pool: asyncpg.Pool, trade: TradeState,
                              cfg: AutoTraderConfig, *, schema: str) -> None:
        # SL/TP/max-hold gate first: these are intra-bar truths that only the
        # latest *bar after open* can answer. The managed evaluator deals with
        # follow-through, not wick fills.
        bar = await fetch_latest_bar_after_open(pool, trade, schema=schema)
        if not bar:
            return
        outcome = evaluate_paper_exit(
            trade,
            bar_ts=bar["ts"],
            high=float(bar["high"] or 0),
            low=float(bar["low"] or 0),
            close=float(bar["close"] or 0),
            max_hold_hours=cfg.max_hold_hours_for(trade.side),
        )
        if outcome:
            await close_trade(pool, trade_id=trade.trade_id, outcome=outcome, schema=schema)
            return

        ctx_data = await fetch_market_context_since_open(
            pool, symbol=trade.symbol, opened_at=trade.opened_at, schema=schema,
        )
        latest = ctx_data["bar"]
        if not latest:
            return
        ctx = build_trade_context(
            trade,
            now_ts=latest["ts"],
            current_price=latest["close"],
            bar_high=latest["high"],
            bar_low=latest["low"],
            oi_pct_since_open=ctx_data["oi_pct_since_open"],
            cvd_since_open=ctx_data["cvd_since_open"],
        )
        if trade.side == "SELL":
            result = evaluate_managed_exit_short(trade, ctx=ctx, cfg=cfg)
        else:
            result = evaluate_managed_exit(trade, ctx=ctx, cfg=cfg)
        await self._apply_manage_actions(
            pool, trade=trade, actions=result.actions,
            new_mfe=result.new_max_favorable_pct,
            new_mae=result.new_max_adverse_pct,
            schema=schema,
        )
        if result.outcome:
            await close_trade(pool, trade_id=trade.trade_id,
                              outcome=result.outcome, schema=schema)

    async def _apply_manage_actions(
        self, pool: asyncpg.Pool, *, trade: TradeState,
        actions: tuple[ManageAction, ...],
        new_mfe: float, new_mae: float, schema: str,
    ) -> None:
        """Persist MFE/MAE update and any state-arm actions in one call.

        We always persist MFE/MAE (even with no actions) so analytics can
        compute the MFE/MAE distribution from auto_trades alone — the report
        currently has to recompute it from kline data.
        """
        breakeven: bool | None = None
        trail: bool | None = None
        peak: float | None = None
        partial: bool | None = None
        reason: str | None = None
        for action in actions:
            if action.kind == "breakeven_arm":
                breakeven = True
                reason = action.reason
            elif action.kind == "trail_arm":
                trail = True
                peak = action.new_stop_pct
                reason = action.reason if reason is None else f"{reason};{action.reason}"
            elif action.kind == "partial_close":
                partial = True
                # Paper trading does not actually partial-close; we record the
                # intent so live can later reconcile. The realized PnL stays
                # in the eventual close_trade call.
        await persist_managed_state(
            pool,
            trade_id=trade.trade_id,
            max_favorable_pct=new_mfe,
            max_adverse_pct=new_mae,
            breakeven_armed=breakeven,
            trail_armed=trail,
            trail_peak_pct=peak,
            partial_closed=partial,
            managed_reason=reason,
            schema=schema,
        )

    async def _live_reconcile_loop(self, pool: asyncpg.Pool):
        """Poll Binance for SL/TP order fills and close out the audit row.
        Without this, live PnL never lands in analytics.auto_trades and every
        portfolio circuit breaker (daily/weekly/consecutive losses, max_open)
        stays effectively disarmed."""
        while True:
            try:
                raw_cfg = self._cfg.get()
                cfg = AutoTraderConfig.from_mapping(raw_cfg.get("auto_trader", {}))
                sleep_seconds = float(raw_cfg.get("auto_trader", {}).get("live_reconcile_poll_seconds", 30))
                if not cfg.enabled or cfg.dry_run:
                    await asyncio.sleep(sleep_seconds)
                    continue
                schema = raw_cfg.get("db", {}).get("schema", "default")
                executor = self._executor(raw_cfg, cfg)
                if not isinstance(executor, BinanceFuturesExecutor):
                    await asyncio.sleep(sleep_seconds)
                    continue
                trades = await fetch_open_live_trades(pool, schema=schema)
                for trade in trades:
                    try:
                        await self._reconcile_one(pool, executor, trade, schema=schema)
                    except Exception as exc:
                        log.warning("Live reconcile failed for trade %s (%s): %s",
                                    trade.trade_id, trade.symbol, exc)
                # entry_unknown sweep: classify stuck rows where the MARKET
                # call raised but we don't know whether Binance ended up
                # filling. Without this, 132+ orphan rows pile up over a
                # weekend, the symbol_open guard locks those symbols out of
                # future signals, and analytics PnL is permanently
                # uncertain.
                if cfg.entry_unknown_sweep_after_minutes > 0:
                    await self._sweep_entry_unknown(pool, executor, cfg, schema=schema)
                await asyncio.sleep(sleep_seconds)
            except Exception as exc:
                log.error("Live reconcile loop error: %s", exc)
                await asyncio.sleep(30)

    async def _sweep_entry_unknown(
        self, pool: asyncpg.Pool, executor: BinanceFuturesExecutor,
        cfg: AutoTraderConfig, *, schema: str,
    ) -> None:
        min_age = max(float(cfg.entry_unknown_sweep_after_minutes) * 60.0, 0.0)
        expire_seconds = max(float(cfg.entry_unknown_expire_after_hours) * 3600.0, 0.0)
        stale = await fetch_stale_entry_unknown_trades(
            pool, min_age_seconds=min_age, schema=schema,
        )
        for row in stale:
            try:
                await self._sweep_entry_unknown_one(
                    pool, executor, row, expire_seconds=expire_seconds, schema=schema,
                )
            except Exception as exc:
                log.warning("entry_unknown sweep failed for trade %s (%s): %s",
                            row.trade_id, row.symbol, exc)

    async def _sweep_entry_unknown_one(
        self, pool: asyncpg.Pool, executor: BinanceFuturesExecutor,
        row: StaleEntryUnknown, *, expire_seconds: float, schema: str,
    ) -> None:
        """Classify one stuck entry_unknown row.

        positionRisk is queried FIRST and unconditionally — the
        symbol_open lock is never released without proof that no
        exposure exists. If positionRisk itself fails, the row stays
        entry_unknown and the sweep retries next cycle; rows older than
        `expire_seconds` also write an ERROR alert so a human knows the
        sweep is stuck.

        Outcomes:
          - exposure == 0 → entry_failed (terminal; no fill; releases
            symbol_open guard; no cooldown).
          - exposure != 0 → orphan_position (terminal; HOLDS symbol_open
            guard; ERROR alert for manual flatten).
          - positionRisk error → leave entry_unknown (still locked);
            ERROR alert if past expire window.

        The earlier "after 24h, mark entry_expired regardless" path was
        removed because it could release the lock on a real orphan
        position if positionRisk happened to fail at that moment.
        """
        try:
            exposure = await executor.get_symbol_exposure(row.symbol)
        except ExchangeError as exc:
            if expire_seconds and row.age_seconds >= expire_seconds:
                await write_alert(
                    pool, "auto_trader", "error",
                    f"{row.symbol} trade {row.trade_id}: entry_unknown for "
                    f"{row.age_seconds/3600:.1f}h and positionRisk lookup "
                    f"keeps failing ({exc}). Symbol_open lock held; "
                    f"investigate by hand.",
                    schema,
                )
                log.error("entry_unknown sweep: %s trade %s stuck %.1fh, "
                          "positionRisk failing: %s",
                          row.symbol, row.trade_id, row.age_seconds / 3600, exc)
            else:
                log.warning("entry_unknown sweep: positionRisk(%s) failed for "
                            "trade %s, will retry: %s",
                            row.symbol, row.trade_id, exc)
            return

        if exposure < 1e-12:
            await update_trade_status(
                pool, trade_id=row.trade_id, status="entry_failed",
                error=(f"swept after {row.age_seconds/60:.1f}m: positionRisk "
                       f"exposure=0; entry MARKET did not fill. "
                       f"Original error: {row.error or 'unknown'}"),
                schema=schema,
            )
            log.info("entry_unknown sweep: %s trade %s confirmed no-fill "
                     "(age %.1fm)",
                     row.symbol, row.trade_id, row.age_seconds / 60)
            return

        # Exposure detected. Stay loud and let a human reconcile.
        await update_trade_status(
            pool, trade_id=row.trade_id, status="orphan_position",
            error=(f"swept after {row.age_seconds/60:.1f}m: positionRisk shows "
                   f"|positionAmt| total={exposure:g} but trade row never "
                   f"moved off entry_unknown. Manual close required. "
                   f"Original error: {row.error or 'unknown'}"),
            schema=schema,
        )
        await write_alert(
            pool, "auto_trader", "error",
            f"{row.symbol} trade {row.trade_id}: orphan position detected "
            f"(|positionAmt| total={exposure:g}). Audit row marked "
            f"orphan_position; flatten on Binance manually then update the row.",
            schema,
        )
        log.error("entry_unknown sweep: %s trade %s ORPHAN exposure=%g",
                  row.symbol, row.trade_id, exposure)

    async def _reconcile_one(self, pool: asyncpg.Pool, executor: BinanceFuturesExecutor,
                             trade: LiveTradeRow, *, schema: str) -> None:
        # SL/TP live on the algo service (post 2025-12-09 migration), so query
        # them via get_algo_order. A non-empty actualOrderId is the canonical
        # "this algo fired" signal; algo_status alone is unreliable across
        # WORKING / TRIGGERED / FILLED transitions.
        stop_status = None
        tp_status = None
        if trade.stop_order_id:
            try:
                stop_status = await executor.get_algo_order(trade.symbol, trade.stop_order_id)
            except ExchangeError as exc:
                log.warning("get_algo_order(stop) %s for %s: %s",
                            trade.stop_order_id, trade.symbol, exc)
        if trade.take_profit_order_id:
            try:
                tp_status = await executor.get_algo_order(trade.symbol, trade.take_profit_order_id)
            except ExchangeError as exc:
                log.warning("get_algo_order(tp) %s for %s: %s",
                            trade.take_profit_order_id, trade.symbol, exc)

        def _fired(s):
            return s is not None and (
                bool(s.actual_order_id) or s.algo_status in ("FILLED", "TRIGGERED")
            )

        filled = None
        sibling_id = None
        exit_status = None
        if _fired(stop_status):
            filled = stop_status
            sibling_id = trade.take_profit_order_id
            exit_status = "sl_hit"
        elif _fired(tp_status):
            filled = tp_status
            sibling_id = trade.stop_order_id
            exit_status = "tp_hit"

        if not filled or not exit_status:
            return

        if sibling_id:
            try:
                await executor.cancel_algo_order(trade.symbol, sibling_id)
            except ExchangeError as exc:
                log.warning("Cancel sibling algo %s for %s: %s", sibling_id, trade.symbol, exc)

        exit_price = filled.actual_price or trade.entry_price
        qty = filled.quantity or trade.quantity
        # Side-aware; sign matches paper exit for BUY and SELL.
        realized = _realized_pnl(trade.side, trade.entry_price, float(exit_price), qty)
        # Atomic close: if the manage loop already won the close, claimed
        # will be False and we must not emit a competing notification.
        claimed = await close_live_trade(
            pool,
            trade_id=trade.trade_id,
            status=exit_status,
            exit_price=float(exit_price),
            realized_pnl_usdt=float(realized),
            schema=schema,
        )
        if not claimed:
            log.info("Live reconcile: trade %s already closed by another path; skipping notify",
                     trade.trade_id)
            return
        log.info("Live reconcile: %s trade %s closed (%s) pnl=%.4f",
                 trade.symbol, trade.trade_id, exit_status, realized)
        # Live-only path; reconcile loop guards on cfg.dry_run upstream.
        await send_notify(pool, AUTO_TRADE_CHANNEL, {
            "event": "close",
            "trade_id": trade.trade_id,
            "signal_id": trade.signal_id,
            "symbol": trade.symbol,
            "mode": "live",
            "status": exit_status,
        })

    async def _live_manage_loop(self, pool: asyncpg.Pool):
        """Overlay the managed-exit rules on live trades.

        The on-exchange SL/TP stays untouched and is the eventual safety net.
        This loop only *fires earlier* (early failure / aging / breakeven
        breach / trail giveback) by cancelling both algos and market-closing.
        That asymmetry is intentional: replacing SL on the exchange every
        poll burns rate limits and creates a brief unprotected window if the
        replacement request fails. Skipping live SL adjustment also keeps the
        worst-case loss bounded by the on-exchange stop, even if the manage
        loop dies.
        """
        while True:
            try:
                raw_cfg = self._cfg.get()
                cfg = AutoTraderConfig.from_mapping(raw_cfg.get("auto_trader", {}))
                sleep_seconds = float(raw_cfg.get("auto_trader", {})
                                      .get("live_manage_poll_seconds", 60))
                if not cfg.enabled or cfg.dry_run:
                    await asyncio.sleep(sleep_seconds)
                    continue
                # Cheap early-out: if no manage knob is enabled, this loop is
                # pure overhead. Skip the queries entirely.
                if not _managed_exit_armed(cfg):
                    await asyncio.sleep(sleep_seconds)
                    continue
                schema = raw_cfg.get("db", {}).get("schema", "default")
                executor = self._executor(raw_cfg, cfg)
                if not isinstance(executor, BinanceFuturesExecutor):
                    await asyncio.sleep(sleep_seconds)
                    continue
                trades = await fetch_open_live_trades(pool, schema=schema)
                for trade in trades:
                    try:
                        await self._manage_one(pool, executor, trade, cfg, schema=schema)
                    except Exception as exc:
                        log.warning("Live manage failed for trade %s (%s): %s",
                                    trade.trade_id, trade.symbol, exc)
                await asyncio.sleep(sleep_seconds)
            except Exception as exc:
                log.error("Live manage loop error: %s", exc)
                await asyncio.sleep(60)

    async def _manage_one(self, pool: asyncpg.Pool, executor: BinanceFuturesExecutor,
                          trade: LiveTradeRow, cfg: AutoTraderConfig,
                          *, schema: str) -> None:
        if trade.side not in ("BUY", "SELL") or trade.opened_at is None:
            return
        ctx_data = await fetch_market_context_since_open(
            pool, symbol=trade.symbol, opened_at=trade.opened_at, schema=schema,
        )
        latest = ctx_data["bar"]
        if not latest:
            return
        trade_state = TradeState(
            trade_id=trade.trade_id,
            symbol=trade.symbol,
            side=trade.side,
            entry_price=trade.entry_price,
            stop_loss_price=trade.stop_loss_price,
            take_profit_price=trade.take_profit_price,
            opened_at=trade.opened_at,
            quantity=trade.quantity,
            breakeven_armed=trade.breakeven_armed,
            trail_armed=trade.trail_armed,
            trail_peak_pct=trade.trail_peak_pct,
            max_favorable_pct=trade.max_favorable_pct,
            max_adverse_pct=trade.max_adverse_pct,
            partial_closed=trade.partial_closed,
        )
        ctx = build_trade_context(
            trade_state,
            now_ts=latest["ts"],
            current_price=latest["close"],
            bar_high=latest["high"],
            bar_low=latest["low"],
            oi_pct_since_open=ctx_data["oi_pct_since_open"],
            cvd_since_open=ctx_data["cvd_since_open"],
        )
        if trade.side == "SELL":
            result = evaluate_managed_exit_short(trade_state, ctx=ctx, cfg=cfg)
        else:
            result = evaluate_managed_exit(trade_state, ctx=ctx, cfg=cfg)
        await self._apply_manage_actions(
            pool, trade=trade_state, actions=result.actions,
            new_mfe=result.new_max_favorable_pct,
            new_mae=result.new_max_adverse_pct,
            schema=schema,
        )
        if not result.outcome:
            return

        # Cancel both algos before market-closing. Both must confirm
        # cancelled-or-already-gone before we close the position; otherwise
        # a transient cancel failure (rate limit, network, unknown state)
        # would leave a closePosition=true algo working on the exchange. The
        # next BUY on the same symbol would then trigger it and flat the
        # fresh position. Abort + alert + retry next pass on any non-gone
        # failure.
        for algo_id in (trade.stop_order_id, trade.take_profit_order_id):
            if not algo_id:
                continue
            cancel_state = await self._cancel_algo_for_managed_exit(
                executor, trade.symbol, algo_id,
            )
            if cancel_state == _ALGO_GONE:
                continue
            if cancel_state == _ALGO_FIRED:
                log.info("Manage exit: algo %s for %s already fired; "
                         "deferring close to reconcile",
                         algo_id, trade.symbol)
                return
            if cancel_state == _ALGO_UNKNOWN:
                await write_alert(
                    pool, "auto_trader", "error",
                    f"{trade.symbol} trade {trade.trade_id} managed_exit aborted: "
                    f"algo {algo_id} cancel could not be confirmed; retrying next "
                    f"poll. Position still open; on-exchange SL/TP intact.",
                    schema,
                )
                return

        # Hedge mode requires positionSide=LONG/SHORT and disallows reduceOnly;
        # one-way mode is the opposite. Derive the close side and positionSide
        # from trade.side so the manage-exit path stays consistent with
        # _panic_close for both BUY and SELL.
        hedge_mode = await executor._position_mode_is_hedge()
        try:
            close_status = await executor.close_market(
                trade.symbol,
                close_side(trade.side),
                _format_qty(trade.quantity),
                client_order_id=f"oitrd_{trade.signal_id or trade.trade_id}_manage",
                position_side=hedge_position_side(trade.side) if hedge_mode else None,
                reduce_only=not hedge_mode,
            )
        except ExchangeError as exc:
            log.error("Manage exit close failed for %s trade %s: %s",
                      trade.symbol, trade.trade_id, exc)
            await write_alert(pool, "auto_trader", "error",
                              f"{trade.symbol} trade {trade.trade_id} managed_exit "
                              f"close failed; manual reconciliation: {exc}", schema)
            return

        # No fill = no close. Most likely the position was already flat
        # (reconcile loop just won, or SL/TP fired on the exchange between
        # our cancel and our close). Don't fabricate an exit_price from the
        # latest bar — let reconcile own the audit row.
        if close_status.executed_qty <= 0:
            log.info("Manage exit: zero fill on %s trade %s; deferring to reconcile",
                     trade.symbol, trade.trade_id)
            return

        exit_price = close_status.avg_price or float(latest["close"])
        realized = _realized_pnl(
            trade.side,
            trade.entry_price,
            float(exit_price),
            float(close_status.executed_qty),
        )
        claimed = await close_live_trade(
            pool,
            trade_id=trade.trade_id,
            status="managed_exit",
            exit_price=float(exit_price),
            realized_pnl_usdt=float(realized),
            managed_reason=result.outcome.exit_reason,
            schema=schema,
        )
        if not claimed:
            # Reconcile loop or another manage pass already closed this row.
            # Our close_market did fill, but the audit row is already final;
            # the position is now over-flattened (we just sold qty against a
            # zero position, which would have been rejected by reduceOnly).
            # Surface as an alert so it can be reconciled by hand.
            log.warning("Manage exit: DB close lost the race for trade %s",
                        trade.trade_id)
            await write_alert(
                pool, "auto_trader", "warning",
                f"{trade.symbol} trade {trade.trade_id} managed_exit close filled "
                f"but row already closed by another path; reconcile manually.",
                schema,
            )
            return
        log.info("Live manage: %s trade %s managed_exit (%s) pnl=%.4f",
                 trade.symbol, trade.trade_id, result.outcome.exit_reason, realized)
        await send_notify(pool, AUTO_TRADE_CHANNEL, {
            "event": "close",
            "trade_id": trade.trade_id,
            "signal_id": trade.signal_id,
            "symbol": trade.symbol,
            "mode": "live",
            "status": "managed_exit",
            "reason": result.outcome.exit_reason,
        })

    async def _cancel_algo_for_managed_exit(self, executor: BinanceFuturesExecutor,
                                            symbol: str, algo_id: str) -> str:
        """Cancel an algo for a software-managed exit.

        Return _ALGO_GONE only when managed exit may continue. If an exchange
        SL/TP is already TRIGGERED/FILLED, return _ALGO_FIRED so reconcile owns
        the close and preserves the real sl_hit/tp_hit status.
        """
        try:
            await executor.cancel_algo_order(symbol, algo_id)
            # cancel_algo_order already swallows -2011 / -4046 (already gone).
            # If it returned without raising, the cancel was accepted.
            return _ALGO_GONE
        except ExchangeError as exc:
            log.warning("Manage exit: cancel algo %s for %s failed (%s); "
                        "verifying status before deciding to abort",
                        algo_id, symbol, exc)
        # Status check: if the algo is in a terminal-non-working state it
        # cannot fire later, so we can proceed even if cancel itself errored.
        try:
            status = await executor.get_algo_order(symbol, algo_id)
        except ExchangeError as exc:
            log.warning("Manage exit: get_algo_order(%s) for %s after cancel "
                        "failure: %s", algo_id, symbol, exc)
            return _ALGO_UNKNOWN
        if bool(status.actual_order_id) or status.algo_status in _ALGO_FIRED_STATUSES:
            return _ALGO_FIRED
        if status.algo_status in _ALGO_GONE_STATUSES:
            return _ALGO_GONE
        return _ALGO_UNKNOWN

    async def _emit_auto_trade(self, pool: asyncpg.Pool, *, cfg: AutoTraderConfig,
                               event: str, trade_id: int | None, signal_id: int,
                               symbol: str, status: str) -> None:
        # Decoupling contract: subscribers (telegram, future Slack/Lark, etc.) see
        # the trade via this channel + analytics.auto_trades. dry_run stays silent
        # so paper trading does not spam human channels.
        if cfg.dry_run:
            return
        try:
            await send_notify(pool, AUTO_TRADE_CHANNEL, {
                "event": event,
                "trade_id": trade_id,
                "signal_id": signal_id,
                "symbol": symbol,
                "mode": "live",
                "status": status,
            })
        except Exception as exc:
            log.warning("Failed to emit %s for %s signal %s: %s",
                        AUTO_TRADE_CHANNEL, symbol, signal_id, exc)

    def _executor(self, raw_cfg: dict, cfg: AutoTraderConfig):
        if cfg.dry_run:
            return PaperExecutor()
        trader_cfg = raw_cfg.get("auto_trader", {})
        base_url = raw_cfg.get("binance", {}).get("base_url", "https://fapi.binance.com")
        return BinanceFuturesExecutor(
            api_key=str(trader_cfg.get("api_key") or ""),
            api_secret=str(trader_cfg.get("api_secret") or ""),
            base_url=base_url,
        )


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        ts = value
    else:
        try:
            ts = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _managed_exit_armed(cfg: AutoTraderConfig) -> bool:
    """True if any managed-exit branch is configured to fire."""
    return any((
        cfg.early_exit_minutes > 0 and (
            cfg.early_exit_price_drop_pct > 0 or cfg.early_exit_oi_drop_pct > 0
        ),
        cfg.aging_exit_minutes > 0,
        cfg.breakeven_arm_mfe_pct > 0,
        cfg.trail_arm_mfe_pct > 0 and cfg.trail_giveback_pct > 0,
        cfg.early_exit_minutes_short > 0 and (
            cfg.early_exit_price_rise_pct > 0 or cfg.early_exit_oi_rise_pct > 0
        ),
        cfg.aging_exit_minutes_short > 0,
        cfg.breakeven_arm_mfe_pct_short > 0,
        cfg.trail_arm_mfe_pct_short > 0 and cfg.trail_giveback_pct_short > 0,
    ))


def _minutes_timedelta(minutes: float) -> timedelta:
    return timedelta(seconds=float(minutes) * 60.0)


def _format_qty(quantity: float) -> str:
    # Live manage close has no plan in scope (the position may already have
    # been partial-closed). Round to a generous precision; Binance accepts
    # trailing zeros and the qty came from a prior accepted fill.
    return format(quantity, "f")


def _live_execution_error_status(exc: Exception) -> tuple[str, str]:
    text = str(exc) or exc.__class__.__name__
    if isinstance(exc, ExchangeError) and "panic close failed" in text.lower():
        return (
            "panic_failed",
            f"live panic close failed; manual reconciliation required: {text}",
        )
    # -2019 "Margin is insufficient" can still slip through after preflight:
    # availableBalance can change between the pre-flight read and the MARKET
    # send (a parallel TP/SL fee, another bot, manual transfer). Treat the
    # same as a preflight miss — terminal entry_failed (no fill, releases
    # symbol_open lock, no cooldown waste). The caller is responsible for
    # bumping the pre-flight breaker counter so a recurring -2019 race still
    # arms the pause.
    if isinstance(exc, ExchangeError) and exc.code == -2019:
        return (
            "entry_failed",
            f"-2019 Margin is insufficient at MARKET despite preflight pass: {text}",
        )
    return "entry_unknown", f"live execution status unknown: {text}"


def _is_margin_insufficient_error(exc: Exception) -> bool:
    return isinstance(exc, (InsufficientMarginError,)) or (
        isinstance(exc, ExchangeError) and exc.code == -2019
    )


def _entry_transition_allowed(transition: str, cfg: AutoTraderConfig) -> bool:
    allowed = {"watching->candidate"}
    if cfg.enable_short:
        allowed.add("watching->risk_alert")
    return transition in allowed


def _realized_pnl(side: str, entry_price: float, exit_price: float, quantity: float) -> float:
    if side == "BUY":
        return (exit_price - entry_price) * quantity
    if side == "SELL":
        return (entry_price - exit_price) * quantity
    raise ValueError(f"Unsupported trade side: {side}")


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO)
    # httpx logs full Binance signed URLs at INFO. Keep request signatures out
    # of journalctl and the lightweight production log snapshot.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def run():
    configure_logging()
    cfg = ConfigLoader("config.toml")
    asyncio.run(AutoTraderService(cfg).run())


if __name__ == "__main__":
    run()
