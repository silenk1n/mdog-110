from __future__ import annotations

import argparse
import asyncio

from common.config import ConfigLoader, require_dsn
from common.db import get_pool
from telegram_bot.commands import cmd_risk, cmd_top


async def _main() -> int:
    parser = argparse.ArgumentParser(description="Print lightweight score snapshots.")
    parser.add_argument("view", choices=("top", "risk"))
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("-n", "--limit", type=int, default=10)
    args = parser.parse_args()

    cfg = ConfigLoader(args.config).get()
    pool = await get_pool(require_dsn(cfg))
    schema = cfg["db"].get("schema", "default")
    try:
        if args.view == "top":
            text = await cmd_top(pool, n=args.limit, schema=schema)
        else:
            text = await cmd_risk(pool, n=args.limit, schema=schema)
        print(text)
        return 0
    finally:
        await pool.close()


def run() -> None:
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    run()
