from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Optional, Union

from upbit_agent_v6.repositories.upbit_rest import UpbitRestRepository
from upbit_agent_v6.repositories.errors import UpbitApiError
from upbit_agent_v6.repositories.schemas import OrderResponse
from upbit_agent_v6.services.metrics import MetricsTracker
from upbit_agent_v6.services.prometheus_exporter import PrometheusExporter


class OrderManager:
    def __init__(
        self,
        rest_repo: UpbitRestRepository,
        order_timeout_sec: float,
        fat_finger_max_notional_krw: float,
        fat_finger_max_qty: float,
        max_orders_per_minute: int,
        min_notional_krw: float,
        metrics: MetricsTracker,
        exporter: PrometheusExporter | None,
        dry_run: bool = True,
    ) -> None:
        self._rest_repo = rest_repo
        self._order_timeout_sec = order_timeout_sec
        self._fat_finger_max_notional_krw = fat_finger_max_notional_krw
        self._fat_finger_max_qty = fat_finger_max_qty
        self._max_orders_per_minute = max_orders_per_minute
        self._min_notional_krw = min_notional_krw
        self._metrics = metrics
        self._exporter = exporter
        self._dry_run = dry_run
        self._order_timestamps: deque[float] = deque(maxlen=1000)
        self._last_reject_reason: str | None = None

    @staticmethod
    def _extract_uuid(order: Union[OrderResponse, dict]) -> str | None:
        if isinstance(order, OrderResponse):
            return order.uuid
        return order.get("uuid")

    @staticmethod
    def _format_price(price: float) -> str:
        # Preserve decimal precision across KRW tick tiers.
        text = f"{price:.8f}".rstrip("0").rstrip(".")
        return text if text else "0"

    def consume_last_reject_reason(self) -> str | None:
        reason = self._last_reject_reason
        self._last_reject_reason = None
        return reason

    def _rate_guard(self) -> bool:
        now = time.time()
        while self._order_timestamps and now - self._order_timestamps[0] > 60:
            self._order_timestamps.popleft()
        return len(self._order_timestamps) < self._max_orders_per_minute

    def _fat_finger_guard(self, price: float, qty: float) -> bool:
        if qty <= 0 or price <= 0:
            return False
        notional = price * qty
        if notional < self._min_notional_krw:
            return False
        if notional > self._fat_finger_max_notional_krw:
            return False
        if qty > self._fat_finger_max_qty:
            return False
        return True

    async def place_order(
        self, market: str, side: str, price: float, qty: float
    ) -> Optional[Union[OrderResponse, dict]]:
        self._last_reject_reason = None
        if not self._rate_guard():
            self._last_reject_reason = "rate_guard_block"
            return None
        if not self._fat_finger_guard(price, qty):
            self._last_reject_reason = "fat_finger_block"
            return None
        payload = {
            "market": market,
            "side": side,
            "volume": f"{qty:.8f}",
            "price": self._format_price(price),
            "ord_type": "limit",
        }
        self._order_timestamps.append(time.time())
        self._metrics.record_order()
        if self._exporter:
            self._exporter.record_order()
        if self._dry_run:
            return {"dry_run": True, "payload": payload}
        return await self._rest_repo.post_order(payload)

    async def place_market_buy(
        self, market: str, notional_krw: float
    ) -> Optional[Union[OrderResponse, dict]]:
        self._last_reject_reason = None
        if not self._rate_guard():
            self._last_reject_reason = "rate_guard_block"
            return None
        if notional_krw < self._min_notional_krw:
            self._last_reject_reason = "min_notional_block"
            return None
        if notional_krw > self._fat_finger_max_notional_krw:
            self._last_reject_reason = "fat_finger_block"
            return None

        payload = {
            "market": market,
            "side": "bid",
            "price": self._format_price(notional_krw),
            "ord_type": "price",
        }
        self._order_timestamps.append(time.time())
        self._metrics.record_order()
        if self._exporter:
            self._exporter.record_order()

        if self._dry_run:
            return {"dry_run": True, "payload": payload}
        return await self._rest_repo.post_order(payload)

    async def place_ioc_like(
        self, market: str, side: str, price: float, qty: float
    ) -> Optional[Union[OrderResponse, dict]]:
        self._last_reject_reason = None
        order = await self.place_order(market, side, price, qty)
        if not order or self._dry_run:
            return order
        uuid_value = self._extract_uuid(order)
        if not uuid_value:
            self._last_reject_reason = "order_uuid_missing"
            return order
        await asyncio.sleep(self._order_timeout_sec)
        try:
            status = await self._rest_repo.get_order(uuid_value)
        except UpbitApiError as err:
            self._last_reject_reason = (
                f"get_order_api_error:{err.error_name or err.status_code}"
            )
            return None
        except Exception as err:
            self._last_reject_reason = f"get_order_exception:{type(err).__name__}"
            return None
        if status.state == "wait":
            self._metrics.record_cancel()
            if self._exporter:
                self._exporter.record_cancel()
            try:
                await self._rest_repo.delete_order(uuid_value)
            except Exception:
                pass
            self._last_reject_reason = "ioc_wait_canceled"
            return None
        elif status.state == "done":
            self._metrics.record_fill()
            if self._exporter:
                self._exporter.record_fill()
            return status
        self._last_reject_reason = f"ioc_state_{status.state}"
        return None

    async def place_maker_first(
        self,
        market: str,
        side: str,
        maker_prices: list[float],
        fallback_price: float,
        qty: float,
        maker_timeout_sec: float,
        fallback_enabled: bool = True,
    ) -> Optional[Union[OrderResponse, dict]]:
        self._last_reject_reason = None
        if not maker_prices:
            self._last_reject_reason = "maker_prices_empty"
            return None

        for maker_price in maker_prices:
            maker_order = await self.place_order(market, side, maker_price, qty)
            if not maker_order or self._dry_run:
                return maker_order
            uuid_value = self._extract_uuid(maker_order)
            if not uuid_value:
                self._last_reject_reason = "maker_uuid_missing"
                return maker_order
            await asyncio.sleep(max(0.1, maker_timeout_sec))
            try:
                status = await self._rest_repo.get_order(uuid_value)
            except UpbitApiError:
                status = None
            except Exception:
                status = None
            if status and status.state == "done":
                self._metrics.record_fill()
                if self._exporter:
                    self._exporter.record_fill()
                return status
            self._metrics.record_cancel()
            if self._exporter:
                self._exporter.record_cancel()
            try:
                await self._rest_repo.delete_order(uuid_value)
            except Exception:
                pass
        if not fallback_enabled:
            self._last_reject_reason = "maker_not_filled_no_fallback"
            return None
        fallback = await self.place_ioc_like(market, side, fallback_price, qty)
        if fallback is None and self._last_reject_reason is None:
            self._last_reject_reason = "fallback_not_filled"
        return fallback
