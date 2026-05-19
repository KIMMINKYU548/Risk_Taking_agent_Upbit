from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Optional

from pydantic import BaseModel, Field


class Ticker(BaseModel):
    market: str = Field(min_length=4)
    trade_price: float = Field(gt=0)
    acc_trade_volume_24h: Optional[float] = Field(default=None, ge=0)
    acc_trade_price_24h: Optional[float] = Field(default=None, ge=0)
    timestamp: int = Field(gt=0)
    trade_timestamp: Optional[int] = Field(default=None, gt=0)

    model_config = {"extra": "allow"}


class OrderbookUnit(BaseModel):
    ask_price: float = Field(gt=0)
    bid_price: float = Field(gt=0)
    ask_size: float = Field(ge=0)
    bid_size: float = Field(ge=0)

    model_config = {"extra": "allow"}


class Orderbook(BaseModel):
    market: str = Field(min_length=4)
    timestamp: int = Field(gt=0)
    total_ask_size: float = Field(ge=0)
    total_bid_size: float = Field(ge=0)
    orderbook_units: list[OrderbookUnit] = Field(default_factory=list)

    model_config = {"extra": "allow"}


class TradeTick(BaseModel):
    market: str = Field(min_length=4)
    trade_price: float = Field(gt=0)
    trade_volume: float = Field(gt=0)
    ask_bid: str = Field(min_length=3)
    timestamp: int = Field(gt=0)
    trade_timestamp: Optional[int] = Field(default=None, gt=0)

    model_config = {"extra": "allow"}


@dataclass
class MarketState:
    # maxlen=12000: 3시간 lookback 지원 (lookback_sec=10800 기준, 기존 8000=2시간)
    price_ticks: Deque[tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=12000)
    )
    minute_volumes: Deque[float] = field(
        default_factory=lambda: deque(maxlen=1440)
    )
    recent_trades: Deque[tuple[float, str, float]] = field(
        default_factory=lambda: deque(maxlen=500)
    )
    orderbook: Optional[Orderbook] = None
    last_ticker_ts: Optional[float] = None
    last_orderbook_ts: Optional[float] = None
    last_trade_ts: Optional[float] = None
    # 현재 분봉(60초 경계) 내 실시간 누적 거래량 추적
    intra_minute_vol: float = 0.0          # 현재 분봉 시작부터 누적 거래량
    intra_minute_start_ts: float = 0.0     # 현재 분봉 시작 unix timestamp (floor to 60s)
    # (ts, rvi, pa) 스냅샷 — MTF 바닥 감지용 (5분/10분/30분 RVI 회복 비교)
    rvi_snapshots: Deque[tuple[float, float, float]] = field(
        default_factory=lambda: deque(maxlen=3600)
    )

