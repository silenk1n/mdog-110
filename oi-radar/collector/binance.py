from __future__ import annotations
import httpx, logging, asyncio, json, os, time
from datetime import datetime, timezone

log = logging.getLogger("collector.binance")

TRAFFIC_FILE = "/tmp/oi-radar-traffic.json"
TRADFI_TAGS = {"TRADFI", "TRADEFI"}


def _load_traffic() -> dict:
    try:
        with open(TRAFFIC_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"total_bytes": 0, "requests": 0, "started_at": time.time()}


def _save_traffic(data: dict):
    try:
        with open(TRAFFIC_FILE, "w") as f:
            json.dump(data, f)
    except OSError:
        pass


class BinanceClient:
    def __init__(self, base_url: str, timeout: float = 8.0):
        self._base = base_url
        self._client = httpx.AsyncClient(timeout=timeout)
        self._traffic = _load_traffic()

    async def close(self):
        await self._client.aclose()

    @property
    def total_bytes(self) -> int:
        return self._traffic.get("total_bytes", 0)

    @property
    def request_count(self) -> int:
        return self._traffic.get("requests", 0)

    def _flush_traffic(self):
        _save_traffic(self._traffic)

    async def get_exchange_info(self) -> list[str]:
        r = await self._request("/fapi/v1/exchangeInfo")
        if not r:
            raise RuntimeError("Failed to fetch exchange info from Binance")
        return [s['symbol'] for s in r['symbols']
                if _is_crypto_usdt_perp(s)]

    async def get_kline(self, symbol: str, expected_close_ts: int,
                        retry_delay: float = 5.0, max_retries: int = 2) -> dict | None:
        expected_open_ts = expected_close_ts - 5 * 60 * 1000
        expected_bar_close_ts = expected_close_ts - 1
        for attempt in range(max_retries + 1):
            r = await self._request("/fapi/v1/klines",
                                    params={
                                        "symbol": symbol,
                                        "interval": "5m",
                                        "endTime": expected_bar_close_ts,
                                        "limit": 2,
                                    })
            if not r:
                return None
            bar = next((b for b in reversed(r) if b[0] == expected_open_ts), None)
            if bar and bar[6] == expected_bar_close_ts:
                return {
                    'symbol': symbol,
                    'ts': datetime.fromtimestamp(bar[0] / 1000, tz=timezone.utc),
                    'open': bar[1], 'high': bar[2], 'low': bar[3], 'close': bar[4],
                    'volume': bar[5], 'quote_volume': bar[7],
                    'taker_buy_volume': bar[9], 'taker_buy_quote': bar[10],
                    'trade_count': bar[8],
                }
            if attempt < max_retries:
                log.info(f"{symbol} bar not ready, retry in {retry_delay}s")
                await asyncio.sleep(retry_delay)
        log.warning(f"{symbol} bar still not ready after retries")
        return None

    async def get_oi(self, symbol: str) -> dict | None:
        r = await self._request("/fapi/v1/openInterest", params={"symbol": symbol})
        if not r:
            return None
        return {'oi_coin': float(r['openInterest'])}

    async def get_premium_index(self, symbol: str) -> dict | None:
        r = await self._request("/fapi/v1/premiumIndex", params={"symbol": symbol})
        if not r:
            return None
        return {
            'funding_rate': float(r['lastFundingRate']),
            'next_funding_time': datetime.fromtimestamp(r['nextFundingTime'] / 1000, tz=timezone.utc),
            'mark_price': float(r['markPrice']),
            'index_price': float(r['indexPrice']),
        }

    async def get_depth(self, symbol: str, limit: int = 50) -> dict | None:
        r = await self._request("/fapi/v1/depth",
                                params={"symbol": symbol, "limit": limit})
        if not r:
            return None
        return {'bids': r['bids'], 'asks': r['asks']}

    async def get_klines_history(self, symbol: str, interval: str,
                                 start_ms: int, end_ms: int) -> list[dict]:
        all_bars = []
        cursor = start_ms
        while cursor < end_ms:
            r = await self._request("/fapi/v1/klines", params={
                "symbol": symbol, "interval": interval,
                "startTime": cursor, "limit": 1000
            })
            if not r:
                break
            for bar in r:
                all_bars.append({
                    'symbol': symbol,
                    'ts': datetime.fromtimestamp(bar[0] / 1000, tz=timezone.utc),
                    'open': bar[1], 'high': bar[2], 'low': bar[3], 'close': bar[4],
                    'volume': bar[5], 'quote_volume': bar[7],
                    'taker_buy_volume': bar[9], 'taker_buy_quote': bar[10],
                    'trade_count': bar[8],
                })
            cursor = r[-1][6] + 1
            if len(r) < 1000:
                break
        return all_bars

    async def get_oi_history(self, symbol: str, period: str,
                             start_ms: int, end_ms: int) -> list[dict]:
        out = []
        cursor = start_ms
        step_ms = 5 * 60 * 1000
        while cursor < end_ms:
            r = await self._request("/futures/data/openInterestHist", params={
                "symbol": symbol, "period": period, "startTime": cursor,
                "endTime": end_ms - 1, "limit": 500,
            })
            if not r:
                break
            for row in r:
                out.append({
                    "symbol": symbol,
                    "ts": datetime.fromtimestamp(row["timestamp"] / 1000, tz=timezone.utc),
                    "oi_coin": float(row["sumOpenInterest"]),
                    "oi_value": float(row["sumOpenInterestValue"]),
                })
            cursor = int(r[-1]["timestamp"]) + step_ms
            if len(r) < 500:
                break
        return out

    async def get_funding_history(self, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
        out = []
        cursor = start_ms
        while cursor < end_ms:
            r = await self._request("/fapi/v1/fundingRate", params={
                "symbol": symbol, "startTime": cursor,
                "endTime": end_ms - 1, "limit": 1000,
            })
            if not r:
                break
            for row in r:
                funding_time = int(row["fundingTime"])
                out.append({
                    "ts": datetime.fromtimestamp(funding_time / 1000, tz=timezone.utc),
                    "funding_rate": float(row["fundingRate"]),
                })
            cursor = int(r[-1]["fundingTime"]) + 1
            if len(r) < 1000:
                break
        return out

    async def _request(self, path: str, params: dict | None = None):
        delays = [5, 15, 45]
        for i in range(len(delays) + 1):
            try:
                r = await self._client.get(self._base + path, params=params)
                self._traffic["total_bytes"] = self._traffic.get("total_bytes", 0) + len(r.content)
                self._traffic["requests"] = self._traffic.get("requests", 0) + 1
                if r.status_code == 429 or r.status_code == 418:
                    raise RateLimitError(f"HTTP {r.status_code}")
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPStatusError, httpx.RequestError) as e:
                if i < len(delays):
                    log.warning(f"Request failed: {e}, retry in {delays[i]}s")
                    await asyncio.sleep(delays[i])
                else:
                    log.error(f"Request failed after retries: {e}")
                    return None


class RateLimitError(Exception):
    pass


def _is_crypto_usdt_perp(symbol_info: dict) -> bool:
    if symbol_info.get('quoteAsset') != 'USDT':
        return False
    if symbol_info.get('status') != 'TRADING':
        return False
    contract_type = str(symbol_info.get('contractType') or '').upper()
    if contract_type != 'PERPETUAL':
        return False
    if _has_tradfi_tag(symbol_info):
        return False
    return True


def _has_tradfi_tag(symbol_info: dict) -> bool:
    contract_type = str(symbol_info.get('contractType') or '').upper()
    if any(tag in contract_type for tag in TRADFI_TAGS):
        return True
    values = []
    for key in ('underlyingType', 'underlyingSubType'):
        value = symbol_info.get(key)
        if isinstance(value, list):
            values.extend(value)
        elif value is not None:
            values.append(value)
    normalized = {str(v).replace('_', '').replace('-', '').upper() for v in values}
    return bool(normalized & TRADFI_TAGS)
