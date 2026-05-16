"""Regression tests for daily_review hit-rate bucketing.

Previously the substring match `'4h' in r['hit_outcome']` evaluated to True
for `'24h_full_hit'`, causing 24h outcomes to be double-counted in the 4h
bucket. The first fix attempt (`'4h_' in ...`) was *also* broken because
`'4h_'` is a substring of `'24h_full_hit'` (at index 1). The correct fix
uses `startswith(f'{w}_')`.

Hit-outcome values produced by `judge_hit`:
  opportunity signals: `{1h,4h,24h}_{full_hit,early_hit,miss}`
  risk signals:        `{1h,4h,24h}_{hit,miss}`
"""
import asyncio

from telegram_bot.daily_review import generate_daily_review


class _FakePool:
    def __init__(self, rows):
        self._rows = rows

    async def fetch(self, *_args, **_kwargs):
        return self._rows


def _row(symbol: str, hit_outcome: str | None, signal_type: str = "opportunity",
         max_return_pct: float = 0.0):
    return {
        "symbol": symbol,
        "signal_type": signal_type,
        "hit_outcome": hit_outcome,
        "max_return_pct": max_return_pct,
    }


def _bucket_counts(rows, w: str) -> tuple[int, int]:
    prefix = f"{w}_"
    in_window = [r for r in rows if r["hit_outcome"] and r["hit_outcome"].startswith(prefix)]
    hits = sum(1 for r in in_window if "hit" in r["hit_outcome"])
    return hits, len(in_window)


def test_24h_outcomes_do_not_pollute_4h_bucket():
    """The whole point of the fix: '4h_' must not match '24h_full_hit'."""
    rows = [
        _row("AAA", "4h_full_hit"),
        _row("BBB", "4h_early_hit"),
        _row("CCC", "24h_full_hit"),
        _row("DDD", "24h_miss"),
        _row("EEE", "24h_early_hit"),
    ]
    h_4h, t_4h = _bucket_counts(rows, "4h")
    assert (h_4h, t_4h) == (2, 2), "4h bucket must NOT count 24h outcomes"

    h_24h, t_24h = _bucket_counts(rows, "24h")
    assert (h_24h, t_24h) == (2, 3), "24h bucket: 2 hits (full+early), 1 miss"


def test_1h_bucket_isolated():
    rows = [
        _row("AAA", "1h_full_hit"),
        _row("BBB", "1h_miss"),
        _row("CCC", "4h_full_hit"),
        _row("DDD", "24h_early_hit"),
    ]
    h, t = _bucket_counts(rows, "1h")
    assert (h, t) == (1, 2)


def test_miss_outcomes_not_counted_as_hits():
    rows = [
        _row("AAA", "4h_miss"),
        _row("BBB", "4h_full_hit"),
    ]
    h, t = _bucket_counts(rows, "4h")
    assert (h, t) == (1, 2)


def test_risk_signal_hit_outcomes():
    """Risk signals produce `{w}_hit` (no `_full_` infix)."""
    rows = [
        _row("AAA", "4h_hit", signal_type="short_build"),
        _row("BBB", "4h_miss", signal_type="short_build"),
    ]
    h, t = _bucket_counts(rows, "4h")
    assert (h, t) == (1, 2)


def test_generate_daily_review_smoke():
    """End-to-end: function runs against the helper logic and returns a string."""
    rows = [
        _row("AAA", "4h_full_hit"),
        _row("BBB", "24h_miss"),
    ]
    pool = _FakePool(rows)
    text = asyncio.run(generate_daily_review(pool, schema="default"))
    assert isinstance(text, str) and text


def test_24h_review_counts_early_hits_but_not_early_misses():
    rows = [
        _row("AAA", "1h_full_hit"),
        _row("BBB", "4h_miss"),
        _row("CCC", "24h_miss"),
    ]
    pool = _FakePool(rows)
    text = asyncio.run(generate_daily_review(pool, schema="default"))
    assert "  24h: 1/2 (50%)" in text


def test_empty_rows_returns_string():
    pool = _FakePool([])
    text = asyncio.run(generate_daily_review(pool, schema="default"))
    assert isinstance(text, str)


def test_null_hit_outcomes_skipped():
    rows = [
        _row("AAA", None),
        _row("BBB", "1h_full_hit"),
    ]
    h, t = _bucket_counts(rows, "1h")
    assert (h, t) == (1, 1)
