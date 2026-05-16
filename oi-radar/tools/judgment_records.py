from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg

from common.config import load_config, require_dsn
from common.db import table


DEFAULT_OUTPUT_DIR = Path("reports/judgment-records")


def _normalize(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    return value


def _rows(rows) -> list[dict]:
    return [_normalize(dict(row)) for row in rows]


async def build_export(
    pool: asyncpg.Pool,
    schema: str,
    since: datetime,
    generated_at: datetime,
) -> dict:
    signals = table("analytics.signals", schema)
    scores = table("analytics.scores", schema)
    telegram_pushes = table("analytics.telegram_pushes", schema)

    signal_rows = await pool.fetch(f"""
        SELECT id, symbol, signal_type, status, first_seen_at, last_updated_at,
               closed_at, entry_price, max_price_after, min_price_after,
               max_return_pct, min_return_pct, hit_outcome, trigger_reasons,
               low_risk_count
        FROM {signals}
        WHERE first_seen_at >= $1 OR last_updated_at >= $1 OR closed_at >= $1
        ORDER BY COALESCE(last_updated_at, first_seen_at) DESC, id DESC
    """, since)
    score_rows = await pool.fetch(f"""
        SELECT symbol, ts, opportunity, short_build_risk, control_risk,
               position_safety, labels, explanation
        FROM {scores}
        WHERE ts >= $1
        ORDER BY ts DESC, symbol
    """, since)
    push_rows = await pool.fetch(f"""
        SELECT id, sent_at, symbol, event_type, transition, message_text,
               status, error
        FROM {telegram_pushes}
        WHERE sent_at >= $1
        ORDER BY sent_at DESC, id DESC
    """, since)

    return {
        "generated_at": generated_at.isoformat(),
        "lookback_since": since.isoformat(),
        "schema": schema,
        "signals": _rows(signal_rows),
        "scores": _rows(score_rows),
        "telegram_pushes": _rows(push_rows),
    }


def write_export(output_dir: Path, payload: dict, generated_at: datetime) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = generated_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = output_dir / f"judgment-records-{stamp}.json"
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(path)
    return path


def prune_old_exports(
    output_dir: Path,
    *,
    now: datetime,
    retention_days: int,
) -> list[Path]:
    cutoff = now.timestamp() - retention_days * 24 * 60 * 60
    removed = []
    for path in sorted(output_dir.glob("judgment-records-*.json")):
        if path.stat().st_mtime < cutoff:
            path.unlink()
            removed.append(path)
    return removed


async def export_judgment_records(
    dsn: str,
    schema: str,
    output_dir: Path,
    *,
    lookback_hours: int = 96,
    retention_days: int = 4,
) -> tuple[Path, list[Path], dict]:
    generated_at = datetime.now(timezone.utc)
    since = generated_at - timedelta(hours=lookback_hours)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    try:
        payload = await build_export(pool, schema, since, generated_at)
    finally:
        await pool.close()
    path = write_export(output_dir, payload, generated_at)
    removed = prune_old_exports(output_dir, now=generated_at, retention_days=retention_days)
    return path, removed, payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Export recent OI Radar judgment context.")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--schema")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--lookback-hours", type=int, default=96)
    parser.add_argument("--retention-days", type=int, default=4)
    args = parser.parse_args()

    cfg = load_config(args.config)
    schema = args.schema or cfg["db"].get("schema", "default")
    path, removed, payload = asyncio.run(export_judgment_records(
        require_dsn(cfg),
        schema,
        args.output_dir,
        lookback_hours=args.lookback_hours,
        retention_days=args.retention_days,
    ))
    print(f"Wrote {path}")
    print(
        "Rows: "
        f"signals={len(payload['signals'])}, "
        f"scores={len(payload['scores'])}, "
        f"telegram_pushes={len(payload['telegram_pushes'])}"
    )
    if removed:
        print(f"Pruned {len(removed)} old export(s)")


if __name__ == "__main__":
    main()
