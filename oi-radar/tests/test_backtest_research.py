from datetime import datetime, timezone

from tools.backtest_research import _retire_latest_signal


def test_retire_latest_signal_only_closes_current_signal():
    closed_at = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    active = {
        1: {"id": 1, "symbol": "AAAUSDT", "status": "candidate"},
        2: {"id": 2, "symbol": "AAAUSDT", "status": "launched"},
        3: {"id": 3, "symbol": "BBBUSDT", "status": "candidate"},
    }

    _retire_latest_signal(active, signal_id=2, symbol="AAAUSDT", closed_at=closed_at)

    assert active[1]["status"] == "candidate"
    assert "closed_at" not in active[1]
    assert active[2]["status"] == "retired"
    assert active[2]["closed_at"] == closed_at
    assert active[3]["status"] == "candidate"
