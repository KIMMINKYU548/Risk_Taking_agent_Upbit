from __future__ import annotations

import asyncio
import json
import time
from typing import Iterable, Optional

import websockets

from upbit_agent_v6.models import Orderbook, Ticker, TradeTick


class UpbitStreamer:
    def __init__(
        self,
        ws_url: str,
        ticker_queue: asyncio.Queue[Ticker],
        orderbook_queue: asyncio.Queue[Orderbook],
        trade_queue: asyncio.Queue[TradeTick],
        reconnect_backoff_sec: float = 1.0,
        stale_timeout_sec: float = 3.0,
    ) -> None:
        self._ws_url = ws_url
        self._ticker_queue = ticker_queue
        self._orderbook_queue = orderbook_queue
        self._trade_queue = trade_queue
        self._reconnect_backoff_sec = reconnect_backoff_sec
        self._stale_timeout_sec = stale_timeout_sec
        self._markets: list[str] = []
        self._stop_event = asyncio.Event()
        self._last_message_ts: Optional[float] = None
        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._ws_lock = asyncio.Lock()

    def stop(self) -> None:
        self._stop_event.set()

    async def update_markets(self, markets: Iterable[str]) -> None:
        self._markets = list(markets)
        async with self._ws_lock:
            if self._ws:
                try:
                    await self._send_subscribe(self._ws)
                except websockets.exceptions.ConnectionClosed:
                    # Socket was closed between state check and send.
                    # Let run() recreate the connection on next loop.
                    self._ws = None

    async def reconnect(self) -> None:
        async with self._ws_lock:
            if self._ws:
                try:
                    await self._ws.close()
                except websockets.exceptions.ConnectionClosed:
                    self._ws = None

    def last_message_ts(self) -> Optional[float]:
        return self._last_message_ts

    async def _send_subscribe(self, ws: websockets.WebSocketClientProtocol) -> None:
        if not self._markets:
            return
        payload = [
            {"ticket": "upbit-agent"},
            {"type": "ticker", "codes": self._markets},
            {"type": "orderbook", "codes": self._markets},
            {"type": "trade", "codes": self._markets, "is_only_realtime": True},
        ]
        await ws.send(json.dumps(payload))

    async def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(
                    self._ws_url, ping_interval=20, ping_timeout=10
                ) as ws:
                    async with self._ws_lock:
                        self._ws = ws
                    print("[UpbitStreamer] connected", flush=True)
                    await self._send_subscribe(ws)
                    if self._markets:
                        print(
                            "[UpbitStreamer] subscribed {} markets".format(
                                len(self._markets)
                            ),
                            flush=True,
                        )
                    while not self._stop_event.is_set():
                        try:
                            message = await asyncio.wait_for(
                                ws.recv(), timeout=self._stale_timeout_sec
                            )
                        except asyncio.TimeoutError:
                            print("[UpbitStreamer] stale timeout, reconnecting", flush=True)
                            break
                        self._last_message_ts = time.time()
                        await self._handle_message(message)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(self._reconnect_backoff_sec)
            finally:
                async with self._ws_lock:
                    self._ws = None

    async def _handle_message(self, message: bytes | str) -> None:
        if isinstance(message, str):
            message = message.encode()
        try:
            data = json.loads(message)
        except Exception:
            return
        msg_type = data.get("type")
        # Upbit websocket payload uses "code" (e.g., KRW-BTC), while internal models use "market".
        if "market" not in data and "code" in data:
            data["market"] = data["code"]
        if msg_type == "ticker":
            try:
                ticker = Ticker.model_validate(data)
            except Exception:
                return
            await self._ticker_queue.put(ticker)
        elif msg_type == "orderbook":
            try:
                orderbook = Orderbook.model_validate(data)
            except Exception:
                return
            await self._orderbook_queue.put(orderbook)
        elif msg_type == "trade":
            try:
                trade = TradeTick.model_validate(data)
            except Exception:
                return
            await self._trade_queue.put(trade)

