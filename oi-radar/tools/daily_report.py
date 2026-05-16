"""Daily ops + edge report generator.

Aggregates analytics.auto_trades, analytics.signals, and
analytics.telegram_pushes for one or more UTC days into a single
markdown report. Output lands under reports/ (gitignored) so future
reviews have real audit data instead of paragraph guesses.

Usage:
    python -m tools.daily_report                 # yesterday UTC
    python -m tools.daily_report --date 2026-05-15
    python -m tools.daily_report --days 7        # last 7 days
    python -m tools.daily_report --dry-run       # stdout, no file write
    python -m tools.daily_report --output path.md
    python -m tools.daily_report --config /opt/oi-radar/config.toml

Designed to run via cron / systemd-timer at e.g. 00:30 UTC. Idempotent:
re-running for the same date overwrites the file in-place. Pure
read-only against the DB — never mutates rows.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import datetime, date, time, timedelta, timezone
from pathlib import Path

from common.config import load_config
from common.db import get_pool, table


# ---------------------------------------------------------------------------
# Data shape
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TradeStatusRow:
    side: str
    status: str
    n: int
    pnl: float


@dataclass(frozen=True)
class SymbolPnlRow:
    symbol: str
    side: str
    n: int
    pnl: float
    tp: int
    sl: int


@dataclass(frozen=True)
class RejectReasonRow:
    reason: str
    n: int


@dataclass(frozen=True)
class HourPnlRow:
    side: str
    hour_utc: int
    tp: int
    sl: int
    pnl: float


@dataclass(frozen=True)
class SignalTypeRow:
    signal_type: str
    n: int


@dataclass(frozen=True)
class TelegramEventRow:
    event_type: str
    status: str
    n: int


@dataclass(frozen=True)
class ReportData:
    start: datetime
    end: datetime
    trade_status: list[TradeStatusRow]
    symbol_pnl: list[SymbolPnlRow]
    reject_reasons: list[RejectReasonRow]
    hour_pnl: list[HourPnlRow]
    signal_types: list[SignalTypeRow]
    telegram_events: list[TelegramEventRow]
    mfe_buy_winners: float | None
    mfe_buy_losers: float | None


# ---------------------------------------------------------------------------
# SQL aggregation
# ---------------------------------------------------------------------------


_CLOSED_STATUSES = (
    "tp_hit",
    "sl_hit",
    "managed_exit",
    "time_exit",
    "protect_failed",
)


async def collect_report_data(pool, *, schema: str, start: datetime, end: datetime) -> ReportData:
    """One round-trip per metric. Time window is [start, end) in UTC.

    Attribution rule:
      - closed trades (tp_hit / sl_hit / managed_exit / time_exit /
        protect_failed) anchor on closed_at — that is when the realized
        PnL actually lands. A trade opened yesterday and closed today
        belongs to today.
      - rejected / open / entry_unknown / orphan_position rows anchor on
        created_at because they have no closed_at (rejected) or because
        we want them to surface in the day the bot decided about them
        (open, entry_*).

    Without this split, intra-day reports double-count or under-count
    PnL because tp_hit / sl_hit are stamped at the time of fill, not
    the time of entry. A re-run for a past date also drifts as more
    trades close — the report would never be stable.
    """
    trades = table("analytics.auto_trades", schema)
    signals = table("analytics.signals", schema)
    pushes = table("analytics.telegram_pushes", schema)

    closed_list = "(" + ",".join(f"'{s}'" for s in _CLOSED_STATUSES) + ")"

    # Two-bucket union: closed rows by closed_at, everything else by
    # created_at. Stable across re-runs of the same date.
    status_rows = await pool.fetch(f"""
        SELECT side, status, count(*)::int AS n,
               coalesce(sum(realized_pnl_usdt), 0)::float AS pnl
        FROM {trades}
        WHERE (
            (status IN {closed_list}
             AND closed_at >= $1 AND closed_at < $2)
            OR (status NOT IN {closed_list}
                AND created_at >= $1 AND created_at < $2)
        )
        GROUP BY side, status
        ORDER BY side, status
    """, start, end)

    symbol_rows = await pool.fetch(f"""
        SELECT symbol, side, count(*)::int AS n,
               coalesce(sum(realized_pnl_usdt), 0)::float AS pnl,
               count(*) FILTER (WHERE status = 'tp_hit')::int AS tp,
               count(*) FILTER (WHERE status = 'sl_hit')::int AS sl
        FROM {trades}
        WHERE closed_at >= $1 AND closed_at < $2
          AND status IN {closed_list}
        GROUP BY symbol, side
        ORDER BY pnl DESC
    """, start, end)

    # First-reason histogram. rejected has no closed_at so created_at
    # is the right anchor — also matches operator intuition of "which
    # rejects happened today".
    reject_rows = await pool.fetch(f"""
        SELECT COALESCE(reject_reasons->>0, '<none>') AS reason,
               count(*)::int AS n
        FROM {trades}
        WHERE created_at >= $1 AND created_at < $2
          AND status = 'rejected'
        GROUP BY reason
        ORDER BY n DESC
        LIMIT 25
    """, start, end)

    # hour_pnl: anchor on closed_at (date attribution), bucket by hour
    # of opened_at (operator wants "what hour of day were the winning
    # entries"). A trade opened at 14:00 yesterday and closed today
    # goes into TODAY'S hour=14 bucket — that is when the PnL hit.
    hour_rows = await pool.fetch(f"""
        SELECT side, EXTRACT(HOUR FROM opened_at)::int AS hour_utc,
               count(*) FILTER (WHERE status = 'tp_hit')::int AS tp,
               count(*) FILTER (WHERE status = 'sl_hit')::int AS sl,
               coalesce(sum(realized_pnl_usdt), 0)::float AS pnl
        FROM {trades}
        WHERE closed_at >= $1 AND closed_at < $2
          AND status IN ('tp_hit', 'sl_hit')
        GROUP BY side, hour_utc
        ORDER BY side, hour_utc
    """, start, end)

    signal_type_rows = await pool.fetch(f"""
        SELECT signal_type, count(*)::int AS n
        FROM {signals}
        WHERE first_seen_at >= $1 AND first_seen_at < $2
        GROUP BY signal_type
        ORDER BY n DESC
    """, start, end)

    telegram_rows = await pool.fetch(f"""
        SELECT event_type, status, count(*)::int AS n
        FROM {pushes}
        WHERE sent_at >= $1 AND sent_at < $2
        GROUP BY event_type, status
        ORDER BY event_type, status
    """, start, end)

    mfe_buy_winners = await pool.fetchval(f"""
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY max_favorable_pct)::float
        FROM {trades}
        WHERE closed_at >= $1 AND closed_at < $2
          AND side = 'BUY' AND status = 'tp_hit'
          AND max_favorable_pct IS NOT NULL
    """, start, end)
    mfe_buy_losers = await pool.fetchval(f"""
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY max_favorable_pct)::float
        FROM {trades}
        WHERE closed_at >= $1 AND closed_at < $2
          AND side = 'BUY' AND status = 'sl_hit'
          AND max_favorable_pct IS NOT NULL
    """, start, end)

    return ReportData(
        start=start, end=end,
        trade_status=[
            TradeStatusRow(r["side"], r["status"], r["n"], float(r["pnl"]))
            for r in status_rows
        ],
        symbol_pnl=[
            SymbolPnlRow(r["symbol"], r["side"], r["n"], float(r["pnl"]),
                         r["tp"], r["sl"])
            for r in symbol_rows
        ],
        reject_reasons=[
            RejectReasonRow(r["reason"], r["n"]) for r in reject_rows
        ],
        hour_pnl=[
            HourPnlRow(r["side"], r["hour_utc"], r["tp"], r["sl"],
                       float(r["pnl"]))
            for r in hour_rows
        ],
        signal_types=[
            SignalTypeRow(r["signal_type"], r["n"]) for r in signal_type_rows
        ],
        telegram_events=[
            TelegramEventRow(r["event_type"], r["status"], r["n"])
            for r in telegram_rows
        ],
        mfe_buy_winners=(
            float(mfe_buy_winners) if mfe_buy_winners is not None else None
        ),
        mfe_buy_losers=(
            float(mfe_buy_losers) if mfe_buy_losers is not None else None
        ),
    )


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------


def render_markdown(d: ReportData) -> str:
    """Render the report. Pure function: deterministic output for given
    data so the snapshot tests are stable."""
    lines: list[str] = []
    days = (d.end - d.start).days
    title_range = (
        d.start.strftime("%Y-%m-%d")
        if days <= 1
        else f"{d.start.strftime('%Y-%m-%d')} → "
             f"{(d.end - timedelta(days=1)).strftime('%Y-%m-%d')}"
    )
    lines.append(f"# OI Radar Daily Report — {title_range} (UTC)")
    lines.append("")
    lines.append(f"_Window: {d.start.isoformat()} to {d.end.isoformat()} ({days}d)_")
    lines.append("")

    # ---- Trade summary ----
    lines.append("## Trade status")
    if not d.trade_status:
        lines.append("_no trades in window_")
    else:
        lines.append("| side | status | n | pnl_usdt |")
        lines.append("|---|---|---:|---:|")
        for r in d.trade_status:
            lines.append(f"| {r.side} | {r.status} | {r.n} | {r.pnl:+.2f} |")
        total_pnl = sum(r.pnl for r in d.trade_status)
        lines.append(f"\n**Net realized PnL (window): {total_pnl:+.2f} USDT**")
        win_rate = _win_rate_buy(d)
        if win_rate is not None:
            lines.append(f"\n**BUY win rate (tp_hit / (tp_hit+sl_hit)): {win_rate:.1%}**")
    lines.append("")

    # ---- Top winners / losers ----
    lines.append("## Symbols by PnL (closed only)")
    if not d.symbol_pnl:
        lines.append("_no closed trades_")
    else:
        winners = [r for r in d.symbol_pnl if r.pnl > 0][:10]
        losers = sorted(
            (r for r in d.symbol_pnl if r.pnl < 0), key=lambda r: r.pnl,
        )[:10]
        lines.append("### Top winners")
        if winners:
            lines.append("| symbol | side | n | pnl | tp | sl |")
            lines.append("|---|---|---:|---:|---:|---:|")
            for r in winners:
                lines.append(
                    f"| {r.symbol} | {r.side} | {r.n} | {r.pnl:+.2f} | "
                    f"{r.tp} | {r.sl} |"
                )
        else:
            lines.append("_none_")
        lines.append("")
        lines.append("### Top losers")
        if losers:
            lines.append("| symbol | side | n | pnl | tp | sl |")
            lines.append("|---|---|---:|---:|---:|---:|")
            for r in losers:
                lines.append(
                    f"| {r.symbol} | {r.side} | {r.n} | {r.pnl:+.2f} | "
                    f"{r.tp} | {r.sl} |"
                )
        else:
            lines.append("_none_")
    lines.append("")

    # ---- Rejects ----
    lines.append("## Reject reasons (first reason in list)")
    if not d.reject_reasons:
        lines.append("_no rejected signals_")
    else:
        lines.append("| reason | n |")
        lines.append("|---|---:|")
        for r in d.reject_reasons:
            lines.append(f"| `{r.reason}` | {r.n} |")
    lines.append("")

    # ---- Hour-of-day ----
    lines.append("## PnL by UTC hour")
    if not d.hour_pnl:
        lines.append("_no closes in window_")
    else:
        lines.append("| side | hour | tp | sl | pnl |")
        lines.append("|---|---:|---:|---:|---:|")
        for r in d.hour_pnl:
            lines.append(
                f"| {r.side} | {r.hour_utc:02d} | {r.tp} | {r.sl} | "
                f"{r.pnl:+.2f} |"
            )
    lines.append("")

    # ---- MFE distribution ----
    lines.append("## MFE distribution (BUY)")
    if d.mfe_buy_winners is None and d.mfe_buy_losers is None:
        lines.append("_no MFE-instrumented BUY closes_")
    else:
        lines.append("| group | median MFE % |")
        lines.append("|---|---:|")
        if d.mfe_buy_winners is not None:
            lines.append(f"| tp_hit | {d.mfe_buy_winners:+.2f} |")
        if d.mfe_buy_losers is not None:
            lines.append(f"| sl_hit | {d.mfe_buy_losers:+.2f} |")
        lines.append("")
        lines.append(
            "_Threshold guide: if the SL-group median MFE is well above 0, a "
            "software breakeven arm somewhere below that value would rescue "
            "the median loser without sacrificing many winners._"
        )
    lines.append("")

    # ---- Signals ----
    lines.append("## Signal types emitted")
    if not d.signal_types:
        lines.append("_no signals_")
    else:
        lines.append("| signal_type | n |")
        lines.append("|---|---:|")
        for r in d.signal_types:
            lines.append(f"| {r.signal_type} | {r.n} |")
    lines.append("")

    # ---- Telegram ----
    lines.append("## Telegram pushes")
    if not d.telegram_events:
        lines.append("_no pushes_")
    else:
        lines.append("| event_type | status | n |")
        lines.append("|---|---|---:|")
        for r in d.telegram_events:
            lines.append(f"| {r.event_type} | {r.status} | {r.n} |")
    lines.append("")

    return "\n".join(lines)


def _win_rate_buy(d: ReportData) -> float | None:
    tp = sum(r.n for r in d.trade_status if r.side == "BUY" and r.status == "tp_hit")
    sl = sum(r.n for r in d.trade_status if r.side == "BUY" and r.status == "sl_hit")
    if tp + sl == 0:
        return None
    return tp / (tp + sl)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _resolve_window(args: argparse.Namespace) -> tuple[datetime, datetime]:
    """Return [start, end) in UTC. Default = yesterday UTC (so the day is
    fully closed when the report runs at e.g. 00:30 UTC)."""
    if args.date:
        target = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        target = (datetime.now(timezone.utc) - timedelta(days=1)).date()
    end = datetime.combine(target + timedelta(days=1), time.min, tzinfo=timezone.utc)
    start = datetime.combine(
        target - timedelta(days=max(args.days - 1, 0)), time.min, tzinfo=timezone.utc,
    )
    return start, end


def _default_output_path(start: datetime, end: datetime) -> Path:
    days = (end - start).days
    base = "reports"
    if days <= 1:
        name = f"daily-{start.strftime('%Y-%m-%d')}.md"
    else:
        name = (
            f"daily-{start.strftime('%Y-%m-%d')}_"
            f"{(end - timedelta(days=1)).strftime('%Y-%m-%d')}.md"
        )
    return Path(base) / name


async def _amain(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    dsn = (cfg.get("db") or {}).get("dsn") or os.environ.get("OI_RADAR_DSN")
    if not dsn:
        print("OI_RADAR_DSN not set (and config.toml [db].dsn empty)", file=sys.stderr)
        return 2
    schema = (cfg.get("db") or {}).get("schema") or "default"
    pool = await get_pool(dsn)
    start, end = _resolve_window(args)
    data = await collect_report_data(pool, schema=schema, start=start, end=end)
    text = render_markdown(data)
    if args.dry_run:
        print(text)
        return 0
    out = Path(args.output) if args.output else _default_output_path(start, end)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    print(f"Wrote {out} ({len(text)} bytes)", file=sys.stderr)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="OI Radar daily report generator")
    p.add_argument("--date", help="UTC date YYYY-MM-DD (default: yesterday)")
    p.add_argument(
        "--days", type=int, default=1,
        help="Number of days back to aggregate, ending on --date (default 1)",
    )
    p.add_argument("--config", default="config.toml")
    p.add_argument("--output", help="Output markdown path (default: reports/daily-DATE.md)")
    p.add_argument("--dry-run", action="store_true", help="Print to stdout instead of writing")
    args = p.parse_args()
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    sys.exit(main())
