from __future__ import annotations

from collections import deque
from typing import Any, Deque, Optional

from upbit_agent_v6.models import Orderbook


def compute_rvi(
    current_volume: float, minute_volumes: Deque[float], window: int
) -> Optional[float]:
    # RVI := current minute volume / mean(previous N minute volumes, excluding current minute)
    if window <= 0:
        return None
    if len(minute_volumes) < window + 1:
        return None
    history_vols = list(minute_volumes)[-(window + 1) : -1]
    if not history_vols:
        return None
    avg = sum(history_vols) / len(history_vols)
    if avg <= 0:
        return None
    return current_volume / avg


def compute_relative(
    current: float,
    history: "Deque[float]",
    use_abs: bool = True,
    min_samples: int = 20,
) -> Optional[float]:
    """현재값 / 과거 rolling 평균 (코인별 상대화).

    min_samples 미만이면 None → 호출측에서 절대값 fallback.
    use_abs=True 이면 history 값의 절대값으로 평균 계산 (CVD 등 음수 포함 지표용).
    """
    if len(history) < min_samples:
        return None
    vals = [abs(x) for x in history] if use_abs else list(history)
    avg = sum(vals) / len(vals)
    if avg <= 0:
        return None
    return current / avg


def compute_rvi_percentile(
    current_rvi: float,
    history: "Deque[float]",
    min_samples: int = 10,
) -> Optional[float]:
    """현재 RVI의 코인 역사 분포 내 백분위 [0, 1].

    min_samples 미만이면 None.
    반환값 0.70 = 해당 코인 과거 RVI 중 70%보다 현재 RVI가 높음.
    """
    if len(history) < min_samples:
        return None
    return sum(1 for x in history if x <= current_rvi) / len(history)


def compute_golden_score_v3(
    *,
    price_bottom_ok: bool,
    cvd_slope_reversal: bool,
    pa: float,
    pct_change_60s: float,
    cvd_krw: float,
    cvd_relative: Optional[float],
    trade_imbalance: float,
    rvi: float,
    intra_rvi: float,
    spread_pct: float,
    rule_score: float,
    segment_score: float,
    pullback_ratio: float,
) -> dict:
    """[2026-05-02] Golden v3 — 100점 만점 다차원 황금 점수.

    차원별 가중치:
      A. 반등 신호 (40점): 가장 중요 — 진짜 황금 진입점의 핵심
         price_bottom_ok=15 / cvd_slope_reversal=10 / PA=10 / pct>=0=5
      B. 매수세 (25점): 추세 진정성
         CVD_KRW=10 / CVD_relative=10 / trade_imbalance=5
      C. 시장 상태 (20점): 과열/저열 회피
         RVI 적정=8 / intra_rvi 비과열=6 / spread 적정=6
      D. 컨텍스트 (15점): 종합 신뢰도
         rule_score=5 / segment_score=5 / pullback_ratio 적정=5

    Returns: {
        'total': float (0~100),
        'dim_a': float (0~40), 'dim_b': float (0~25),
        'dim_c': float (0~20), 'dim_d': float (0~15),
        'breakdown': dict (각 항목별 점수)
    }
    """
    # ── A. 반등 신호 (40점) ─────────────────────────────────────────
    a_price_bottom = 15.0 if price_bottom_ok else 0.0
    a_slope_reversal = 10.0 if cvd_slope_reversal else 0.0
    if pa > 0.0001:
        a_pa = 10.0
    elif pa > 0.0:
        a_pa = 5.0
    else:
        a_pa = 0.0  # PA<=0은 0점 (이미 하드 차단되지만 방어적 처리)
    a_pct = 5.0 if pct_change_60s >= 0.0 else 0.0
    dim_a = a_price_bottom + a_slope_reversal + a_pa + a_pct

    # ── B. 매수세 (25점) ─────────────────────────────────────────────
    # CVD_KRW: 5,000,000원 이상 만점 (10), 비례 차감
    b_cvd_krw = min(10.0, max(0.0, cvd_krw / 500_000))
    # CVD relative: 코인 평균 대비 2배 이상 만점 (×5 가중)
    if cvd_relative is not None:
        b_cvd_rel = min(10.0, max(0.0, cvd_relative * 5.0))
    else:
        # relative 미산출시 절대값으로 보완 (CVD_KRW 점수의 절반까지)
        b_cvd_rel = min(5.0, b_cvd_krw / 2.0)
    # trade_imbalance: 40 만점 기준 5점 (×0.125)
    b_imb = min(5.0, max(0.0, trade_imbalance / 8.0))
    dim_b = b_cvd_krw + b_cvd_rel + b_imb

    # ── C. 시장 상태 (20점) ───────────────────────────────────────────
    # RVI 적정 범위 0.5~3.0: 만점 8, 외곽은 리니어 감점
    if 0.5 <= rvi <= 3.0:
        c_rvi = 8.0
    elif rvi < 0.5:
        c_rvi = max(0.0, 8.0 * (rvi / 0.5))
    else:  # rvi > 3.0
        # 3.0~5.0 구간 8→0 리니어 감점, 5.0+ = 0
        c_rvi = max(0.0, 8.0 * (1.0 - (rvi - 3.0) / 2.0))
    # intra_rvi < 5.0 만점 6, 5.0~8.0 리니어 감점, 8.0+ = 0
    if intra_rvi <= 0 or intra_rvi < 5.0:
        c_intra = 6.0
    elif intra_rvi < 8.0:
        c_intra = max(0.0, 6.0 * (1.0 - (intra_rvi - 5.0) / 3.0))
    else:
        c_intra = 0.0
    # spread < 0.5% 만점 6, 0.5~1.0% 리니어 감점, 1.0%+ = 0
    if spread_pct < 0.005:
        c_spread = 6.0
    elif spread_pct < 0.010:
        c_spread = max(0.0, 6.0 * (1.0 - (spread_pct - 0.005) / 0.005))
    else:
        c_spread = 0.0
    dim_c = c_rvi + c_intra + c_spread

    # ── D. 컨텍스트 (15점) ────────────────────────────────────────────
    d_rule = min(5.0, max(0.0, rule_score / 20.0))
    d_seg = min(5.0, max(0.0, segment_score * 5.0))
    # pullback_ratio 0.3~0.7 적정 만점 5, 외곽 0점
    if 0.3 <= pullback_ratio <= 0.7:
        d_ratio = 5.0
    elif 0.2 <= pullback_ratio < 0.3 or 0.7 < pullback_ratio <= 0.9:
        d_ratio = 2.5
    else:
        d_ratio = 0.0
    dim_d = d_rule + d_seg + d_ratio

    total = dim_a + dim_b + dim_c + dim_d

    return {
        "total": round(total, 2),
        "dim_a": round(dim_a, 2),
        "dim_b": round(dim_b, 2),
        "dim_c": round(dim_c, 2),
        "dim_d": round(dim_d, 2),
        "breakdown": {
            "a_price_bottom": a_price_bottom,
            "a_slope_reversal": a_slope_reversal,
            "a_pa": round(a_pa, 2),
            "a_pct": a_pct,
            "b_cvd_krw": round(b_cvd_krw, 2),
            "b_cvd_rel": round(b_cvd_rel, 2),
            "b_imb": round(b_imb, 2),
            "c_rvi": round(c_rvi, 2),
            "c_intra": round(c_intra, 2),
            "c_spread": round(c_spread, 2),
            "d_rule": round(d_rule, 2),
            "d_seg": round(d_seg, 2),
            "d_ratio": d_ratio,
        },
    }


def get_golden_v3_tier_threshold(tier: str, settings: Any | None = None) -> tuple[float, float]:
    """[2026-05-02] Golden v3 — 티어별 (총점 임계값, dim_a 최소값) 반환.

    [2026-05-11 v5] settings.golden_v5_enabled=True 시 v5 임계 적용.
      mini는 폐지 (4티어 통합) — 호환을 위해 tiny와 동일 처리.

    [2026-05-12 P1] 19h 가동 후 진입 0건 회귀 — 임계 -10 일괄 완화.
      v5 (P1): tiny 75/25, shallow 65/22, mid 55/18, deep 50/13.
      v3 default 대비 +5~+20점 엄격 유지 + price_bottom_ok=true 시 +15점 자연 가산으로 보강.

    [2026-05-02 1차 보정] 28.1분 534건 실측 분포 기반 조정:
      total: min=35.0 / median=52.7 / max=74.0
      dim_a: min=5.0  / median=15.0 / max=25.0  (boolean 가중치라 max=25에 묶임)

    티어별 임계 (v3 default):
      Tiny: 65/20, Mini: 60/18, Shallow: 55/15, Mid: 50/12, Deep: 45/10
    티어별 임계 (v5 P1):
      Tiny: 75/25, Shallow: 65/22, Mid: 55/18, Deep: 50/13
    """
    if settings is not None and bool(getattr(settings, "golden_v5_enabled", False)):
        v5_table = {
            "tiny":    (float(getattr(settings, "golden_v5_tiny_threshold", 75.0)),
                        float(getattr(settings, "golden_v5_tiny_dim_a_min", 25.0))),
            "mini":    (float(getattr(settings, "golden_v5_tiny_threshold", 75.0)),
                        float(getattr(settings, "golden_v5_tiny_dim_a_min", 25.0))),
            "shallow": (float(getattr(settings, "golden_v5_shallow_threshold", 65.0)),
                        float(getattr(settings, "golden_v5_shallow_dim_a_min", 22.0))),
            "mid":     (float(getattr(settings, "golden_v5_mid_threshold", 55.0)),
                        float(getattr(settings, "golden_v5_mid_dim_a_min", 18.0))),
            "deep":    (float(getattr(settings, "golden_v5_deep_threshold", 50.0)),
                        float(getattr(settings, "golden_v5_deep_dim_a_min", 13.0))),
        }
        return v5_table.get(tier, (65.0, 22.0))
    table = {
        "tiny":    (65.0, 20.0),
        "mini":    (60.0, 18.0),
        "shallow": (55.0, 15.0),
        "mid":     (50.0, 12.0),
        "deep":    (45.0, 10.0),
    }
    return table.get(tier, (55.0, 15.0))


def compute_pa(
    price_ticks: Deque[tuple[float, float]], window_sec: int
) -> Optional[float]:
    if len(price_ticks) < 2:
        return None
    now_ts, now_price = price_ticks[-1]
    target_ts = now_ts - window_sec
    candidate = None
    for ts, price in reversed(price_ticks):
        if ts <= target_ts:
            candidate = (ts, price)
            break
    if candidate is None:
        return None
    past_ts, past_price = candidate
    if past_price <= 0:
        return None
    elapsed = max(1e-6, now_ts - past_ts)
    return (now_price - past_price) / past_price / elapsed


def compute_obp(
    orderbook: Orderbook, best_depth: int, best_weight: float
) -> Optional[float]:
    if not orderbook.orderbook_units:
        return None
    depth = max(1, min(best_depth, len(orderbook.orderbook_units)))
    best_units = orderbook.orderbook_units[:depth]
    rest_units = orderbook.orderbook_units[depth:]

    best_bid = sum(unit.bid_size for unit in best_units)
    best_ask = sum(unit.ask_size for unit in best_units)
    rest_bid = sum(unit.bid_size for unit in rest_units)
    rest_ask = sum(unit.ask_size for unit in rest_units)

    weighted_bid = best_weight * best_bid + (1 - best_weight) * rest_bid
    weighted_ask = best_weight * best_ask + (1 - best_weight) * rest_ask
    denom = max(1e-9, weighted_ask)
    return weighted_bid / denom


def compute_best_share(orderbook: Orderbook, best_depth: int) -> Optional[float]:
    if not orderbook.orderbook_units:
        return None
    depth = max(1, min(best_depth, len(orderbook.orderbook_units)))
    best_units = orderbook.orderbook_units[:depth]
    best_total = sum(u.bid_size + u.ask_size for u in best_units)
    total = orderbook.total_bid_size + orderbook.total_ask_size
    if total <= 0:
        return None
    return best_total / total


def compute_spread_pct(orderbook: Orderbook) -> Optional[float]:
    if not orderbook.orderbook_units:
        return None
    best = orderbook.orderbook_units[0]
    if best.ask_price <= 0 or best.bid_price <= 0:
        return None
    mid = (best.ask_price + best.bid_price) / 2
    if mid <= 0:
        return None
    return (best.ask_price - best.bid_price) / mid


def compute_trade_imbalance(
    recent_trades: Deque[tuple[float, str, float]],
    window_sec: int,
    max_cap: float | None = None,
) -> Optional[float]:
    stats = _trade_window_buy_sell(recent_trades, window_sec)
    if stats is None:
        return None
    buy_vol, sell_vol = stats
    imbalance = buy_vol / max(1e-9, sell_vol)
    if max_cap is not None and max_cap > 0:
        imbalance = min(imbalance, max_cap)
    return imbalance


def compute_trade_buy_share(
    recent_trades: Deque[tuple[float, str, float]], window_sec: int
) -> Optional[float]:
    stats = _trade_window_buy_sell(recent_trades, window_sec)
    if stats is None:
        return None
    buy_vol, sell_vol = stats
    total = buy_vol + sell_vol
    if total <= 0:
        return None
    return buy_vol / total


def _trade_window_buy_sell(
    recent_trades: Deque[tuple[float, str, float]], window_sec: int
) -> Optional[tuple[float, float]]:
    if not recent_trades:
        return None
    now_ts = recent_trades[-1][0]
    buy_vol = 0.0
    sell_vol = 0.0
    for ts, ask_bid, vol in reversed(recent_trades):
        if now_ts - ts > window_sec:
            break
        if ask_bid == "BID":
            buy_vol += vol
        elif ask_bid == "ASK":
            sell_vol += vol
    total = buy_vol + sell_vol
    if total <= 0:
        return None
    return buy_vol, sell_vol


def compute_cvd(
    recent_trades: Deque[tuple[float, str, float]], window_sec: int
) -> Optional[float]:
    if not recent_trades:
        return None
    now_ts = recent_trades[-1][0]
    delta = 0.0
    has_sample = False
    for ts, ask_bid, vol in reversed(recent_trades):
        if now_ts - ts > window_sec:
            break
        if ask_bid == "BID":
            delta += vol
            has_sample = True
        elif ask_bid == "ASK":
            delta -= vol
            has_sample = True
    if not has_sample:
        return None
    return delta


def compute_cvd_slope(
    recent_trades: Deque[tuple[float, str, float]], window_sec: int
) -> Optional[float]:
    if not recent_trades or window_sec <= 0:
        return None
    now_ts = recent_trades[-1][0]
    split_ts = now_ts - (window_sec / 2.0)
    first_delta = 0.0
    second_delta = 0.0
    first_count = 0
    second_count = 0
    for ts, ask_bid, vol in reversed(recent_trades):
        if now_ts - ts > window_sec:
            break
        signed = 0.0
        if ask_bid == "BID":
            signed = vol
        elif ask_bid == "ASK":
            signed = -vol
        else:
            continue
        if ts <= split_ts:
            first_delta += signed
            first_count += 1
        else:
            second_delta += signed
            second_count += 1
    if first_count == 0 or second_count == 0:
        return None
    half_window = max(1e-6, window_sec / 2.0)
    return (second_delta - first_delta) / half_window


def compute_recent_trade_volume(
    recent_trades: Deque[tuple[float, str, float]], window_sec: int = 60
) -> float:
    if not recent_trades:
        return 0.0
    now_ts = recent_trades[-1][0]
    volume = 0.0
    for ts, _ask_bid, vol in reversed(recent_trades):
        if now_ts - ts > window_sec:
            break
        volume += vol
    return volume


def compute_intra_minute_rvi(
    intra_minute_vol: float,
    intra_minute_start_ts: float,
    minute_volumes: Deque[float],
    window: int,
    now_ts: float,
    min_elapsed_sec: float = 5.0,
) -> tuple[Optional[float], Optional[float]]:
    """
    현재 진행 중인 분봉의 실시간 예측 RVI를 계산한다.

    - intra_rvi_raw: 현재 분봉 내 실제 누적 볼륨 / 이전 분봉 평균
      (분봉 초반에 낮게 나오므로 조기 감지에는 부적합)
    - intra_rvi_projected: 경과 시간으로 보정한 예측 RVI
      projected_vol = intra_minute_vol / (elapsed_sec / 60.0)
      intra_rvi_projected = projected_vol / avg_minute_vol
      (분봉 시작 직후라도 폭발적 거래량이면 높은 값 반환)

    Returns:
        (intra_rvi_raw, intra_rvi_projected) — 조건 불충족 시 None 반환
    """
    if intra_minute_start_ts <= 0:
        return None, None
    if window <= 0:
        return None, None
    if len(minute_volumes) < window:
        return None, None

    elapsed_sec = now_ts - intra_minute_start_ts
    if elapsed_sec < min_elapsed_sec:
        # 경과 시간이 너무 짧으면 잡음이 심하므로 계산 생략
        return None, None

    # 이전 분봉들의 평균 볼륨 (현재 분봉 제외, 최대 window개)
    history = list(minute_volumes)[-window:]
    if not history:
        return None, None
    avg_vol = sum(history) / len(history)
    if avg_vol <= 0:
        return None, None

    # Raw RVI: 실제 누적 볼륨 기준
    intra_rvi_raw = intra_minute_vol / avg_vol

    # Projected RVI: 경과 시간 보정 (최대 분봉 완성 시간 60초 기준)
    elapsed_ratio = min(1.0, elapsed_sec / 60.0)  # 0.0 초과, 1.0 이하
    if elapsed_ratio <= 0:
        return intra_rvi_raw, None
    projected_vol = intra_minute_vol / elapsed_ratio
    intra_rvi_projected = projected_vol / avg_vol

    return intra_rvi_raw, intra_rvi_projected

