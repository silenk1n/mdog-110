from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class RawTick:
    symbol: str
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float
    taker_buy_volume: float
    taker_buy_quote: float
    trade_count: int
    oi_coin: float
    oi_value: float
    funding_rate: float
    mark_price: float
    index_price: float
    bids: list[list[float]]
    asks: list[list[float]]


@dataclass
class CleanTick:
    symbol: str
    ts: datetime
    close: float
    volume: float
    quote_volume: float
    cvd_delta: float
    vol_zscore_6h: float
    vol_zscore_12h: float
    vol_zscore_24h: float
    best_bid: float
    best_ask: float
    mid: float
    bid_depth_05: float
    ask_depth_05: float
    bid_depth_1: float
    ask_depth_1: float
    bid_depth_2: float
    ask_depth_2: float
    slippage_buy_100k: float
    slippage_sell_100k: float
    oi_value: float
    oi_change_5m_pct: float
    oi_change_15m_pct: float
    oi_change_1h_pct: float
    oi_build_phase: str
    oi_build_started_at: Optional[datetime]
    oi_build_vwap: float
    oi_depth_ratio_1: float
    funding_rate: float
    mark_price: float
    high: float
    low: float


@dataclass
class ScoreTick:
    symbol: str
    ts: datetime
    opportunity: float
    short_build_risk: float
    control_risk: float
    position_safety: float
    labels: list[str]
    explanation: str


@dataclass
class Signal:
    id: Optional[int] = None
    symbol: str = ""
    signal_type: str = ""
    status: str = "idle"
    first_seen_at: Optional[datetime] = None
    last_updated_at: Optional[datetime] = None
    entry_price: float = 0.0
    max_price_after: float = 0.0
    min_price_after: float = 0.0
    max_return_pct: float = 0.0
    min_return_pct: float = 0.0
    hit_outcome: Optional[str] = None
    trigger_reasons: dict = field(default_factory=dict)
    closed_at: Optional[datetime] = None


@dataclass
class SystemAlert:
    source: str
    level: str
    message: str
