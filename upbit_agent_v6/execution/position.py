from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional


@dataclass
class Position:
    market: str
    qty: float
    entry_price: float
    peak_price: float
    trailing_active: bool = False


class PositionManager:
    def __init__(
        self,
        trailing_activate_pct: float = 0.03,
        trailing_stop_pct: float = 0.015,
        take_profit_pct: float = 0.015,
    ) -> None:
        self._positions: Dict[str, Position] = {}
        self._trailing_activate_pct = trailing_activate_pct
        self._trailing_stop_pct = trailing_stop_pct
        self._take_profit_pct = take_profit_pct

    def get(self, market: str) -> Optional[Position]:
        return self._positions.get(market)

    def open(self, market: str, qty: float, price: float) -> None:
        self._positions[market] = Position(
            market=market, qty=qty, entry_price=price, peak_price=price
        )

    def close(self, market: str) -> None:
        self._positions.pop(market, None)

    def all_positions(self) -> list[Position]:
        return list(self._positions.values())

    def on_price(self, market: str, price: float) -> Optional[str]:
        pos = self._positions.get(market)
        if not pos:
            return None
        if price > pos.peak_price:
            pos.peak_price = price
        pnl_pct = (price - pos.entry_price) / pos.entry_price
        if pnl_pct >= self._take_profit_pct:
            return "SELL"
        if not pos.trailing_active and pnl_pct >= self._trailing_activate_pct:
            pos.trailing_active = True
        if pos.trailing_active and price <= pos.peak_price * (1 - self._trailing_stop_pct):
            return "SELL"
        return None

