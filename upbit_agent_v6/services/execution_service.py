from __future__ import annotations

import asyncio
import math
import time

from upbit_agent_v6.execution.order_manager import OrderManager
from upbit_agent_v6.execution.position import PositionManager
from upbit_agent_v6.models import MarketState
from upbit_agent_v6.repositories.errors import UpbitApiError
from upbit_agent_v6.repositories.schemas import OrderResponse
from upbit_agent_v6.services.risk_service import RiskService
from upbit_agent_v6.services.signal_service import Signal


class ExecutionService:
    def __init__(
        self,
        order_manager: OrderManager,
        position_manager: PositionManager,
        risk_service: RiskService,
        max_position_krw: float,
        max_slippage_pct: float,
        max_open_positions: int = 1,
        entry_order_mode: str = "ioc_like",
        maker_first_ttl_sec: float = 2.0,
        maker_first_requote_count: int = 1,
        maker_first_fallback_enabled: bool = True,
        maker_first_fallback_max_spread_pct: float = 0.0025,
        bid_fee_buffer_pct: float = 0.004,
        market_entry_cooldown_sec: float = 2.0,
        ioc_retry_count: int = 3,
        pullback_ioc_retry_count: int = 6,
        ioc_fail_block_count: int = 4,
        ioc_fail_block_sec: float = 45.0,
        max_entry_notional_krw: float | None = None,
        insufficient_funds_block_sec: float = 8.0,
        pullback_limit_offset_pct: float = 0.0,
        pullback_limit_timeout_sec: float = 15.0,
    ) -> None:
        self._order_manager = order_manager
        self._position_manager = position_manager
        self._risk_service = risk_service
        self._max_position_krw = max_position_krw
        self._max_slippage_pct = max_slippage_pct
        self._max_open_positions = max_open_positions
        self._entry_order_mode = entry_order_mode
        self._maker_first_ttl_sec = maker_first_ttl_sec
        self._maker_first_requote_count = max(0, maker_first_requote_count)
        self._maker_first_fallback_enabled = maker_first_fallback_enabled
        self._maker_first_fallback_max_spread_pct = maker_first_fallback_max_spread_pct
        self._bid_fee_buffer_pct = max(0.0, min(0.05, bid_fee_buffer_pct))
        self._market_entry_cooldown_sec = max(0.0, market_entry_cooldown_sec)
        self._ioc_retry_count = max(1, ioc_retry_count)
        self._pullback_ioc_retry_count = max(1, pullback_ioc_retry_count)
        self._ioc_fail_block_count = max(1, ioc_fail_block_count)
        self._ioc_fail_block_sec = max(0.0, ioc_fail_block_sec)
        self._max_entry_notional_krw = (
            max_entry_notional_krw if max_entry_notional_krw and max_entry_notional_krw > 0 else None
        )
        self._insufficient_funds_block_sec = max(0.0, insufficient_funds_block_sec)
        self._pullback_limit_offset_pct = max(0.0, pullback_limit_offset_pct)
        self._pullback_limit_timeout_sec = max(1.0, pullback_limit_timeout_sec)
        self._last_entry_attempt_ts: dict[str, float] = {}
        self._ioc_fail_streak: dict[str, int] = {}
        self._ioc_block_until_ts: dict[str, float] = {}
        self._insufficient_funds_block_until_ts: float = 0.0

    def update_max_position_krw(self, value: float) -> None:
        self._max_position_krw = max(0.0, value)

    def max_position_krw(self) -> float:
        return self._max_position_krw

    @staticmethod
    def _krw_tick_size(price: float) -> float:
        if price >= 2_000_000:
            return 1000.0
        if price >= 1_000_000:
            return 500.0
        if price >= 500_000:
            return 100.0
        if price >= 100_000:
            return 50.0
        if price >= 10_000:
            return 10.0
        if price >= 1_000:
            return 1.0
        if price >= 100:
            return 0.1
        if price >= 10:
            return 0.01
        return 0.001

    @staticmethod
    def _upbit_price_tick(price: float) -> float:
        """업비트 호가 단위 반환 (가격대별 최소 주문 단위)"""
        if price < 10:        return 0.01
        elif price < 100:     return 0.1
        elif price < 1000:    return 1.0
        elif price < 10000:   return 5.0
        elif price < 50000:   return 10.0
        elif price < 100000:  return 50.0
        elif price < 500000:  return 100.0
        elif price < 1000000: return 500.0
        else:                 return 1000.0

    @staticmethod
    def _round_limit_bid(price: float) -> float:
        """매수 지정가를 업비트 호가단위로 내림 처리 (최대 지불가격 보장)"""
        if price < 10:        tick = 0.01
        elif price < 100:     tick = 0.1
        elif price < 1000:    tick = 1.0
        elif price < 10000:   tick = 5.0
        elif price < 50000:   tick = 10.0
        elif price < 100000:  tick = 50.0
        elif price < 500000:  tick = 100.0
        elif price < 1000000: tick = 500.0
        else:                 tick = 1000.0
        return math.floor(price / tick) * tick

    def slippage_ok(self, last_price: float, orderbook) -> bool:
        if not orderbook or not orderbook.orderbook_units:
            return True
        best = orderbook.orderbook_units[0]
        if best.ask_price <= 0 or best.bid_price <= 0 or last_price <= 0:
            return False
        buy_slip = (last_price - best.bid_price) / best.bid_price
        sell_slip = (best.ask_price - last_price) / best.ask_price
        return buy_slip <= self._max_slippage_pct and sell_slip <= self._max_slippage_pct

    def _ioc_bid_price(self, last_price: float, orderbook) -> float:
        """Use a crossing price for IOC-like bids to reduce false non-fills."""
        price = last_price
        if (
            orderbook
            and getattr(orderbook, "orderbook_units", None)
            and orderbook.orderbook_units
        ):
            best_ask = float(orderbook.orderbook_units[0].ask_price or 0.0)
            if best_ask > 0:
                price = max(price, best_ask)
        tick = self._krw_tick_size(price)
        # Round up to the nearest tick so the order can cross immediately.
        return max(tick, math.ceil(price / tick) * tick)

    @staticmethod
    def _filled_qty(order: OrderResponse | dict, fallback_qty: float) -> float:
        if isinstance(order, OrderResponse):
            try:
                executed = float(order.executed_volume or 0.0)
                if executed > 0:
                    return executed
            except (TypeError, ValueError):
                pass
            return fallback_qty
        return fallback_qty

    def _ioc_attempts(self, entry_tag: str) -> int:
        if entry_tag == "pullback":
            return max(self._ioc_retry_count, self._pullback_ioc_retry_count)
        return self._ioc_retry_count

    def _mark_ioc_fail(self, market: str, now_ts: float) -> None:
        streak = self._ioc_fail_streak.get(market, 0) + 1
        self._ioc_fail_streak[market] = streak
        if streak >= self._ioc_fail_block_count and self._ioc_fail_block_sec > 0:
            self._ioc_block_until_ts[market] = now_ts + self._ioc_fail_block_sec
            self._ioc_fail_streak[market] = 0

    def _clear_ioc_fail(self, market: str) -> None:
        self._ioc_fail_streak.pop(market, None)
        self._ioc_block_until_ts.pop(market, None)

    async def on_signal(
        self,
        signal: Signal,
        last_price: float,
        btc_state: MarketState,
        orderbook,
        force_entry: bool = False,
        entry_tag: str = "breakout",
        order_budget_mult: float = 1.0,
    ) -> tuple[OrderResponse | dict | None, str]:
        if not self._risk_service.allow_entry(btc_state):
            return None, "btc_block"
        if self._position_manager.get(signal.market):
            return None, "position_exists"
        if len(self._position_manager.all_positions()) >= self._max_open_positions:
            return None, "max_open_positions"
        if last_price <= 0:
            return None, "invalid_last_price"
        if not self.slippage_ok(last_price, orderbook):
            return None, "slippage_block"
        if not signal.zone.should_enter and not force_entry:
            return None, "zone_out"
        order_budget_krw = self._max_position_krw * (1.0 - self._bid_fee_buffer_pct)
        order_budget_krw *= max(0.05, min(1.0, float(order_budget_mult)))
        if self._max_entry_notional_krw is not None:
            # Keep order budget below fat-finger guard so valid signals are not dropped.
            order_budget_krw = min(order_budget_krw, self._max_entry_notional_krw)
        if order_budget_krw <= 0:
            return None, "invalid_order_budget"
        now_ts = time.time()
        if self._insufficient_funds_block_until_ts > now_ts:
            return None, "insufficient_funds_cooldown"
        if self._entry_order_mode != "market_buy":
            blocked_until = self._ioc_block_until_ts.get(signal.market, 0.0)
            if blocked_until > now_ts:
                return None, "ioc_fail_cooldown"
        if self._market_entry_cooldown_sec > 0:
            last_attempt = self._last_entry_attempt_ts.get(signal.market, 0.0)
            remain = self._market_entry_cooldown_sec - (now_ts - last_attempt)
            if remain > 0:
                return None, "entry_cooldown"
        self._last_entry_attempt_ts[signal.market] = now_ts
        qty = order_budget_krw / last_price

        # ── 지정가 진입 (pullback/breakout 공용, pullback_limit_offset_pct > 0) ──
        if entry_tag in ("pullback", "breakout") and self._pullback_limit_offset_pct > 0:
            limit_price = self._round_limit_bid(last_price * (1.0 - self._pullback_limit_offset_pct))
            if limit_price <= 0:
                return None, "pullback_limit_price_invalid"
            limit_qty = order_budget_krw / limit_price
            if limit_qty <= 0:
                return None, "pullback_limit_qty_zero"
            price_str = f"{limit_price:.8f}".rstrip("0").rstrip(".")
            vol_str = f"{limit_qty:.8f}"
            payload = {
                "market": signal.market,
                "side": "bid",
                "price": price_str,
                "volume": vol_str,
                "ord_type": "limit",
            }
            try:
                resp = await self._order_manager._rest_repo.post_order(payload)
                uuid = resp.uuid
                deadline = time.monotonic() + self._pullback_limit_timeout_sec
                filled = False
                last_info = None
                _poll_err = 0
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.5)
                    try:
                        last_info = await self._order_manager._rest_repo.get_order(uuid)
                        _poll_err = 0
                        state = getattr(last_info, "state", None) or ""
                        if state == "done":
                            filled = True
                            break
                        if state == "cancel":
                            break
                    except Exception:
                        _poll_err += 1
                        if _poll_err >= 3:
                            break
                        await asyncio.sleep(0.3)
                if filled:
                    executed_vol = 0.0
                    if last_info is not None:
                        try:
                            executed_vol = float(getattr(last_info, "executed_volume", None) or 0.0)
                        except (TypeError, ValueError):
                            pass
                    if executed_vol <= 0:
                        executed_vol = limit_qty
                    self._position_manager.open(signal.market, executed_vol, limit_price)
                    return resp, f"order_sent:{entry_tag}_limit"
                # [2026-04-02] 지정가 미체결 → 취소 후 시장가로 폴백
                # 취소 전 상태 재확인: 폴링 오류로 filled=False가 됐을 때 실제 체결 여부 검증
                if not filled and _poll_err >= 3:
                    try:
                        _recheck = await self._order_manager._rest_repo.get_order(uuid)
                        if getattr(_recheck, "state", None) == "done":
                            executed_vol = 0.0
                            try:
                                executed_vol = float(getattr(_recheck, "executed_volume", None) or 0.0)
                            except (TypeError, ValueError):
                                pass
                            if executed_vol <= 0:
                                executed_vol = limit_qty
                            self._position_manager.open(signal.market, executed_vol, limit_price)
                            return resp, f"order_sent:{entry_tag}_limit"
                    except Exception:
                        pass
                try:
                    await self._order_manager._rest_repo.delete_order(uuid)
                except Exception:
                    pass
                return None, f"{entry_tag}_limit_timeout"
            except UpbitApiError as err:
                if err.error_name == "insufficient_funds_bid" and self._insufficient_funds_block_sec > 0:
                    self._insufficient_funds_block_until_ts = time.time() + min(
                        self._insufficient_funds_block_sec, 2.0
                    )
                return None, f"api_error:{err.error_name or err.status_code}"
            except Exception as err:
                return None, f"pullback_limit_exception:{type(err).__name__}"
        # ── 기존 시장가 / IOC / maker_first 진입 ────────────────────────────

        try:
            if self._entry_order_mode == "market_buy":
                order = None
                last_insufficient_err: UpbitApiError | None = None
                # Account KRW can fluctuate by fees/locked balance; shrink and retry
                # to avoid repeated insufficient_funds failures.
                for shrink in (1.0, 0.985, 0.97):
                    try:
                        order = await self._order_manager.place_market_buy(
                            market=signal.market,
                            notional_krw=order_budget_krw * shrink,
                        )
                    except UpbitApiError as err:
                        if err.error_name == "insufficient_funds_bid":
                            last_insufficient_err = err
                            continue
                        raise
                    if order is not None:
                        break
                if order is None and last_insufficient_err is not None:
                    raise last_insufficient_err
            elif (
                self._entry_order_mode == "maker_first"
                and orderbook
                and getattr(orderbook, "orderbook_units", None)
                and orderbook.orderbook_units
                and orderbook.orderbook_units[0].bid_price > 0
            ):
                best = orderbook.orderbook_units[0]
                best_bid = float(best.bid_price)
                best_ask = float(best.ask_price) if best.ask_price and best.ask_price > 0 else best_bid
                tick = self._krw_tick_size(best_bid)
                maker_prices: list[float] = []
                for step in range(self._maker_first_requote_count + 1):
                    candidate = best_bid + (tick * step)
                    ceiling = max(tick, best_ask - tick)
                    maker_prices.append(min(candidate, ceiling))
                # Preserve order and drop duplicates.
                uniq: list[float] = []
                seen = set()
                for p in maker_prices:
                    key = round(p, 8)
                    if key in seen:
                        continue
                    seen.add(key)
                    uniq.append(p)
                maker_prices = uniq
                fallback_price = self._ioc_bid_price(float(last_price), orderbook)
                spread_pct = (
                    (best.ask_price - best.bid_price) / ((best.ask_price + best.bid_price) / 2.0)
                    if best.ask_price > 0 and best.bid_price > 0
                    else 0.0
                )
                fallback_enabled = (
                    self._maker_first_fallback_enabled
                    and spread_pct <= self._maker_first_fallback_max_spread_pct
                )
                order = await self._order_manager.place_maker_first(
                    market=signal.market,
                    side="bid",
                    maker_prices=maker_prices,
                    fallback_price=fallback_price,
                    qty=qty,
                    maker_timeout_sec=self._maker_first_ttl_sec,
                    fallback_enabled=fallback_enabled,
                )
            else:
                base_price = self._ioc_bid_price(last_price, orderbook)
                tick = self._krw_tick_size(base_price)
                order = None
                attempts = self._ioc_attempts(entry_tag)
                for step in range(attempts):
                    attempt_price = base_price + (tick * step)
                    attempt_qty = order_budget_krw / attempt_price
                    order = await self._order_manager.place_ioc_like(
                        market=signal.market,
                        side="bid",
                        price=attempt_price,
                        qty=attempt_qty,
                    )
                    if order is not None:
                        qty = attempt_qty
                        break
        except UpbitApiError as err:
            if err.error_name == "insufficient_funds_bid" and self._insufficient_funds_block_sec > 0:
                block_sec = self._insufficient_funds_block_sec
                if self._entry_order_mode == "market_buy":
                    block_sec = min(block_sec, 2.0)
                    self._max_position_krw = max(5_000.0, self._max_position_krw * 0.97)
                self._insufficient_funds_block_until_ts = time.time() + block_sec
            return None, f"api_error:{err.error_name or err.status_code}"
        except Exception as err:
            return None, f"order_exception:{type(err).__name__}"
        if order is None:
            if self._entry_order_mode != "market_buy":
                self._mark_ioc_fail(signal.market, now_ts)
            reject_reason = self._order_manager.consume_last_reject_reason()
            if reject_reason:
                return None, reject_reason
            return None, "market_buy_rejected" if self._entry_order_mode == "market_buy" else "ioc_not_filled"
        if isinstance(order, dict) and not order.get("dry_run"):
            return None, "invalid_order_payload"
        if isinstance(order, (OrderResponse, dict)):
            if self._entry_order_mode != "market_buy":
                self._clear_ioc_fail(signal.market)
            self._position_manager.open(signal.market, self._filled_qty(order, qty), last_price)
            return order, f"order_sent:{entry_tag}"
        return None, "unknown_order_type"

    async def on_price_update(self, market: str, last_price: float) -> None:
        action = self._position_manager.on_price(market, last_price)
        if action == "SELL":
            pos = self._position_manager.get(market)
            if not pos:
                return
            await self._order_manager.place_ioc_like(
                market=market, side="ask", price=last_price, qty=pos.qty
            )
            self._position_manager.close(market)

    async def liquidate_all(self, market_prices: dict[str, float]) -> None:
        for pos in self._position_manager.all_positions():
            price = market_prices.get(pos.market)
            if not price or price <= 0:
                continue
            await self._order_manager.place_ioc_like(
                market=pos.market, side="ask", price=price, qty=pos.qty
            )
            self._position_manager.close(pos.market)

