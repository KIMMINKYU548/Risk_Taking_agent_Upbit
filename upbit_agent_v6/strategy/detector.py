from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class ZoneDecision:
    zone: str
    should_enter: bool
    reason: str


def detect_zone(
    pct_change: Optional[float],
    rvi: Optional[float],
    pa: Optional[float],
    zone1_min: float,
    zone1_max: float,
    zone2_min: float,
    zone2_max: float,
    zone3_block: float,
) -> ZoneDecision:
    # Zone classification should depend on price move regime only.
    # Indicator readiness/quality is validated later in entry filters.
    if pct_change is None:
        return ZoneDecision(zone="NONE", should_enter=False, reason="insufficient_data")

    if pct_change >= zone3_block:
        return ZoneDecision(zone="BLOCK", should_enter=False, reason="zone3_block")
    if zone2_min <= pct_change <= zone2_max:
        return ZoneDecision(zone="ZONE2", should_enter=True, reason="zone2_booster")
    if zone1_min <= pct_change <= zone1_max:
        return ZoneDecision(zone="ZONE1", should_enter=True, reason="zone1_startup")
    return ZoneDecision(zone="NONE", should_enter=False, reason="out_of_zone")

