from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

DEFAULT_SECTOR_MAP: dict[str, str] = {
    "KRW-AAVE": "DEFI",
    "KRW-COMP": "DEFI",
    "KRW-SXP": "DEFI",
    "KRW-PENDLE": "DEFI",
    "KRW-COW": "DEFI",
    "KRW-STX": "BTC_ECO",
    "KRW-CTC": "BTC_ECO",
    "KRW-AQT": "AI",
    "KRW-FET": "AI",
    "KRW-PYTH": "INFRA",
    "KRW-ATH": "L2",
    "KRW-TOKAMAK": "L2",
    "KRW-WAVES": "L1",
    "KRW-QKC": "L1",
    "KRW-ZK": "L2",
}


@lru_cache(maxsize=8)
def load_sector_map(path: str | None = None) -> dict[str, str]:
    if not path:
        return dict(DEFAULT_SECTOR_MAP)
    p = Path(path)
    if not p.exists():
        return dict(DEFAULT_SECTOR_MAP)
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return dict(DEFAULT_SECTOR_MAP)
    if not isinstance(payload, dict):
        return dict(DEFAULT_SECTOR_MAP)
    out: dict[str, str] = {}
    for k, v in payload.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        out[k.strip().upper()] = v.strip().upper()
    if not out:
        return dict(DEFAULT_SECTOR_MAP)
    return out


def sector_of(market: str, sector_map: dict[str, str] | None = None) -> Optional[str]:
    if sector_map is None:
        sector_map = load_sector_map(None)
    return sector_map.get(market)

