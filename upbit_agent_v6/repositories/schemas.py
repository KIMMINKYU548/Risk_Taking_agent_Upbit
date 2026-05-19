from __future__ import annotations

from pydantic import BaseModel, Field


class MarketInfo(BaseModel):
    market: str
    korean_name: str | None = None
    english_name: str | None = None

    model_config = {"extra": "allow"}


class TickerResponse(BaseModel):
    market: str
    acc_trade_price_24h: float = Field(default=0.0)
    signed_change_rate: float | None = None

    model_config = {"extra": "allow"}


class MinuteCandle(BaseModel):
    market: str | None = None
    candle_acc_trade_volume: float = Field(default=0.0)
    trade_price: float | None = None
    # [2026-04-17] 시동 시 3시간 백필을 위한 OHLC + ts 필드 노출
    high_price: float | None = None
    low_price: float | None = None
    opening_price: float | None = None
    timestamp: int | None = None  # candle 종료 기준 unix ms

    model_config = {"extra": "allow"}


class TradeTickResponse(BaseModel):
    market: str | None = None
    trade_price: float = Field(default=0.0)
    trade_volume: float = Field(default=0.0)
    ask_bid: str | None = None
    timestamp: int | None = None
    trade_timestamp: int | None = None

    model_config = {"extra": "allow"}


class OrderResponse(BaseModel):
    uuid: str
    state: str
    side: str | None = None
    ord_type: str | None = None
    price: str | None = None
    volume: str | None = None
    remaining_volume: str | None = None
    executed_volume: str | None = None
    market: str | None = None
    created_at: str | None = None

    model_config = {"extra": "allow"}


class AccountBalance(BaseModel):
    currency: str
    balance: str
    locked: str | None = None
    avg_buy_price: str | None = None
    avg_buy_price_modified: bool | None = None
    unit_currency: str | None = None

    model_config = {"extra": "allow"}

