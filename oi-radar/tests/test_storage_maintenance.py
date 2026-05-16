from datetime import datetime

import pytest

from tools.storage_maintenance import (
    _validate_time_expr,
    cleanup_retired_symbols,
    cleanup_storage,
    format_cleanup_result,
    format_storage_status,
    format_symbol_cleanup_result,
    human_bytes,
    retention_config,
    storage_status,
)


class FakePool:
    def __init__(self, fail_cleanup_audit=False):
        self.count_queries = []
        self.fetch_queries = []
        self.delete_queries = []
        self.fail_cleanup_audit = fail_cleanup_audit
        self.transactions_started = 0
        self.transactions_committed = 0
        self.transactions_rolled_back = 0

    async def fetchval(self, query, *args):
        if query.startswith("SELECT pg_database_size"):
            return 2048
        self.count_queries.append((query, args))
        return 3

    async def fetchrow(self, *_args):
        return {"bytes": 1024, "approx_rows": 12}

    async def execute(self, query, *args):
        self.delete_queries.append((query, args))
        normalized = query.lstrip().upper()
        if (
            self.fail_cleanup_audit
            and normalized.startswith("INSERT INTO")
            and "cleanup_history" in query
        ):
            raise RuntimeError("audit insert failed")
        if normalized.startswith("DELETE"):
            return "DELETE 3"
        if normalized.startswith("INSERT"):
            return "INSERT 0 1"
        if "PG_NOTIFY" in normalized:
            return "SELECT 1"
        return "CREATE 0"

    async def fetch(self, query, *args):
        self.fetch_queries.append((query, args))
        return [{
            "symbol": "BADUSDT",
            "last_seen": datetime(2026, 1, 1),
            "rows_seen": 288,
        }]

    def acquire(self):
        return _AcquireCtx(self)

    def transaction(self):
        return _TransactionCtx(self)


class _AcquireCtx:
    def __init__(self, pool):
        self._pool = pool

    async def __aenter__(self):
        return self._pool

    async def __aexit__(self, *_exc):
        return False


class _TransactionCtx:
    def __init__(self, pool):
        self._pool = pool

    async def __aenter__(self):
        self._pool.transactions_started += 1
        return self

    async def __aexit__(self, exc_type, *_exc):
        if exc_type:
            self._pool.transactions_rolled_back += 1
        else:
            self._pool.transactions_committed += 1
        return False


def test_retention_defaults_can_be_overridden():
    cfg = {"retention": {"raw_book_snap_days": 3}}
    r = retention_config(cfg)
    assert r["raw_book_snap_days"] == 3
    assert r["raw_market_days"] == 90
    assert r["auto_symbol_grace_days"] == 30


def test_human_bytes():
    assert human_bytes(512) == "512B"
    assert human_bytes(2048) == "2.0KB"


@pytest.mark.asyncio
async def test_cleanup_storage_dry_run_skips_disabled_signals():
    pool = FakePool()
    result = await cleanup_storage(pool, {"retention": {"signals_days": 0}}, execute=False)

    assert any(r["table"] == "raw.book_snap" and r["retention_days"] == 7 for r in result)
    assert not any(r["table"] == "analytics.signals" for r in result)
    assert pool.delete_queries == []
    assert pool.count_queries
    assert all(isinstance(r["cutoff"], datetime) for r in result)


@pytest.mark.asyncio
async def test_cleanup_storage_execute_deletes_rows():
    pool = FakePool()
    result = await cleanup_storage(pool, {"retention": {"raw_book_snap_days": 7}}, execute=True)

    assert result[0]["rows"] == 3
    assert pool.delete_queries
    assert pool.count_queries == []
    assert pool.transactions_committed == 1


@pytest.mark.asyncio
async def test_storage_status_format_contains_disk_and_tables():
    pool = FakePool()
    status = await storage_status(pool, {"retention": {}}, path="/")
    text = format_storage_status(status)

    assert "OI Radar 存储状态" in text
    assert "Postgres" in text
    assert "raw.book_snap" in text


def test_format_cleanup_result_requires_confirmation_on_dry_run():
    text = format_cleanup_result([{
        "table": "raw.book_snap",
        "retention_days": 7,
        "cutoff": datetime.now(),
        "rows": 10,
    }], execute=False)

    assert "/cleanup_age_run CONFIRM" in text


@pytest.mark.asyncio
async def test_cleanup_retired_symbols_requires_active_pool():
    pool = FakePool()
    result = await cleanup_retired_symbols(pool, {"collector": {"symbols": []}}, execute=False)

    assert result == []
    assert pool.count_queries == []


@pytest.mark.asyncio
async def test_cleanup_retired_symbols_skips_full_mode_without_excludes():
    pool = FakePool()
    result = await cleanup_retired_symbols(
        pool,
        {"collector": {"symbols": ["*"], "symbols_exclude": []}},
        execute=False,
    )

    assert result == []
    assert pool.count_queries == []


@pytest.mark.asyncio
async def test_cleanup_retired_symbols_targets_excludes_in_full_mode():
    pool = FakePool()
    result = await cleanup_retired_symbols(
        pool,
        {"collector": {"symbols": ["*"], "symbols_exclude": ["BADUSDT"]}},
        execute=False,
    )

    assert result[0]["symbol"] == "BADUSDT"
    query, args = pool.fetch_queries[0]
    assert "symbol = ANY" in query
    assert args[0] == ["BADUSDT"]


@pytest.mark.asyncio
async def test_cleanup_retired_symbols_targets_symbols_not_in_active_pool():
    pool = FakePool()
    cfg = {"collector": {"symbols": ["GOODUSDT"]}, "retention": {"auto_symbol_grace_days": 7}}
    result = await cleanup_retired_symbols(pool, cfg, execute=False)

    assert result[0]["symbol"] == "BADUSDT"
    assert result[0]["reason"] == "not_in_active_pool"
    assert result[0]["rows"] > 0
    assert pool.delete_queries == []


def test_format_symbol_cleanup_result_uses_symbol_confirmation():
    text = format_symbol_cleanup_result([{
        "symbol": "BADUSDT",
        "last_seen": datetime(2026, 1, 1),
        "rows_seen": 288,
        "reason": "not_in_active_pool",
        "rows": 10,
        "tables": [],
    }], execute=False)

    assert "淘汰 symbol 清理预览" in text
    assert "/cleanup_run CONFIRM" in text


# ---- regression tests for review fixes ----


def test_validate_time_expr_accepts_safe_expressions():
    assert _validate_time_expr("ts") == "ts"
    assert _validate_time_expr("COALESCE(closed_at,last_updated_at,first_seen_at)") \
        == "COALESCE(closed_at,last_updated_at,first_seen_at)"


@pytest.mark.parametrize("expr", [
    "ts; DROP TABLE foo",
    "ts'",
    "ts--",
    "ts/*x*/",
    "ts OR 1=1",
])
def test_validate_time_expr_rejects_dangerous_input(expr):
    with pytest.raises(ValueError, match="Unsafe time_expr"):
        _validate_time_expr(expr)


@pytest.mark.asyncio
async def test_cleanup_storage_execute_writes_audit_rows():
    pool = FakePool()
    await cleanup_storage(pool, {"retention": {"raw_book_snap_days": 7}},
                          execute=True, source="cli")

    audit_inserts = [q for q, _ in pool.delete_queries
                     if "INSERT INTO" in q and "cleanup_history" in q]
    assert audit_inserts, "every successful DELETE must record an audit row"
    assert any("CREATE TABLE IF NOT EXISTS raw.cleanup_history" in q
               for q, _ in pool.delete_queries)
    # Confirm both source and action are bound parameters, not interpolated.
    inserted_args = [args for q, args in pool.delete_queries
                     if "INSERT INTO" in q and "cleanup_history" in q]
    for args in inserted_args:
        assert args[0] == "cli"
        assert args[1] == "age"
    assert pool.transactions_committed == 1


@pytest.mark.asyncio
async def test_cleanup_storage_execute_rolls_back_when_audit_insert_fails():
    pool = FakePool(fail_cleanup_audit=True)

    with pytest.raises(RuntimeError, match="audit insert failed"):
        await cleanup_storage(pool, {"retention": {"raw_book_snap_days": 7}},
                              execute=True, source="cli")

    assert any(q.startswith("DELETE FROM raw.book_snap")
               for q, _ in pool.delete_queries)
    assert pool.transactions_started == 1
    assert pool.transactions_rolled_back == 1
    assert pool.transactions_committed == 0


@pytest.mark.asyncio
async def test_cleanup_storage_dry_run_does_not_audit():
    pool = FakePool()
    await cleanup_storage(pool, {"retention": {"raw_book_snap_days": 7}},
                          execute=False, source="timer")

    audit_inserts = [q for q, _ in pool.delete_queries
                     if "cleanup_history" in q]
    assert audit_inserts == []


class _NotifyingPool(FakePool):
    def __init__(self, candidates):
        super().__init__()
        self._candidates = candidates
        self.notified = []

    async def fetch(self, *_args):
        return self._candidates

    async def execute(self, query, *args):
        # Capture pg_notify calls for assertion.
        if "pg_notify" in query:
            self.notified.append(args)
        return await super().execute(query, *args)


@pytest.mark.asyncio
async def test_timer_dry_run_emits_system_alert_when_candidates_present():
    pool = _NotifyingPool([{
        "symbol": "BADUSDT",
        "last_seen": datetime(2026, 1, 1),
        "rows_seen": 288,
    }])
    cfg = {"collector": {"symbols": ["GOODUSDT"]}, "retention": {}}
    result = await cleanup_retired_symbols(pool, cfg, execute=False, source="timer")

    assert result, "should find a candidate"
    alert_inserts = [args for q, args in pool.delete_queries
                     if "INSERT INTO raw.system_alerts" in q]
    assert alert_inserts, "timer dry-run must persist candidates as system_alert"
    assert alert_inserts[0][0] == "storage_maintenance"
    assert alert_inserts[0][1] == "info"
    notify_args = [args for args in pool.notified]
    assert notify_args, "timer dry-run must surface candidates via system_alert"
    assert notify_args[0][0] == "system_alert"


@pytest.mark.asyncio
async def test_telegram_dry_run_does_not_emit_alert():
    pool = _NotifyingPool([{
        "symbol": "BADUSDT",
        "last_seen": datetime(2026, 1, 1),
        "rows_seen": 288,
    }])
    cfg = {"collector": {"symbols": ["GOODUSDT"]}, "retention": {}}
    await cleanup_retired_symbols(pool, cfg, execute=False, source="telegram")

    # Only timer source should self-notify (operator triggered the run themselves).
    assert pool.notified == []
    assert not any("INSERT INTO raw.system_alerts" in q
                   for q, _ in pool.delete_queries)


def test_run_rejects_conflicting_dry_and_execute_flags(capsys):
    import sys
    from tools.storage_maintenance import run

    sys.argv = ["storage_maintenance", "--dry-run", "--execute"]
    with pytest.raises(SystemExit):
        run()
    err = capsys.readouterr().err
    assert "not allowed" in err or "argument" in err
