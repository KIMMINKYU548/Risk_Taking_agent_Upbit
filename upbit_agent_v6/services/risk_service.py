from __future__ import annotations

from upbit_agent_v6.models import MarketState
from upbit_agent_v6.strategy.filters import RiskFilters


class RiskService:
    def __init__(self, filters: RiskFilters) -> None:
        self._filters = filters
        self._kill_switch = False

    @property
    def kill_switch(self) -> bool:
        return self._kill_switch

    def update_btc(self, btc_state: MarketState) -> None:
        if self._filters.should_kill_switch(btc_state):
            self._kill_switch = True

    def allow_entry(self, btc_state: MarketState) -> bool:
        if self._kill_switch:
            return False
        if self._filters.btc_block_entry(btc_state):
            return False
        if self._filters.btc_trend_block_entry(btc_state):
            return False
        return True

    def is_trend_blocked(self, btc_state: MarketState) -> bool:
        """BTC 중기 추세 필터에 의해 차단 여부 반환 (로깅용)."""
        return self._filters.btc_trend_block_entry(btc_state)

