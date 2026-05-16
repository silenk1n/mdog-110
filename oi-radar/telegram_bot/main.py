from __future__ import annotations
import asyncio, json, logging, time
from datetime import datetime, timezone, timedelta
from telegram import Update, Bot, BotCommand
from telegram.ext import Application, CommandHandler, ContextTypes
from telegram.request import HTTPXRequest
import asyncpg
from common.config import ConfigLoader, require_dsn
from common.db import get_pool, table
from telegram_bot.formatter import (
    format_auto_trade_close,
    format_auto_trade_open,
    format_candidate,
    format_risk_alert,
    format_system_alert,
)
from telegram_bot.policy import classify_push
from telegram_bot.throttle import Throttle
from telegram_bot.commands import (
    cmd_add,
    cmd_cleanup,
    cmd_cleanup_age,
    cmd_remove,
    cmd_risk,
    cmd_signals,
    cmd_status,
    cmd_storage,
    cmd_symbol,
    cmd_top,
)
from telegram_bot.daily_review import generate_daily_review

log = logging.getLogger("telegram")


COMMANDS = [
    BotCommand("start", "显示命令菜单"),
    BotCommand("status", "运行状态总览"),
    BotCommand("top", "机会分 Top 5"),
    BotCommand("risk", "风险分 Top 5"),
    BotCommand("s", "查看单个币种详情"),
    BotCommand("signals", "当前活跃信号"),
    BotCommand("review", "生成 24h 复盘"),
    BotCommand("add", "加入监控币种"),
    BotCommand("remove", "移除监控币种"),
    BotCommand("storage", "查看存储状态"),
    BotCommand("cleanup", "预览淘汰币种清理"),
    BotCommand("cleanup_run", "确认执行淘汰清理"),
    BotCommand("cleanup_age", "预览时间保留清理"),
    BotCommand("cleanup_age_run", "确认执行时间清理"),
    BotCommand("mute", "静音 N 分钟"),
    BotCommand("unmute", "取消静音"),
]


USAGE = ("用法: /status /top /risk /s SYMBOL /signals /review /add SYMBOL /remove SYMBOL "
         "/storage /cleanup /cleanup_run CONFIRM /cleanup_age /cleanup_age_run CONFIRM "
         "/mute N /unmute")


class TelegramService:
    def __init__(self, cfg: ConfigLoader):
        self._cfg = cfg
        c = cfg.get()
        self._throttle = Throttle(
            min_interval=c['telegram']['min_interval_seconds'],
            max_per_hour=c['telegram']['max_per_hour'])
        # Auto-trade events have their own throttle so they don't compete
        # with signal-push budget. Rate is naturally bounded by max_open_trades
        # + cooldown; min_interval=60 dedupes accidental replays of the same
        # (symbol, event, trade_id) key within a minute.
        self._auto_trade_throttle = Throttle(min_interval=60, max_per_hour=30)
        self._muted_until: float = 0

    async def run(self):
        c = self._cfg.get()
        dsn = require_dsn(c)
        pool = await get_pool(dsn)
        bot_token = c['telegram']['bot_token']
        self._chat_id = str(c['telegram']['chat_id'])
        proxy_url = c['telegram'].get('proxy_url') or None
        if not bot_token or not self._chat_id:
            log.error("Telegram bot_token or chat_id not configured")
            return

        builder = Application.builder().token(bot_token)
        if proxy_url:
            builder = builder.proxy(proxy_url).get_updates_proxy(proxy_url)
        app = builder.build()
        app.add_handler(CommandHandler("start", lambda u, ctx: self._handle(u, ctx, pool, 'start')))
        app.add_handler(CommandHandler("status", lambda u, ctx: self._handle(u, ctx, pool, 'status')))
        app.add_handler(CommandHandler("top", lambda u, ctx: self._handle(u, ctx, pool, 'top')))
        app.add_handler(CommandHandler("risk", lambda u, ctx: self._handle(u, ctx, pool, 'risk')))
        app.add_handler(CommandHandler("s", lambda u, ctx: self._handle(u, ctx, pool, 's')))
        app.add_handler(CommandHandler("signals", lambda u, ctx: self._handle(u, ctx, pool, 'signals')))
        app.add_handler(CommandHandler("review", lambda u, ctx: self._handle(u, ctx, pool, 'review')))
        app.add_handler(CommandHandler("add", lambda u, ctx: self._handle(u, ctx, pool, 'add')))
        app.add_handler(CommandHandler("remove", lambda u, ctx: self._handle(u, ctx, pool, 'remove')))
        app.add_handler(CommandHandler("storage", lambda u, ctx: self._handle(u, ctx, pool, 'storage')))
        app.add_handler(CommandHandler("cleanup", lambda u, ctx: self._handle(u, ctx, pool, 'cleanup')))
        app.add_handler(CommandHandler("cleanup_run", lambda u, ctx: self._handle(u, ctx, pool, 'cleanup_run')))
        app.add_handler(CommandHandler("cleanup_age", lambda u, ctx: self._handle(u, ctx, pool, 'cleanup_age')))
        app.add_handler(CommandHandler("cleanup_age_run", lambda u, ctx: self._handle(u, ctx, pool, 'cleanup_age_run')))
        app.add_handler(CommandHandler("mute", lambda u, ctx: self._handle(u, ctx, pool, 'mute')))
        app.add_handler(CommandHandler("unmute", lambda u, ctx: self._handle(u, ctx, pool, 'unmute')))

        async with app:
            await app.start()
            await app.bot.set_my_commands(COMMANDS)
            bot = self._build_bot(bot_token, proxy_url)
            await asyncio.gather(
                self._signal_listener(pool, bot),
                self._daily_review_loop(pool, bot),
                app.updater.start_polling(),
            )

    def _build_bot(self, bot_token: str, proxy_url: str | None) -> Bot:
        if not proxy_url:
            return Bot(bot_token)
        return Bot(bot_token, request=HTTPXRequest(proxy=proxy_url))

    async def _handle(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                      pool: asyncpg.Pool, cmd: str):
        if not self._is_authorized(update):
            chat_id = update.effective_chat.id if update.effective_chat else "unknown"
            log.warning("Ignoring unauthorized Telegram command from chat_id=%s", chat_id)
            return
        args = (update.message.text or '').split()[1:] if update.message else []
        if cmd == 'start':
            text = USAGE
        elif cmd == 'status':
            text = await cmd_status(pool, self._cfg.get(),
                                    schema=self._cfg.get()['db'].get('schema', 'default'))
        elif cmd == 'top':
            text = await cmd_top(pool, schema=self._cfg.get()['db'].get('schema', 'default'))
        elif cmd == 'risk':
            text = await cmd_risk(pool, schema=self._cfg.get()['db'].get('schema', 'default'))
        elif cmd == 's' and args:
            text = await cmd_symbol(pool, args[0], schema=self._cfg.get()['db'].get('schema', 'default'))
        elif cmd == 'signals':
            text = await cmd_signals(pool, schema=self._cfg.get()['db'].get('schema', 'default'))
        elif cmd == 'review':
            text = await generate_daily_review(pool, schema=self._cfg.get()['db'].get('schema', 'default'))
        elif cmd == 'add' and args:
            text = await cmd_add(pool, args[0], "config.toml")
        elif cmd == 'remove' and args:
            text = await cmd_remove(pool, args[0], "config.toml")
        elif cmd == 'storage':
            text = await cmd_storage(pool, self._cfg.get(),
                                     schema=self._cfg.get()['db'].get('schema', 'default'))
        elif cmd == 'cleanup':
            text = await cmd_cleanup(pool, self._cfg.get(),
                                     schema=self._cfg.get()['db'].get('schema', 'default'),
                                     execute=False)
        elif cmd == 'cleanup_run' and args and args[0] == 'CONFIRM':
            text = await cmd_cleanup(pool, self._cfg.get(),
                                     schema=self._cfg.get()['db'].get('schema', 'default'),
                                     execute=True)
        elif cmd == 'cleanup_run':
            text = "执行清理请发送: /cleanup_run CONFIRM"
        elif cmd == 'cleanup_age':
            text = await cmd_cleanup_age(pool, self._cfg.get(),
                                         schema=self._cfg.get()['db'].get('schema', 'default'),
                                         execute=False)
        elif cmd == 'cleanup_age_run' and args and args[0] == 'CONFIRM':
            text = await cmd_cleanup_age(pool, self._cfg.get(),
                                         schema=self._cfg.get()['db'].get('schema', 'default'),
                                         execute=True)
        elif cmd == 'cleanup_age_run':
            text = "执行按时间清理请发送: /cleanup_age_run CONFIRM"
        elif cmd == 'mute' and args:
            try:
                minutes = int(args[0])
                if minutes < 1 or minutes > 1440:
                    text = "静音时长必须在 1-1440 分钟之间"
                else:
                    self._muted_until = time.time() + minutes * 60
                    text = f"🔇 静音 {minutes} 分钟"
            except ValueError:
                text = f"无效的分钟数: {args[0]}"
        elif cmd == 'unmute':
            self._muted_until = 0
            text = "🔊 已取消静音"
        else:
            text = USAGE
        if len(text) > 4000:
            text = text[:3990] + "\n... (截断)"
        if update.message:
            await update.message.reply_text(text)

    def _is_authorized(self, update: Update) -> bool:
        if not update.effective_chat:
            return False
        return str(update.effective_chat.id) == str(self._chat_id)

    async def _signal_listener(self, pool: asyncpg.Pool, bot: Bot):
        while True:
            try:
                await self._listen_loop_telegram(pool, bot)
            except Exception as e:
                log.error(f"Telegram LISTEN connection lost: {e}; reconnecting in 5s")
                await asyncio.sleep(5)

    async def _listen_loop_telegram(self, pool: asyncpg.Pool, bot: Bot):
        dsn = require_dsn(self._cfg.get())
        conn = await asyncpg.connect(dsn)
        queue: asyncio.Queue = asyncio.Queue()
        try:
            # Tag each item with its source channel so the dispatcher can route
            # without re-parsing payload heuristics. Each new producer (auto
            # trader, future replayers) only has to publish on its own channel.
            await conn.add_listener('signal_emit', lambda *a: queue.put_nowait(('signal_emit', a[3])))
            await conn.add_listener('system_alert', lambda *a: queue.put_nowait(('system_alert', a[3])))
            await conn.add_listener('auto_trade_emit', lambda *a: queue.put_nowait(('auto_trade_emit', a[3])))
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=30)
                except asyncio.TimeoutError:
                    if conn.is_closed():
                        raise ConnectionError("LISTEN connection closed")
                    await conn.execute("SELECT 1")
                    continue
                channel, payload = item
                try:
                    if channel == 'auto_trade_emit':
                        await self._process_auto_trade(pool, bot, payload)
                    else:
                        await self._process_signal(pool, bot, payload)
                except Exception as e:
                    log.error(f"Signal listener error on {channel}: {e}")
        finally:
            if not conn.is_closed():
                await conn.close()

    async def _process_signal(self, pool, bot, payload_str):
        if time.time() < self._muted_until:
            return
        msg = json.loads(payload_str)
        symbol = msg.get('symbol', '')
        transition = msg.get('transition', '')
        signal_id = _parse_int(msg.get('signal_id'))
        if msg.get('source') and msg.get('level') and msg.get('message'):
            text = format_system_alert(msg['source'], msg['level'], msg['message'])
            await self._send_push(pool, bot, text,
                                  symbol=None,
                                  signal_id=None,
                                  event_type="system_alert",
                                  transition=None)
            return
        if (transition.endswith('->retired')
                and self._cfg.get()['telegram'].get('mute_retired', True)):
            return
        if _live_auto_trader_enabled(self._cfg.get()):
            # In live auto-trading mode Telegram is an execution stream:
            # commands, system alerts and daily reviews remain; standalone
            # candidate/risk signal cards stay in /top, /risk, DB, and logs.
            return
        if not symbol:
            return
        schema = self._cfg.get()['db'].get('schema', 'default')
        telegram_cfg = self._cfg.get()['telegram']
        scores = table("analytics.scores", schema)
        signals = table("analytics.signals", schema)
        kline = table("analytics.kline_5m", schema)
        book = table("analytics.book_5m", schema)
        oi_tbl = table("analytics.oi_5m", schema)
        target_ts = _parse_ts(msg.get('ts'))
        if transition.endswith('->candidate'):
            r = await self._fetch_candidate_row(
                pool, scores, kline, oi_tbl, book, symbol, target_ts)
            decision = classify_push(r or {}, transition, telegram_cfg)
            if not r or not decision.eligible:
                return
            throttle_key = f"{symbol}:candidate"
            close = float(r['close'] or 0)
            close_15m = float(r['close_15m'] or close)
            price_chg = (close / close_15m - 1) * 100 if close_15m > 0 else 0.0
            cvd = float(r['cvd_delta'] or 0)
            cvd_dir = '↑' if cvd > 0 else '↓' if cvd < 0 else '·'
            depth_1 = float(r['bid_depth_1'] or 0) + float(r['ask_depth_1'] or 0)
            text = format_candidate(
                symbol,
                float(r['opportunity']),
                float(r['short_build_risk']),
                float(r['control_risk']),
                float(r['oi_change_15m_pct'] or 0),
                cvd_dir,
                price_chg,
                depth_1,
                float(r['slippage_sell_100k'] or 0),
                float(r['oi_depth_ratio_1'] or 0),
                json.loads(r['labels'] or '[]'),
            )
        elif transition.endswith('->risk_alert'):
            r = await self._fetch_risk_row(pool, scores, symbol, target_ts)
            decision = classify_push(r or {}, transition, telegram_cfg)
            if not r or not decision.eligible:
                return
            throttle_key = f"{symbol}:risk"
            text = format_risk_alert(symbol, float(r['short_build_risk']),
                float(r['control_risk']), r['explanation'])
        else:
            return
        if not self._throttle.try_send(throttle_key):
            return
        await self._send_push(pool, bot, text,
                              symbol=symbol,
                              signal_id=signal_id,
                              event_type=_push_event_type(transition),
                              transition=transition)

    async def _process_auto_trade(self, pool: asyncpg.Pool, bot: Bot, payload_str: str):
        if time.time() < self._muted_until:
            return
        try:
            msg = json.loads(payload_str)
        except Exception as e:
            log.warning("auto_trade_emit invalid payload: %s", e)
            return
        if str(msg.get("mode") or "") != "live":
            return
        event = str(msg.get("event") or "")
        symbol = str(msg.get("symbol") or "").upper()
        signal_id = _parse_int(msg.get("signal_id"))
        trade_id = _parse_int(msg.get("trade_id"))
        if not symbol or event not in ("open", "close", "reject"):
            return
        if event == "reject":
            # Rejections are still audited in analytics.auto_trades by the
            # auto-trader. Do not send Telegram noise for "signal did not
            # become an order" while live execution is enabled.
            return

        schema = self._cfg.get()['db'].get('schema', 'default')
        trades = table("analytics.auto_trades", schema)
        event_type = f"auto_trade_{event}"
        if await self._auto_trade_push_already_sent(pool, signal_id, event_type):
            return

        if event == "open":
            if trade_id is None:
                return
            signals = table("analytics.signals", schema)
            scores = table("analytics.scores", schema)
            row = await pool.fetchrow(
                f"""
                SELECT t.side, t.entry_price, t.quantity, t.notional_usdt,
                       t.margin_usdt, t.leverage, t.stop_loss_price,
                       t.take_profit_price, t.max_loss_usdt,
                       t.target_profit_usdt,
                       s.opportunity, s.short_build_risk, s.control_risk,
                       s.labels
                FROM {trades} t
                LEFT JOIN {signals} sig ON sig.id=t.signal_id
                LEFT JOIN LATERAL (
                    SELECT opportunity, short_build_risk, control_risk, labels
                    FROM {scores}
                    WHERE symbol=t.symbol
                      AND ts <= COALESCE(t.opened_at, t.created_at)
                    ORDER BY ts DESC
                    LIMIT 1
                ) s ON TRUE
                WHERE t.id=$1
                """, trade_id)
            if not row:
                return
            side = _row_value(row, "side", "BUY")
            text = format_auto_trade_open(
                symbol, signal_id,
                float(row["entry_price"] or 0),
                float(row["quantity"] or 0),
                float(row["notional_usdt"] or 0),
                int(row["leverage"] or 0),
                float(row["stop_loss_price"] or 0),
                float(row["take_profit_price"] or 0),
                str(side or "BUY"),
                margin_usdt=_row_value(row, "margin_usdt"),
                max_loss_usdt=float(row["max_loss_usdt"] or 0),
                target_profit_usdt=float(row["target_profit_usdt"] or 0),
                opportunity=_row_value(row, "opportunity"),
                short_build_risk=_row_value(row, "short_build_risk"),
                control_risk=_row_value(row, "control_risk"),
                labels=_row_value(row, "labels"),
            )
            throttle_key = f"auto_trade:{symbol}:open:{trade_id}"
        else:  # close
            if trade_id is None:
                return
            row = await pool.fetchrow(
                f"SELECT side, status, entry_price, exit_price, realized_pnl_usdt, "
                f"margin_usdt, notional_usdt, leverage, error "
                f"FROM {trades} WHERE id=$1", trade_id)
            if not row:
                return
            side = _row_value(row, "side", "BUY")
            text = format_auto_trade_close(
                symbol, signal_id,
                str(row["status"] or msg.get("status") or ""),
                float(row["entry_price"] or 0),
                row["exit_price"],
                row["realized_pnl_usdt"],
                str(side or "BUY"),
                margin_usdt=_row_value(row, "margin_usdt"),
                notional_usdt=_row_value(row, "notional_usdt"),
                leverage=_row_value(row, "leverage"),
                error=row["error"],
            )
            throttle_key = f"auto_trade:{symbol}:close:{trade_id}"

        if not self._auto_trade_throttle.try_send(throttle_key):
            return
        await self._send_push(pool, bot, text,
                              symbol=symbol,
                              signal_id=signal_id,
                              event_type=event_type,
                              transition=None)

    async def _auto_trade_push_already_sent(
        self, pool: asyncpg.Pool, signal_id: int | None, event_type: str
    ) -> bool:
        if pool is None or signal_id is None:
            return False
        try:
            pushes = table("analytics.telegram_pushes",
                           self._cfg.get()['db'].get('schema', 'default'))
            return bool(await pool.fetchval(
                f"""
                SELECT EXISTS(
                    SELECT 1 FROM {pushes}
                    WHERE signal_id=$1 AND event_type=$2 AND status='sent'
                )
                """, signal_id, event_type))
        except Exception as e:
            log.warning("Failed to check Telegram auto-trade dedupe: %s", e)
            return False

    async def _fetch_candidate_row(self, pool, scores, kline, oi_tbl, book,
                                   symbol, target_ts):
        select_cols = """SELECT s.opportunity, s.short_build_risk, s.control_risk, s.labels,
                       k.close, k.cvd_delta,
                       o.oi_change_15m_pct, o.oi_depth_ratio_1,
                       b.bid_depth_1, b.ask_depth_1, b.slippage_sell_100k,
                       k15.close AS close_15m"""
        joins = f"""FROM {scores} s
                JOIN {kline} k ON k.symbol=s.symbol AND k.ts=s.ts
                JOIN {oi_tbl} o ON o.symbol=s.symbol AND o.ts=s.ts
                JOIN {book} b ON b.symbol=s.symbol AND b.ts=s.ts
                LEFT JOIN LATERAL (
                    SELECT close FROM {kline}
                    WHERE symbol=s.symbol AND ts <= s.ts - interval '15 minutes'
                    ORDER BY ts DESC LIMIT 1
                ) k15 ON TRUE"""
        if target_ts is not None:
            r = await pool.fetchrow(
                f"{select_cols} {joins} WHERE s.symbol=$1 AND s.ts=$2",
                symbol, target_ts)
            if r:
                return r
        return await pool.fetchrow(
            f"{select_cols} {joins} WHERE s.symbol=$1 ORDER BY s.ts DESC LIMIT 1",
            symbol)

    async def _fetch_risk_row(self, pool, scores, symbol, target_ts):
        if target_ts is not None:
            r = await pool.fetchrow(
                f"SELECT * FROM {scores} WHERE symbol=$1 AND ts=$2",
                symbol, target_ts)
            if r:
                return r
        return await pool.fetchrow(
            f"SELECT * FROM {scores} WHERE symbol=$1 ORDER BY ts DESC LIMIT 1",
            symbol)

    async def _send_push(self, pool, bot, text: str, *,
                         symbol: str | None,
                         signal_id: int | None,
                         event_type: str,
                         transition: str | None):
        try:
            await bot.send_message(chat_id=self._chat_id, text=text,
                                   parse_mode="HTML")
        except Exception as e:
            await self._record_push(pool, symbol=symbol, signal_id=signal_id,
                                    event_type=event_type,
                                    transition=transition, text=text,
                                    status="failed", error=str(e))
            raise
        await self._record_push(pool, symbol=symbol, signal_id=signal_id,
                                event_type=event_type,
                                transition=transition, text=text,
                                status="sent", error=None)

    async def _record_push(self, pool, *, symbol: str | None, event_type: str,
                           signal_id: int | None, transition: str | None, text: str,
                           status: str, error: str | None):
        if pool is None:
            return
        try:
            pushes = table("analytics.telegram_pushes",
                           self._cfg.get()['db'].get('schema', 'default'))
            await pool.execute(f"""
                INSERT INTO {pushes} (symbol, signal_id, event_type, transition,
                                      message_text, status, error)
                VALUES ($1,$2,$3,$4,$5,$6,$7)
            """, symbol, signal_id, event_type, transition, text, status, error)
        except Exception as e:
            log.warning("Failed to record Telegram push: %s", e)

    async def _daily_review_loop(self, pool: asyncpg.Pool, bot: Bot):
        while True:
            c = self._cfg.get()
            target_hour = c['telegram']['daily_review_utc_hour']
            now = datetime.now(timezone.utc)
            target = now.replace(hour=target_hour, minute=0, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            wait = (target - now).total_seconds()
            await asyncio.sleep(wait)
            try:
                text = await generate_daily_review(pool, schema=self._cfg.get()['db'].get('schema', 'default'))
                await self._send_push(pool, bot, text,
                                      symbol=None,
                                      signal_id=None,
                                      event_type="daily_review",
                                      transition=None)
            except Exception as e:
                log.error(f"Daily review error: {e}")


def run():
    configure_logging()
    cfg = ConfigLoader("config.toml")
    asyncio.run(TelegramService(cfg).run())


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO)
    # httpx logs full Telegram Bot API URLs at INFO, which include the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _push_event_type(transition: str) -> str:
    if transition.endswith("->risk_alert"):
        return "risk_alert"
    if transition.endswith("->candidate"):
        return "candidate"
    return "signal"


def _live_auto_trader_enabled(cfg: dict) -> bool:
    auto = cfg.get("auto_trader", {}) or {}
    return bool(auto.get("enabled")) and not bool(auto.get("dry_run", True))


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        ts = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _parse_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_value(row, key: str, default=None):
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        return default


if __name__ == "__main__":
    run()
