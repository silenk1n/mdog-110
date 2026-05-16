from __future__ import annotations
from datetime import datetime, timezone


class OiBuildTracker:
    def __init__(self, start_threshold_pct: float = 2.0,
                 release_threshold_pct: float = 10.0, min_bars: int = 3):
        self._start_thresh = start_threshold_pct
        self._release_thresh = release_threshold_pct
        self._min_bars = min_bars
        self.phase: str = 'idle'
        self.vwap: float = 0.0
        self.started_at: datetime | None = None
        self._oi_history: list[float] = []
        self._peak_oi: float = 0.0
        self._pre_build_oi: float = 0.0
        self._cum_pv: float = 0.0
        self._cum_v: float = 0.0
        self._released_bars: int = 0

    @property
    def cum_pv(self) -> float:
        return self._cum_pv

    @property
    def cum_v(self) -> float:
        return self._cum_v

    def restore_state(self, phase: str, started_at, vwap: float,
                      released_bars: int = 0,
                      cum_pv: float | None = None,
                      cum_v: float | None = None,
                      fallback_cum_v: float | None = None):
        self.phase = phase
        self.started_at = started_at
        self._released_bars = released_bars
        if phase == 'active' and cum_pv is not None and cum_v is not None and cum_v > 0:
            self._cum_pv = float(cum_pv)
            self._cum_v = float(cum_v)
            self.vwap = self._cum_pv / self._cum_v
        elif phase == 'active' and vwap > 0:
            anchor_v = float(fallback_cum_v or self._cum_v or 1.0)
            self._cum_pv = float(vwap) * anchor_v
            self._cum_v = anchor_v
            self.vwap = vwap
        else:
            self.vwap = vwap

    def update(self, oi_value: float, close: float, quote_volume: float):
        self._oi_history.append(oi_value)
        max_hist = self._min_bars + 10
        if len(self._oi_history) > max_hist:
            del self._oi_history[:-max_hist]
        if self.phase == 'idle':
            self._check_start(oi_value, close, quote_volume)
        elif self.phase == 'active':
            self._peak_oi = max(self._peak_oi, oi_value)
            self._cum_pv += close * quote_volume
            self._cum_v += quote_volume
            self.vwap = self._cum_pv / self._cum_v if self._cum_v > 0 else 0.0
            drop_pct = (self._peak_oi - oi_value) / self._peak_oi * 100 if self._peak_oi > 0 else 0
            if drop_pct >= self._release_thresh:
                self.phase = 'released'
                self._released_bars = 0
            elif len(self._oi_history) >= self._min_bars:
                recent = self._oi_history[-self._min_bars:]
                if all(recent[i] >= recent[i+1] for i in range(len(recent)-1)):
                    self.phase = 'released'
                    self._released_bars = 0
        elif self.phase == 'released':
            self._released_bars += 1
            near_pre = abs(oi_value - self._pre_build_oi) / self._pre_build_oi * 100 if self._pre_build_oi > 0 else 999
            if near_pre <= 5.0 or self._released_bars > 12:
                self._reset()

    def _check_start(self, oi_value: float, close: float = 0.0, quote_volume: float = 0.0):
        if len(self._oi_history) < self._min_bars + 1:
            return
        base = self._oi_history[-(self._min_bars + 1)]
        if base <= 0:
            return
        growth = (oi_value - base) / base * 100
        if growth >= self._start_thresh:
            self.phase = 'active'
            self._pre_build_oi = base
            self._peak_oi = oi_value
            self.started_at = datetime.now(timezone.utc)
            self._cum_pv = close * quote_volume
            self._cum_v = quote_volume
            self.vwap = self._cum_pv / self._cum_v if self._cum_v > 0 else 0.0

    def _reset(self):
        self.phase = 'idle'
        self.vwap = 0.0
        self.started_at = None
        self._peak_oi = 0.0
        self._pre_build_oi = 0.0
        self._cum_pv = 0.0
        self._cum_v = 0.0
        self._released_bars = 0
        self._oi_history.clear()
