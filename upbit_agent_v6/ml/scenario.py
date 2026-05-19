from __future__ import annotations


def compute_entry_scenario(
    spread_pct: float | None,
    pct_change_60s: float | None,
    rvi: float | None,
    trade_imbalance: float | None,
    input_state: str | None,
    pullback_ratio: float | None,
) -> str:
    state = (input_state or "unknown").lower()
    spread = float(spread_pct) if spread_pct is not None else 0.0
    pct = float(pct_change_60s) if pct_change_60s is not None else 0.0
    rvi_v = float(rvi) if rvi is not None else 0.0
    imb = float(trade_imbalance) if trade_imbalance is not None else 0.0
    pb = float(pullback_ratio) if pullback_ratio is not None else 0.0

    if "stale" in state or "gap" in state:
        return "S3_DATA_STALE"
    if spread >= 0.0065:
        return "S2_WIDE_SPREAD"
    if rvi_v >= 30.0:
        return "S5_OVERHEAT"
    if pct <= 0.0063 or (imb > 0 and imb < 8.0):
        return "S4_LOW_MOMO"
    if 0.18 <= pb <= 0.52 and 0.010 <= pct <= 0.030 and rvi_v <= 10.0:
        return "S1_EARLY_MOMO"
    return "S0_BASE"

