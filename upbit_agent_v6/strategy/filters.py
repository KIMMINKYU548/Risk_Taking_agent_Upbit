from __future__ import annotations

from typing import Optional

from upbit_agent_v6.models import MarketState


def _pct_change_over_window(
    state: MarketState, window_sec: int
) -> Optional[float]:
    if len(state.price_ticks) < 2:
        return None
    now_ts, now_price = state.price_ticks[-1]
    target_ts = now_ts - window_sec
    past = None
    for ts, price in reversed(state.price_ticks):
        if ts <= target_ts:
            past = price
            break
    if past is None or past <= 0:
        return None
    return (now_price - past) / past


class RiskFilters:
    def __init__(
        self,
        btc_drop_block_pct_1m: float,
        btc_kill_pct_1m: float,
        btc_trend_block_pct_5m: float = 0.0,   # 0.0이면 비활성, 음수로 설정 (예 -0.015)
        btc_trend_block_pct_15m: float = 0.0,  # 0.0이면 비활성, 음수로 설정 (예 -0.025)
    ) -> None:
        self._btc_drop_block_pct_1m = btc_drop_block_pct_1m
        self._btc_kill_pct_1m = btc_kill_pct_1m
        self._btc_trend_block_pct_5m = btc_trend_block_pct_5m
        self._btc_trend_block_pct_15m = btc_trend_block_pct_15m

    def btc_block_entry(self, btc_state: MarketState) -> bool:
        pct = _pct_change_over_window(btc_state, window_sec=60)
        if pct is None:
            return False
        return pct <= self._btc_drop_block_pct_1m

    def btc_trend_block_entry(self, btc_state: MarketState) -> bool:
        """BTC 중기 하락 추세 시 진입 차단 (5분/15분 기준).
        값이 0.0이면 해당 창은 비활성. 음수 임계값과 비교.
        """
        if self._btc_trend_block_pct_5m < 0:
            pct = _pct_change_over_window(btc_state, window_sec=300)
            if pct is not None and pct <= self._btc_trend_block_pct_5m:
                return True
        if self._btc_trend_block_pct_15m < 0:
            pct = _pct_change_over_window(btc_state, window_sec=900)
            if pct is not None and pct <= self._btc_trend_block_pct_15m:
                return True
        return False

    def should_kill_switch(self, btc_state: MarketState) -> bool:
        pct = _pct_change_over_window(btc_state, window_sec=60)
        if pct is None:
            return False
        return pct <= self._btc_kill_pct_1m

