from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import time

from upbit_agent_v6.core.calculator import (
    compute_best_share,
    compute_cvd,
    compute_cvd_slope,
    compute_intra_minute_rvi,
    compute_obp,
    compute_pa,
    compute_recent_trade_volume,
    compute_rvi,
    compute_spread_pct,
    compute_trade_imbalance,
    compute_trade_buy_share,
)
from upbit_agent_v6.models import MarketState
from upbit_agent_v6.strategy.detector import ZoneDecision, detect_zone


@dataclass
class Signal:
    market: str
    zone: ZoneDecision
    rvi: Optional[float]
    pa: Optional[float]
    obp: Optional[float]
    best_share: Optional[float]
    spread_pct: Optional[float]
    trade_imbalance: Optional[float]
    trade_imbalance_raw: Optional[float]
    trade_buy_share: Optional[float]
    cvd_10s: Optional[float]
    cvd_30s: Optional[float]
    cvd_slope_30s: Optional[float]
    pct_change_60s: Optional[float]
    # 현재 진행 중인 분봉의 실시간 RVI (분봉 경계 기준)
    intra_rvi: Optional[float] = None            # 실제 누적 볼륨 기반
    intra_rvi_projected: Optional[float] = None  # 경과 시간 보정 예측 RVI
    rvi_ladder_stage: int = 0
    rvi_ladder_prev_mult: Optional[float] = None
    rvi_ladder_required_mult: Optional[float] = None
    rvi_ladder_pass: bool = False
    rvi_ladder_triggered: bool = False


class SignalService:
    def __init__(
        self,
        rvi_window: int,
        rvi_threshold: float,
        pa_window_sec: int,
        pa_min: float,
        obp_best_depth: int,
        obp_best_weight: float,
        obp_best_share_min: float,
        max_spread_pct: float,
        trade_window_sec: int,
        trade_imbalance_threshold: float,
        trade_imbalance_cap: float | None = None,
        obp_threshold: float = 1.1,
        intra_rvi_min_elapsed_sec: float = 5.0,
        rvi_ladder_enabled: bool = False,
        rvi_ladder_trigger_mult: float = 10.0,
        rvi_ladder_step1_mult: float = 3.0,
        rvi_ladder_step2_mult: float = 1.8,
        rvi_ladder_step3_mult: float = 1.6,
        rvi_ladder_step4_mult: float = 1.4,
        rvi_ladder_step5_mult: float = 1.2,
        rvi_ladder_min_elapsed_sec: float = 5.0,
    ) -> None:
        self._rvi_window = rvi_window
        self._rvi_threshold = rvi_threshold
        self._pa_window_sec = pa_window_sec
        self._pa_min = pa_min
        self._obp_best_depth = obp_best_depth
        self._obp_best_weight = obp_best_weight
        self._obp_best_share_min = obp_best_share_min
        self._max_spread_pct = max_spread_pct
        self._trade_window_sec = trade_window_sec
        self._trade_imbalance_threshold = trade_imbalance_threshold
        self._trade_imbalance_cap = (
            trade_imbalance_cap if trade_imbalance_cap and trade_imbalance_cap > 0 else None
        )
        self._obp_threshold = obp_threshold
        self._intra_rvi_min_elapsed_sec = intra_rvi_min_elapsed_sec
        self._rvi_ladder_enabled = rvi_ladder_enabled
        self._rvi_ladder_trigger_mult = max(1.0, rvi_ladder_trigger_mult)
        self._rvi_ladder_steps = [
            float(rvi_ladder_step1_mult),
            float(rvi_ladder_step2_mult),
            float(rvi_ladder_step3_mult),
            float(rvi_ladder_step4_mult),
            float(rvi_ladder_step5_mult),
        ]
        self._rvi_ladder_min_elapsed_sec = max(0.0, rvi_ladder_min_elapsed_sec)
        self._rvi_ladder_state: dict[str, dict[str, float]] = {}

    @staticmethod
    def _sum_trade_volume_between(
        trades: list[tuple[float, str, float]] | tuple[tuple[float, str, float], ...],
        start_ts: float,
        end_ts: float,
    ) -> float:
        total = 0.0
        for ts, _, vol in trades:
            if start_ts <= ts < end_ts:
                total += vol
        return total

    def _compute_rvi_ladder(
        self, market: str, state: MarketState, now_ts: float
    ) -> tuple[int, Optional[float], Optional[float], bool, bool]:
        if not self._rvi_ladder_enabled:
            return 0, None, None, True, False
        current_minute_start = (
            state.intra_minute_start_ts
            if state.intra_minute_start_ts > 0
            else float(int(now_ts // 60) * 60)
        )
        prev_minute_start = current_minute_start - 60.0
        prev_minute_vol = self._sum_trade_volume_between(
            tuple(state.recent_trades), prev_minute_start, current_minute_start
        )
        elapsed = max(0.0, now_ts - current_minute_start)
        projected_current_vol = None
        if elapsed >= self._rvi_ladder_min_elapsed_sec and elapsed > 0:
            projected_current_vol = state.intra_minute_vol / max(elapsed / 60.0, 1e-6)
        prev_mult = None
        if projected_current_vol is not None and prev_minute_vol > 0:
            prev_mult = projected_current_vol / prev_minute_vol
        st = self._rvi_ladder_state.get(market)
        if st is None:
            if prev_mult is not None and prev_mult >= self._rvi_ladder_trigger_mult:
                self._rvi_ladder_state[market] = {
                    "anchor_prev_vol": prev_minute_vol,
                    "trigger_minute_start": current_minute_start,
                }
                return 0, prev_mult, self._rvi_ladder_trigger_mult, True, True
            return -1, prev_mult, self._rvi_ladder_trigger_mult, False, False
        anchor_prev_vol = float(st.get("anchor_prev_vol", 0.0))
        trigger_minute_start = float(st.get("trigger_minute_start", current_minute_start))
        minute_idx = int((current_minute_start - trigger_minute_start) // 60.0)
        if minute_idx < 0:
            self._rvi_ladder_state.pop(market, None)
            return -1, prev_mult, self._rvi_ladder_trigger_mult, False, False
        if minute_idx == 0:
            req = self._rvi_ladder_trigger_mult
            ok = prev_mult is not None and prev_mult >= req
            if elapsed >= 58.0 and not ok:
                self._rvi_ladder_state.pop(market, None)
            return 0, prev_mult, req, ok, True
        if 1 <= minute_idx <= 5:
            req = self._rvi_ladder_steps[minute_idx - 1]
            minute_start = trigger_minute_start + (minute_idx * 60.0)
            if abs(current_minute_start - minute_start) < 1e-6:
                if elapsed < self._rvi_ladder_min_elapsed_sec or elapsed <= 0:
                    return minute_idx, None, req, False, True
                minute_vol = state.intra_minute_vol / max(elapsed / 60.0, 1e-6)
            else:
                minute_vol = self._sum_trade_volume_between(
                    tuple(state.recent_trades), minute_start, minute_start + 60.0
                )
            stage_mult = (minute_vol / anchor_prev_vol) if anchor_prev_vol > 0 else None
            ok = stage_mult is not None and stage_mult >= req
            if elapsed >= 58.0 and not ok:
                self._rvi_ladder_state.pop(market, None)
            return minute_idx, stage_mult, req, ok, True
        # 5분 구간 종료 후에는 ladder 비활성화
        self._rvi_ladder_state.pop(market, None)
        return 6, None, None, True, True

    def _pct_change_60s(self, state: MarketState) -> Optional[float]:
        if len(state.price_ticks) < 2:
            return None
        now_ts, now_price = state.price_ticks[-1]
        target = now_ts - 30
        past = None
        for ts, price in reversed(state.price_ticks):
            if ts <= target:
                past = price
                break
        if past is None or past <= 0:
            return None
        return (now_price - past) / past

    def build_signal(self, market: str, state: MarketState, zone_params: dict) -> Signal:
        # Use real-time 60s trade volume as the numerator to detect spikes earlier.
        current_vol = compute_recent_trade_volume(state.recent_trades, window_sec=60)
        if current_vol <= 0:
            current_vol = state.minute_volumes[-1] if state.minute_volumes else 0.0
        rvi = compute_rvi(current_vol, state.minute_volumes, self._rvi_window)
        pa = compute_pa(state.price_ticks, self._pa_window_sec)
        obp = (
            compute_obp(state.orderbook, self._obp_best_depth, self._obp_best_weight)
            if state.orderbook
            else None
        )
        best_share = (
            compute_best_share(state.orderbook, self._obp_best_depth)
            if state.orderbook
            else None
        )
        spread_pct = compute_spread_pct(state.orderbook) if state.orderbook else None
        trade_imbalance_raw = compute_trade_imbalance(
            state.recent_trades, self._trade_window_sec
        )
        trade_imbalance = compute_trade_imbalance(
            state.recent_trades,
            self._trade_window_sec,
            max_cap=self._trade_imbalance_cap,
        )
        trade_buy_share = compute_trade_buy_share(
            state.recent_trades, self._trade_window_sec
        )
        cvd_10s = compute_cvd(state.recent_trades, 10)
        cvd_30s = compute_cvd(state.recent_trades, 30)
        cvd_slope_30s = compute_cvd_slope(state.recent_trades, 30)
        pct_change = self._pct_change_60s(state)

        # 현재 진행 중인 분봉의 실시간 예측 RVI 계산
        now_ts = time.time()
        intra_rvi, intra_rvi_projected = compute_intra_minute_rvi(
            intra_minute_vol=state.intra_minute_vol,
            intra_minute_start_ts=state.intra_minute_start_ts,
            minute_volumes=state.minute_volumes,
            window=self._rvi_window,
            now_ts=now_ts,
            min_elapsed_sec=self._intra_rvi_min_elapsed_sec,
        )
        (
            rvi_ladder_stage,
            rvi_ladder_prev_mult,
            rvi_ladder_required_mult,
            rvi_ladder_pass,
            rvi_ladder_triggered,
        ) = self._compute_rvi_ladder(market, state, now_ts)

        zone = detect_zone(
            pct_change=pct_change,
            rvi=rvi,
            pa=pa,
            zone1_min=zone_params["zone1_min"],
            zone1_max=zone_params["zone1_max"],
            zone2_min=zone_params["zone2_min"],
            zone2_max=zone_params["zone2_max"],
            zone3_block=zone_params["zone3_block"],
        )
        return Signal(
            market=market,
            zone=zone,
            rvi=rvi,
            pa=pa,
            obp=obp,
            best_share=best_share,
            spread_pct=spread_pct,
            trade_imbalance=trade_imbalance,
            trade_imbalance_raw=trade_imbalance_raw,
            trade_buy_share=trade_buy_share,
            cvd_10s=cvd_10s,
            cvd_30s=cvd_30s,
            cvd_slope_30s=cvd_slope_30s,
            pct_change_60s=pct_change,
            intra_rvi=intra_rvi,
            intra_rvi_projected=intra_rvi_projected,
            rvi_ladder_stage=rvi_ladder_stage,
            rvi_ladder_prev_mult=rvi_ladder_prev_mult,
            rvi_ladder_required_mult=rvi_ladder_required_mult,
            rvi_ladder_pass=rvi_ladder_pass,
            rvi_ladder_triggered=rvi_ladder_triggered,
        )

    def is_entry_signal(self, signal: Signal) -> bool:
        ok, _ = self.entry_reason(signal)
        return ok

    def entry_reason(self, signal: Signal) -> tuple[bool, str]:
        if not signal.zone.should_enter:
            return False, signal.zone.reason
        if signal.rvi is None:
            return False, "rvi_missing"
        if signal.rvi < self._rvi_threshold:
            return False, "rvi_low"
        if signal.pa is None:
            return False, "pa_missing"
        if signal.pa <= self._pa_min:
            return False, "pa_low"
        if signal.obp is None:
            return False, "obp_missing"
        if signal.obp < self._obp_threshold:
            return False, "obp_low"
        if signal.best_share is None:
            return False, "best_share_missing"
        if signal.best_share < self._obp_best_share_min:
            return False, "best_share_low"
        if signal.spread_pct is None:
            return False, "spread_missing"
        if signal.spread_pct > self._max_spread_pct:
            return False, "spread_high"
        if signal.trade_imbalance is None:
            return False, "trade_imbalance_missing"
        if signal.trade_imbalance < self._trade_imbalance_threshold:
            return False, "trade_imbalance_low"
        if self._rvi_ladder_enabled:
            if not signal.rvi_ladder_triggered:
                return False, "rvi_ladder_not_triggered"
            if not signal.rvi_ladder_pass:
                return False, "rvi_ladder_low"
        return True, "ok"

