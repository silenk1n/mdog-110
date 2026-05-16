from __future__ import annotations


class PoolFilter:
    """两段筛选：全量 528 币轻量拉取 → 符合条件进池子 → 池子币才拉完整数据。

    入口条件（满足任一即入池）:
      - 5 分钟成交额 > min_quote_volume
      - |5 分钟涨跌| > min_price_chg_pct
      - OI 相对上一根 bar 变化 > min_oi_chg_pct

    退出条件（入池后至少保持 min_bars_in_pool 根 bar 才允许退出）:
      - 连续 exit_quiet_bars 根 bar 无触发条件
    """

    def __init__(self, min_quote_volume: float = 50000.0,
                 min_price_chg_pct: float = 0.5,
                 min_oi_chg_pct: float = 2.0,
                 min_bars_in_pool: int = 24,
                 exit_quiet_bars: int = 6):
        self._min_qv = min_quote_volume
        self._min_price = min_price_chg_pct
        self._min_oi = min_oi_chg_pct
        self._min_bars = min_bars_in_pool
        self._quiet = exit_quiet_bars

        # per-symbol state
        self._pool: set[str] = set()
        self._bars_in: dict[str, int] = {}
        self._quiet_bars: dict[str, int] = {}
        self._prev_oi: dict[str, float] = {}
        self._prev_close: dict[str, float] = {}

    @property
    def pool(self) -> set[str]:
        return self._pool

    def update(self, symbol: str, quote_volume: float, close: float,
               oi_value: float) -> bool:
        """处理一根新 bar，返回该 symbol 当前是否在池中。"""
        prev_close = self._prev_close.get(symbol, close)
        prev_oi = self._prev_oi.get(symbol, oi_value)

        price_chg = abs(close / prev_close - 1) * 100 if prev_close > 0 else 0
        oi_chg = abs(oi_value / prev_oi - 1) * 100 if prev_oi > 0 else 0

        triggered = (
            quote_volume > self._min_qv or
            price_chg > self._min_price or
            oi_chg > self._min_oi
        )

        self._prev_close[symbol] = close
        self._prev_oi[symbol] = oi_value

        if symbol in self._pool:
            self._bars_in[symbol] = self._bars_in.get(symbol, 0) + 1
            if triggered:
                self._quiet_bars[symbol] = 0
            else:
                self._quiet_bars[symbol] = self._quiet_bars.get(symbol, 0) + 1
                if (self._bars_in[symbol] >= self._min_bars and
                        self._quiet_bars[symbol] >= self._quiet):
                    self._pool.discard(symbol)
                    self._bars_in.pop(symbol, None)
                    self._quiet_bars.pop(symbol, None)
                    return False
            return True
        elif triggered:
            self._pool.add(symbol)
            self._bars_in[symbol] = 1
            self._quiet_bars[symbol] = 0
            return True
        return False
