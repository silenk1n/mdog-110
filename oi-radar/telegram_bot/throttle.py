from __future__ import annotations
import time


class Throttle:
    def __init__(self, min_interval: float = 900, max_per_hour: int = 20):
        self._min_interval = min_interval
        self._max_per_hour = max_per_hour
        self._last_sent: dict[str, float] = {}
        self._hour_log: list[float] = []

    def should_send(self, symbol: str) -> bool:
        now = time.time()
        last = self._last_sent.get(symbol, 0)
        if now - last < self._min_interval:
            return False
        self._hour_log = [t for t in self._hour_log if now - t < 3600]
        if len(self._hour_log) >= self._max_per_hour:
            return False
        return True

    def record(self, symbol: str):
        now = time.time()
        self._last_sent[symbol] = now
        self._hour_log.append(now)

    def try_send(self, symbol: str) -> bool:
        if self.should_send(symbol):
            self.record(symbol)
            return True
        return False
