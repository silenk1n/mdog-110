"""Coverage for the tools/daily_report.py SQL aggregator + renderer.

The CLI shell is left untested (just argparse + asyncio.run). The
substance — what the SQL pulls and how it formats — is covered by
unit tests on collect_report_data with a fake pool, plus snapshot
tests on render_markdown.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import argparse

import pytest

from tools.daily_report import (
    HourPnlRow,
    RejectReasonRow,
    ReportData,
    SignalTypeRow,
    SymbolPnlRow,
    TelegramEventRow,
    TradeStatusRow,
    _default_output_path,
    _resolve_window,
    collect_report_data,
    render_markdown,
)


class FakePool:
    """Returns canned rows keyed by which substring is in the query.

    Each test sets up a dict {query_keyword: rows_or_value}. fetch /
    fetchval pick the matching entry. Reflects collect_report_data's
    one-query-per-metric pattern faithfully so a SQL refactor that
    breaks the contract surfaces here."""
    def __init__(self, fetch_map: dict, fetchval_map: dict | None = None):
        self._fetch_map = fetch_map
        self._fetchval_map = fetchval_map or {}
        self.fetch_calls: list[str] = []
        self.fetchval_calls: list[str] = []

    async def fetch(self, query, *args):
        self.fetch_calls.append(query)
        for key, rows in self._fetch_map.items():
            if key in query:
                return rows
        return []

    async def fetchval(self, query, *args):
        self.fetchval_calls.append(query)
        for key, val in self._fetchval_map.items():
            if key in query:
                return val
        return None


# ---------------------------------------------------------------------------
# collect_report_data
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_collect_report_data_maps_rows_to_dataclasses():
    pool = FakePool(
        fetch_map={
            "GROUP BY side, status": [
                {"side": "BUY", "status": "tp_hit", "n": 5, "pnl": 18.0},
                {"side": "BUY", "status": "sl_hit", "n": 3, "pnl": -7.5},
            ],
            "GROUP BY symbol, side": [
                {"symbol": "BTCUSDT", "side": "BUY", "n": 2, "pnl": 7.0, "tp": 2, "sl": 0},
                {"symbol": "DOGE", "side": "BUY", "n": 1, "pnl": -2.5, "tp": 0, "sl": 1},
            ],
            "status = 'rejected'": [
                {"reason": "insufficient_margin:avail=1/need=24", "n": 4},
                {"reason": "blocked_hour_utc:13", "n": 2},
            ],
            "GROUP BY side, hour_utc": [
                {"side": "BUY", "hour_utc": 5, "tp": 2, "sl": 0, "pnl": 7.0},
                {"side": "SELL", "hour_utc": 13, "tp": 0, "sl": 2, "pnl": -5.0},
            ],
            "GROUP BY signal_type": [
                {"signal_type": "opportunity", "n": 60},
                {"signal_type": "control_risk", "n": 30},
                {"signal_type": "hidden_short", "n": 2},
            ],
            "GROUP BY event_type, status": [
                {"event_type": "auto_trade_open", "status": "sent", "n": 5},
                {"event_type": "candidate", "status": "sent", "n": 12},
            ],
        },
        fetchval_map={
            "side = 'BUY' AND status = 'tp_hit'": 5.87,
            "side = 'BUY' AND status = 'sl_hit'": 1.51,
        },
    )
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)

    data = await collect_report_data(pool, schema="default", start=start, end=end)

    assert data.start == start
    assert data.end == end
    assert data.trade_status == [
        TradeStatusRow("BUY", "tp_hit", 5, 18.0),
        TradeStatusRow("BUY", "sl_hit", 3, -7.5),
    ]
    assert data.symbol_pnl[0] == SymbolPnlRow(
        "BTCUSDT", "BUY", 2, 7.0, 2, 0,
    )
    assert data.reject_reasons[0].reason == "insufficient_margin:avail=1/need=24"
    assert data.hour_pnl == [
        HourPnlRow("BUY", 5, 2, 0, 7.0),
        HourPnlRow("SELL", 13, 0, 2, -5.0),
    ]
    assert data.signal_types == [
        SignalTypeRow("opportunity", 60),
        SignalTypeRow("control_risk", 30),
        SignalTypeRow("hidden_short", 2),
    ]
    assert data.telegram_events == [
        TelegramEventRow("auto_trade_open", "sent", 5),
        TelegramEventRow("candidate", "sent", 12),
    ]
    assert data.mfe_buy_winners == pytest.approx(5.87)
    assert data.mfe_buy_losers == pytest.approx(1.51)


@pytest.mark.asyncio
async def test_status_query_uses_closed_at_for_closed_and_created_at_for_others():
    """Codex finding on PR #31: closed trades attribute by closed_at,
    not created_at, otherwise a trade opened yesterday and closed
    today is misallocated across day boundaries.

    Lock the SQL shape so a regression on the anchor column is loud:
    the trade_status query must reference closed_at for the closed
    statuses and created_at for the rest."""
    pool = FakePool(fetch_map={}, fetchval_map={})
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)

    await collect_report_data(pool, schema="default", start=start, end=end)

    # status_rows query — find it by the GROUP BY side, status fragment
    status_q = next(
        q for q in pool.fetch_calls if "GROUP BY side, status" in q
    )
    assert "closed_at >= $1 AND closed_at < $2" in status_q
    assert "created_at >= $1 AND created_at < $2" in status_q
    assert "tp_hit" in status_q and "sl_hit" in status_q

    # symbol_pnl must filter by closed_at exclusively
    symbol_q = next(
        q for q in pool.fetch_calls if "GROUP BY symbol, side" in q
    )
    assert "closed_at >= $1 AND closed_at < $2" in symbol_q
    assert "created_at" not in symbol_q
    assert "protect_failed" in symbol_q and "time_exit" in symbol_q

    # hour_pnl: closed_at for date attribution, opened_at only for the
    # HOUR extraction (operator wants "what hour of day was the entry").
    # It must include both BUY and SELL after short flow is enabled.
    hour_q = next(
        q for q in pool.fetch_calls if "GROUP BY side, hour_utc" in q
    )
    assert "closed_at >= $1 AND closed_at < $2" in hour_q
    assert "EXTRACT(HOUR FROM opened_at)" in hour_q
    assert "side = 'BUY'" not in hour_q

    # reject_reasons stay on created_at — rejected rows have no
    # closed_at; we want "rejects that happened today"
    reject_q = next(
        q for q in pool.fetch_calls if "status = 'rejected'" in q
    )
    assert "created_at >= $1 AND created_at < $2" in reject_q
    assert "closed_at" not in reject_q

    # MFE percentile queries — closed_at
    for mfe_q in pool.fetchval_calls:
        assert "closed_at >= $1 AND closed_at < $2" in mfe_q
        assert "max_favorable_pct IS NOT NULL" in mfe_q


@pytest.mark.asyncio
async def test_collect_report_data_empty_window_returns_empty_lists():
    pool = FakePool(fetch_map={}, fetchval_map={})
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)

    data = await collect_report_data(pool, schema="default", start=start, end=end)

    assert data.trade_status == []
    assert data.symbol_pnl == []
    assert data.reject_reasons == []
    assert data.hour_pnl == []
    assert data.signal_types == []
    assert data.telegram_events == []
    assert data.mfe_buy_winners is None
    assert data.mfe_buy_losers is None


# ---------------------------------------------------------------------------
# render_markdown
# ---------------------------------------------------------------------------


def _empty_data(start: datetime, end: datetime) -> ReportData:
    return ReportData(
        start=start, end=end,
        trade_status=[], symbol_pnl=[], reject_reasons=[],
        hour_pnl=[], signal_types=[], telegram_events=[],
        mfe_buy_winners=None, mfe_buy_losers=None,
    )


def test_render_markdown_empty_window_is_well_formed():
    """Even a no-activity day should produce a valid report so the
    cron job never silently outputs nothing."""
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    out = render_markdown(_empty_data(start, end))

    assert out.startswith("# OI Radar Daily Report — 2026-05-15 (UTC)")
    assert "## Trade status" in out
    assert "_no trades in window_" in out
    assert "## Symbols by PnL" in out
    assert "## Reject reasons" in out
    assert "## PnL by UTC hour" in out
    assert "## MFE distribution (BUY)" in out
    assert "## Signal types emitted" in out
    assert "## Telegram pushes" in out


def test_render_markdown_includes_net_pnl_and_win_rate():
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    data = ReportData(
        start=start, end=end,
        trade_status=[
            TradeStatusRow("BUY", "tp_hit", 6, 21.84),
            TradeStatusRow("BUY", "sl_hit", 4, -10.0),
        ],
        symbol_pnl=[],
        reject_reasons=[],
        hour_pnl=[],
        signal_types=[],
        telegram_events=[],
        mfe_buy_winners=None,
        mfe_buy_losers=None,
    )
    out = render_markdown(data)
    assert "Net realized PnL (window): +11.84 USDT" in out
    assert "BUY win rate (tp_hit / (tp_hit+sl_hit)): 60.0%" in out


def test_render_markdown_winners_and_losers_split_correctly():
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    data = ReportData(
        start=start, end=end,
        trade_status=[],
        symbol_pnl=[
            SymbolPnlRow("BTC", "BUY", 2, 7.0, 2, 0),
            SymbolPnlRow("ETH", "BUY", 1, -2.0, 0, 1),
            SymbolPnlRow("DOGE", "BUY", 0, 0.0, 0, 0),  # zero excluded
        ],
        reject_reasons=[],
        hour_pnl=[],
        signal_types=[],
        telegram_events=[],
        mfe_buy_winners=None,
        mfe_buy_losers=None,
    )
    out = render_markdown(data)
    assert "### Top winners" in out
    assert "| BTC | BUY | 2 | +7.00 | 2 | 0 |" in out
    assert "### Top losers" in out
    assert "| ETH | BUY | 1 | -2.00 | 0 | 1 |" in out
    # zero-PnL row classified neither winner nor loser
    assert "DOGE" not in out


def test_render_markdown_hour_pnl_includes_side():
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    data = ReportData(
        start=start,
        end=end,
        trade_status=[],
        symbol_pnl=[],
        reject_reasons=[],
        hour_pnl=[
            HourPnlRow("BUY", 5, 2, 0, 7.0),
            HourPnlRow("SELL", 13, 0, 2, -5.0),
        ],
        signal_types=[],
        telegram_events=[],
        mfe_buy_winners=None,
        mfe_buy_losers=None,
    )

    out = render_markdown(data)

    assert "## PnL by UTC hour" in out
    assert "| side | hour | tp | sl | pnl |" in out
    assert "| BUY | 05 | 2 | 0 | +7.00 |" in out
    assert "| SELL | 13 | 0 | 2 | -5.00 |" in out


def test_render_markdown_multi_day_title_uses_range():
    start = datetime(2026, 5, 9, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    out = render_markdown(_empty_data(start, end))
    assert out.startswith("# OI Radar Daily Report — 2026-05-09 → 2026-05-15 (UTC)")


def test_render_markdown_mfe_table_renders_when_present():
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    data = ReportData(
        start=start, end=end,
        trade_status=[],
        symbol_pnl=[],
        reject_reasons=[],
        hour_pnl=[],
        signal_types=[],
        telegram_events=[],
        mfe_buy_winners=5.87,
        mfe_buy_losers=1.51,
    )
    out = render_markdown(data)
    assert "| tp_hit | +5.87 |" in out
    assert "| sl_hit | +1.51 |" in out
    assert "software breakeven arm" in out


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


def test_resolve_window_default_is_yesterday_utc():
    args = argparse.Namespace(date=None, days=1)
    start, end = _resolve_window(args)
    assert (end - start) == _one_day()
    assert end.tzinfo == timezone.utc
    # yesterday UTC, exactly midnight to midnight
    assert end.time() == datetime.min.time()


def test_resolve_window_with_explicit_date_uses_that_day():
    args = argparse.Namespace(date="2026-05-15", days=1)
    start, end = _resolve_window(args)
    assert start == datetime(2026, 5, 15, tzinfo=timezone.utc)
    assert end == datetime(2026, 5, 16, tzinfo=timezone.utc)


def test_resolve_window_with_days_7_spans_a_week():
    args = argparse.Namespace(date="2026-05-15", days=7)
    start, end = _resolve_window(args)
    assert start == datetime(2026, 5, 9, tzinfo=timezone.utc)
    assert end == datetime(2026, 5, 16, tzinfo=timezone.utc)


def test_default_output_path_single_day():
    start = datetime(2026, 5, 15, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    assert _default_output_path(start, end) == Path("reports/daily-2026-05-15.md")


def test_default_output_path_multi_day():
    start = datetime(2026, 5, 9, tzinfo=timezone.utc)
    end = datetime(2026, 5, 16, tzinfo=timezone.utc)
    assert _default_output_path(start, end) == Path(
        "reports/daily-2026-05-09_2026-05-15.md"
    )


def _one_day():
    from datetime import timedelta
    return timedelta(days=1)
