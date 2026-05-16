from datetime import datetime, timezone

import pytest

from collector.binance import BinanceClient


@pytest.mark.asyncio
async def test_get_kline_selects_expected_closed_bar():
    client = BinanceClient("https://example.invalid")
    expected_close = 1777940700000
    calls = []

    async def fake_request(path, params=None):
        calls.append((path, params))
        return [
            [1777940100000, "1", "2", "0.9", "1.5", "10", 1777940399999, "15", 1, "4", "6", "0"],
            [1777940400000, "1.5", "1.6", "1.4", "1.55", "20", 1777940699999, "31", 2, "8", "12", "0"],
        ]

    client._request = fake_request
    try:
        row = await client.get_kline("XAIUSDT", expected_close)
    finally:
        await client.close()

    assert calls[0][1]["endTime"] == expected_close - 1
    assert row["ts"] == datetime.fromtimestamp(1777940400000 / 1000, tz=timezone.utc)
    assert row["close"] == "1.55"


@pytest.mark.asyncio
async def test_get_kline_rejects_current_open_bar():
    client = BinanceClient("https://example.invalid")

    async def fake_request(path, params=None):
        return [
            [1777940700000, "1", "2", "0.9", "1.5", "10", 1777940999999, "15", 1, "4", "6", "0"],
        ]

    client._request = fake_request
    try:
        row = await client.get_kline("XAIUSDT", 1777940700000, retry_delay=0, max_retries=0)
    finally:
        await client.close()

    assert row is None


@pytest.mark.asyncio
async def test_get_exchange_info_excludes_tradfi_symbols():
    client = BinanceClient("https://example.invalid")

    async def fake_request(path, params=None):
        assert path == "/fapi/v1/exchangeInfo"
        return {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "contractType": "PERPETUAL",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                    "underlyingSubType": ["PoW"],
                },
                {
                    "symbol": "XAUUSDT",
                    "contractType": "TRADEFI_PERPETUAL",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                    "underlyingSubType": ["TradFi"],
                },
                {
                    "symbol": "TSLAUSDT",
                    "contractType": "PERPETUAL",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                    "underlyingSubType": ["TradeFi"],
                },
            ]
        }

    client._request = fake_request
    try:
        symbols = await client.get_exchange_info()
    finally:
        await client.close()

    assert symbols == ["BTCUSDT"]
