from __future__ import annotations

import argparse
import asyncio
import logging

from telegram import Bot
from telegram.error import TelegramError
from telegram.request import HTTPXRequest

from common.config import ConfigLoader


def _mask(value: str) -> str:
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


async def _main() -> int:
    parser = argparse.ArgumentParser(description="Verify Telegram bot credentials and delivery.")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--send", action="store_true", help="Send a test message to the configured chat.")
    parser.add_argument("--text", default="OI Radar Telegram test OK")
    args = parser.parse_args()

    cfg = ConfigLoader(args.config).get()
    telegram_cfg = cfg.get("telegram", {})
    token = telegram_cfg.get("bot_token", "")
    chat_id = str(telegram_cfg.get("chat_id", ""))
    proxy_url = telegram_cfg.get("proxy_url") or None
    if not token or not chat_id:
        print("Telegram bot_token or chat_id is not configured.")
        return 2

    request = HTTPXRequest(proxy=proxy_url) if proxy_url else None
    bot = Bot(token, request=request)
    try:
        me = await bot.get_me()
        print(f"Bot: @{me.username or me.first_name} id={me.id}")
        print(f"Chat: {_mask(chat_id)}")
        print(f"Proxy: {_mask(proxy_url) if proxy_url else 'none'}")
        if args.send:
            message = await bot.send_message(chat_id=chat_id, text=args.text)
            print(f"Sent message_id={message.message_id}")
        return 0
    except TelegramError as exc:
        print(f"Telegram API check failed: {exc.__class__.__name__}: {exc}")
        return 1


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    run()
