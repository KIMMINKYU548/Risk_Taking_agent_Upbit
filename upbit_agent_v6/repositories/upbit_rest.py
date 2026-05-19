from __future__ import annotations

import asyncio
import hashlib
import random
import uuid
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
import jwt

from upbit_agent_v6.core.rate_limiter import TokenBucket
from upbit_agent_v6.repositories.errors import UpbitApiError
from upbit_agent_v6.repositories.schemas import (
    AccountBalance,
    MarketInfo,
    MinuteCandle,
    OrderResponse,
    TickerResponse,
    TradeTickResponse,
)


class UpbitRestRepository:
    def __init__(
        self,
        base_url: str,
        access_key: str,
        secret_key: str,
        rate_limiter: TokenBucket,
        session: aiohttp.ClientSession,
        max_retries: int = 2,
        retry_backoff_sec: float = 0.25,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._access_key = access_key
        self._secret_key = secret_key
        self._rate_limiter = rate_limiter
        self._session = session
        self._max_retries = max_retries
        self._retry_backoff_sec = retry_backoff_sec

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        auth: bool = False,
    ) -> Any:
        url = f"{self._base_url}{path}"
        headers = {}
        if auth:
            headers.update(self._build_auth_headers(params))
        for attempt in range(self._max_retries + 1):
            await self._rate_limiter.acquire()
            try:
                async with self._session.request(
                    method, url, params=params, headers=headers
                ) as r:
                    remaining = r.headers.get("remaining-req")
                    if r.status >= 400:
                        payload = await self._safe_json(r)
                        error_name = None
                        message = r.reason
                        if isinstance(payload, dict) and "error" in payload:
                            error = payload.get("error") or {}
                            error_name = error.get("name")
                            message = error.get("message", message)
                        raise UpbitApiError(
                            status_code=r.status,
                            message=message,
                            error_name=error_name,
                            remaining_req=remaining,
                        )
                    return await self._safe_json(r)
            except UpbitApiError as exc:
                if exc.status_code in {429, 500, 502, 503, 504} and attempt < self._max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError):
                if attempt < self._max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise

    def _build_auth_headers(self, params: Optional[dict[str, Any]]) -> dict[str, str]:
        payload: dict[str, Any] = {
            "access_key": self._access_key,
            "nonce": str(uuid.uuid4()),
        }
        if params:
            query = urlencode(params, doseq=True)
            m = hashlib.sha512()
            m.update(query.encode())
            payload["query_hash"] = m.hexdigest()
            payload["query_hash_alg"] = "SHA512"
        token = jwt.encode(payload, self._secret_key)
        return {"Authorization": f"Bearer {token}"}

    async def _sleep_backoff(self, attempt: int) -> None:
        jitter = random.uniform(0.0, 0.1)
        await asyncio.sleep(self._retry_backoff_sec * (2**attempt) + jitter)

    async def _safe_json(self, resp: aiohttp.ClientResponse) -> Any:
        try:
            return await resp.json()
        except aiohttp.ContentTypeError:
            text = await resp.text()
            return {"raw": text}

    async def get_markets(self) -> list[MarketInfo]:
        data = await self._request("GET", "/v1/market/all", params={"isDetails": "true"})
        return [MarketInfo.model_validate(item) for item in data]

    async def get_tickers(self, markets: list[str]) -> list[TickerResponse]:
        data = await self._request("GET", "/v1/ticker", params={"markets": ",".join(markets)})
        return [TickerResponse.model_validate(item) for item in data]

    async def get_orderbook(self, markets: list[str]) -> list[dict[str, Any]]:
        return await self._request("GET", "/v1/orderbook", params={"markets": ",".join(markets)})

    async def get_minute_candles(
        self, market: str, unit: int = 1, count: int = 200
    ) -> list[MinuteCandle]:
        data = await self._request(
            "GET", f"/v1/candles/minutes/{unit}", params={"market": market, "count": count}
        )
        return [MinuteCandle.model_validate(item) for item in data]

    async def get_trade_ticks(
        self, market: str, count: int = 200
    ) -> list[TradeTickResponse]:
        data = await self._request(
            "GET", "/v1/trades/ticks", params={"market": market, "count": count}
        )
        return [TradeTickResponse.model_validate(item) for item in data]

    async def get_accounts(self) -> list[AccountBalance]:
        data = await self._request("GET", "/v1/accounts", auth=True)
        return [AccountBalance.model_validate(item) for item in data]

    async def post_order(self, payload: dict[str, Any]) -> OrderResponse:
        data = await self._request("POST", "/v1/orders", params=payload, auth=True)
        return OrderResponse.model_validate(data)

    async def get_open_orders(self, market: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if market:
            params["market"] = market
        data = await self._request("GET", "/v1/orders/open", params=params, auth=True)
        if isinstance(data, list):
            return data
        return []

    async def delete_order(self, uuid_value: str) -> OrderResponse:
        data = await self._request(
            "DELETE", "/v1/order", params={"uuid": uuid_value}, auth=True
        )
        return OrderResponse.model_validate(data)

    async def get_order(self, uuid_value: str) -> OrderResponse:
        data = await self._request("GET", "/v1/order", params={"uuid": uuid_value}, auth=True)
        return OrderResponse.model_validate(data)

    async def get_closed_orders(
        self,
        market: str | None = None,
        start_time: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """체결 완료된 주문 목록 조회 (/v1/orders/closed).

        Args:
            market: 특정 마켓만 조회 (예: "KRW-BTC"). None이면 전체 마켓.
            start_time: 조회 시작 시각 (ISO8601, 예: "2026-04-20T00:00:00+09:00").
                        None이면 Upbit 기본값(최근 주문부터).
            limit: 최대 반환 건수 (최대 1000, 기본 100).

        Returns:
            체결 주문 dict 리스트. 각 항목 주요 필드:
              uuid, market, side (bid/ask), state, ord_type,
              executed_volume, executed_funds, paid_fee,
              avg_price, created_at, trades
        """
        params: dict[str, Any] = {"limit": limit, "order_by": "desc"}
        if market:
            params["market"] = market
        if start_time:
            params["start_time"] = start_time
        data = await self._request("GET", "/v1/orders/closed", params=params, auth=True)
        if isinstance(data, list):
            return data
        return []

