from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from typing import DefaultDict, Iterable

from upbit_agent_v6.models import MarketState, Orderbook, Ticker, TradeTick
from upbit_agent_v6.repositories.upbit_rest import UpbitRestRepository


class MarketDataService:
    def __init__(
        self,
        rest_repo: UpbitRestRepository,
        ticker_queue: asyncio.Queue[Ticker],
        orderbook_queue: asyncio.Queue[Orderbook],
        trade_queue: asyncio.Queue[TradeTick],
        rvi_window: int,
        data_gap_sec: float = 5.0,
    ) -> None:
        self._rest_repo = rest_repo
        self._ticker_queue = ticker_queue
        self._orderbook_queue = orderbook_queue
        self._trade_queue = trade_queue
        self._rvi_window = rvi_window
        self._data_gap_sec = data_gap_sec
        self._states: DefaultDict[str, MarketState] = defaultdict(MarketState)
        self._stop_event = asyncio.Event()
        self._ticker_count = 0
        self._orderbook_count = 0
        self._trade_count = 0

    def stop(self) -> None:
        self._stop_event.set()

    def get_state(self, market: str) -> MarketState:
        return self._states[market]

    def counts(self) -> tuple[int, int, int]:
        return self._ticker_count, self._orderbook_count, self._trade_count

    async def run_ticker_consumer(self) -> None:
        while not self._stop_event.is_set():
            ticker = await self._ticker_queue.get()
            self._ticker_count += 1
            if self._ticker_count == 1:
                print("[UpbitAgent] ticker stream active", flush=True)
            state = self._states[ticker.market]
            now_ts = time.time()
            if state.last_ticker_ts and now_ts - state.last_ticker_ts > self._data_gap_sec:
                state.price_ticks.clear()
            state.last_ticker_ts = now_ts
            state.price_ticks.append((now_ts, ticker.trade_price))

    async def run_orderbook_consumer(self) -> None:
        while not self._stop_event.is_set():
            orderbook = await self._orderbook_queue.get()
            self._orderbook_count += 1
            if self._orderbook_count == 1:
                print("[UpbitAgent] orderbook stream active", flush=True)
            state = self._states[orderbook.market]
            state.last_orderbook_ts = time.time()
            state.orderbook = orderbook

    async def run_trade_consumer(self) -> None:
        while not self._stop_event.is_set():
            trade = await self._trade_queue.get()
            self._trade_count += 1
            if self._trade_count == 1:
                print("[UpbitAgent] trade stream active", flush=True)
            state = self._states[trade.market]
            now_ts = time.time()
            state.last_trade_ts = now_ts
            state.recent_trades.append((now_ts, trade.ask_bid, trade.trade_volume))

            # 현재 분봉(60초 경계) 내 누적 거래량 실시간 추적
            # Unix timestamp를 60으로 나눈 몫 × 60 = 현재 분봉 시작 시각
            current_minute_start = float(int(now_ts // 60) * 60)
            if state.intra_minute_start_ts != current_minute_start:
                # 새 분봉으로 전환: 누적값 초기화
                state.intra_minute_start_ts = current_minute_start
                state.intra_minute_vol = trade.trade_volume
            else:
                state.intra_minute_vol += trade.trade_volume

    async def refresh_minute_volumes(
        self, markets: Iterable[str], interval_sec: float = 60.0
    ) -> None:
        while not self._stop_event.is_set():
            for market in markets:
                candles = await self._rest_repo.get_minute_candles(market, unit=1, count=1)
                if not candles:
                    continue
                volume = float(candles[0].candle_acc_trade_volume)
                state = self._states[market]
                state.minute_volumes.append(volume)
            await asyncio.sleep(interval_sec)

