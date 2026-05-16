from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os

import pytest

from tools.judgment_records import build_export, prune_old_exports


class _FakePool:
    def __init__(self):
        self.queries = []
        self._rows = [
            [{"id": 1, "symbol": "AAA", "entry_price": Decimal("1.23")}],
            [{"symbol": "AAA", "opportunity": Decimal("71.5")}],
            [{"symbol": "AAA", "event_type": "candidate", "message_text": "推送内容"}],
        ]

    async def fetch(self, query, *args):
        self.queries.append((query, args))
        return self._rows.pop(0)


@pytest.mark.asyncio
async def test_build_export_collects_recent_judgment_context():
    now = datetime(2026, 5, 9, 8, 0, tzinfo=timezone.utc)
    since = now - timedelta(hours=48)
    pool = _FakePool()

    payload = await build_export(pool, "default", since, now)

    assert payload["schema"] == "default"
    assert payload["generated_at"] == "2026-05-09T08:00:00+00:00"
    assert payload["lookback_since"] == "2026-05-07T08:00:00+00:00"
    assert payload["signals"][0]["entry_price"] == 1.23
    assert payload["scores"][0]["opportunity"] == 71.5
    assert payload["telegram_pushes"][0]["message_text"] == "推送内容"
    assert all(args == (since,) for _query, args in pool.queries)


def test_prune_old_exports_removes_files_older_than_retention(tmp_path):
    now = datetime(2026, 5, 9, 8, 0, tzinfo=timezone.utc)
    old_file = tmp_path / "judgment-records-old.json"
    recent_file = tmp_path / "judgment-records-recent.json"
    unrelated_file = tmp_path / "other.json"
    old_file.write_text("{}", encoding="utf-8")
    recent_file.write_text("{}", encoding="utf-8")
    unrelated_file.write_text("{}", encoding="utf-8")

    old_ts = (now - timedelta(days=3)).timestamp()
    recent_ts = (now - timedelta(hours=12)).timestamp()
    old_file.touch()
    recent_file.touch()
    unrelated_file.touch()
    os.utime(old_file, (old_ts, old_ts))
    os.utime(recent_file, (recent_ts, recent_ts))

    removed = prune_old_exports(tmp_path, now=now, retention_days=2)

    assert removed == [old_file]
    assert not old_file.exists()
    assert recent_file.exists()
    assert unrelated_file.exists()
