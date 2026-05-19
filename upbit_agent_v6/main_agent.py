from __future__ import annotations

import asyncio
import datetime
import importlib
import json
import os
import pickle
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import aiohttp

from upbit_agent_v6.config.settings import load_settings
from upbit_agent_v6.core.calculator import (
    compute_golden_score_v3,
    compute_relative,
    compute_rvi_percentile,
    get_golden_v3_tier_threshold,
)
from upbit_agent_v6.core.rate_limiter import TokenBucket
from upbit_agent_v6.core.streamer import UpbitStreamer
from upbit_agent_v6.execution.order_manager import OrderManager
from upbit_agent_v6.execution.position import PositionManager
from upbit_agent_v6.ml.scenario import compute_entry_scenario
from upbit_agent_v6.models import Orderbook
from upbit_agent_v6.repositories.upbit_rest import UpbitRestRepository
from upbit_agent_v6.services.execution_service import ExecutionService
from upbit_agent_v6.services.market_data_service import MarketDataService
from upbit_agent_v6.services.metrics import MetricsTracker
from upbit_agent_v6.services.prometheus_exporter import PrometheusExporter
from upbit_agent_v6.services.risk_service import RiskService
from upbit_agent_v6.services.signal_service import SignalService
from upbit_agent_v6.services.coin_profile import CoinProfile, CoinProfileResolver
from upbit_agent_v6.strategy.sector_pairs import load_sector_map, sector_of
from upbit_agent_v6.strategy.filters import RiskFilters


# [2026-05-02] Golden v3 — 마지막 진입 시각 (무거래 시간 동적 보정용 module-level state)
#   진입 성공 시 globals()["_GV3_LAST_ENTRY_TS"] = time.time() 로 갱신.
#   장시간 무거래 시 임계값을 점진적 완화하여 시장 침체 시 기회 포착.
_GV3_LAST_ENTRY_TS: float = 0.0

# [2026-05-02] Golden v3.5 — Armed-Window 진입 confirmation 상태
#   v3 점수 통과 후 즉시 진입하지 않고 "추가 하락 → 횡보 → 반등 전환" 확인 후 진입.
#   key=market, value={armed_ts, armed_price, min_price, gv3_total, gv3_tier, entry_trigger}
#   14건 분석 결과: 12/12 거래가 진입 후 60s 내 추가 하락 평균 -0.44% → 100% 조기 진입.
_GV3_ARMED: dict[str, dict] = {}


class ActiveMarketStore:
    def __init__(self) -> None:
        self._markets: list[str] = []
        self._top1_change_rate: float = 0.0  # 구독 종목 중 top1 24h 변동률 (레짐 감지용)
        # [2026-04-17] market → 24h signed_change_rate 내림차순 rank(1=최상위)
        self._rank_by_market: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def set(self, markets: Iterable[str]) -> None:
        async with self._lock:
            self._markets = list(markets)

    async def get(self) -> list[str]:
        async with self._lock:
            return list(self._markets)

    async def set_top1_change_rate(self, rate: float) -> None:
        async with self._lock:
            self._top1_change_rate = rate

    async def get_top1_change_rate(self) -> float:
        async with self._lock:
            return self._top1_change_rate

    async def set_ranks(self, ranked_markets: Iterable[str]) -> None:
        """signed_change_rate 내림차순으로 정렬된 마켓 목록을 rank 1..N 으로 저장."""
        async with self._lock:
            self._rank_by_market = {
                m: i + 1 for i, m in enumerate(ranked_markets) if isinstance(m, str) and m
            }

    async def get_rank(self, market: str) -> int | None:
        async with self._lock:
            return self._rank_by_market.get(market)

    def get_rank_snapshot(self) -> dict[str, int]:
        """락 없이 읽는 shallow copy. 호출자가 동시 수정을 가정하지 않는 경우에만 사용."""
        return dict(self._rank_by_market)


@dataclass
class ArmedSpike:
    armed_ts: float
    arm_price: float
    breakout_ref_price: float


@dataclass
class PullbackShadowState:
    phase: str = "IDLE"
    started_ts: float = 0.0
    ready_ts: float = 0.0
    spike_base_price: float = 0.0
    spike_high_price: float = 0.0
    pullback_ratio: float = 0.0
    # swing_arm_seed로 진입한 경우 True: pct_change_60s 음수 리셋 조건 비적용
    is_swing_pullback: bool = False
    # swing 감지 실패(READY_TO_ENTER TTL 만료) 후 재감지 억제용 타임스탬프
    swing_failed_ts: float = 0.0
    # [2026-04-17] Tier 경계 차등화: READY_TO_ENTER 시점에 산출되어 필터/주문 로직에서 재사용
    depth_tier: str = "mid"
    depth_pct: float = 0.0
    # [2026-04-17] 티어 진화(터닝포인트) 감지 상태
    #   last_new_low_ts: 직전 새 저점 갱신 시각
    #   new_low_streak_sec: 최근 연속 저점 갱신 경과 시간
    #   tier_escalating: 현재 '더 깊어지는 중'으로 판정되어 READY_TO_ENTER 홀드 중인지 여부
    last_new_low_ts: float = 0.0
    new_low_streak_sec: float = 0.0
    tier_escalating: bool = False
    escalation_started_ts: float = 0.0
    # [2026-04-17] 역할 분리 버그 픽스:
    #   이전 구현은 "저점 추종"을 spike_base_price에 직접 대입하여 ratio 분모까지 축소되었고,
    #   그 결과 pullback_ratio = (high-last)/(high-base) 가 (base=last) 조건에서 항상 1.0 이 되어
    #   pullback_ratio_too_deep 로 22% 의 유효 눌림목이 오판 차단되었다.
    #   해결: spike_base_price 는 "스파이크 시작가" 고정값으로 유지하고,
    #         저점 추적·티어 진화·depth_pct 는 이 신규 trough 필드를 사용한다.
    #   의미: pullback_trough_price = 스파이크 고점 찍은 이후 관측된 최저가 (단조 감소).
    #         0.0 이면 아직 초기화되지 않은 상태.
    pullback_trough_price: float = 0.0


@dataclass
class SC10MTFState:
    """SC10 MTF(Multi-Timeframe) 캐시 — 1h 캔들 5개 기반 추세 판단"""
    pct_change_1h: float = 0.0        # 직전 1h 등락률
    is_higher_high_5h: int = 0        # 최근 5개 1h봉 고점 우상향 (0/1)
    last_updated_ts: float = 0.0      # 마지막 갱신 타임스탬프
    has_data: bool = False            # 데이터 유효 여부


KST = ZoneInfo("Asia/Seoul")


def _load_loss_regression_blocks(path: str) -> tuple[set[str], set[int]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        scenarios = {
            str(x).strip()
            for x in payload.get("blocked_scenarios", [])
            if str(x).strip()
        }
        hours = set()
        for h in payload.get("blocked_hours", []):
            try:
                v = int(h)
            except (TypeError, ValueError):
                continue
            if 0 <= v <= 23:
                hours.add(v)
        return scenarios, hours
    except Exception:
        return set(), set()


def _recent_high_price(price_ticks: deque[tuple[float, float]], lookback_sec: float) -> float | None:
    if not price_ticks:
        return None
    now_ts = price_ticks[-1][0]
    threshold = now_ts - lookback_sec
    candidates = [price for ts, price in price_ticks if ts >= threshold and price > 0]
    if not candidates:
        return None
    return max(candidates)


# [2026-04-17] Tier별 동적 기준값 조회 헬퍼
#   Tier: "shallow" | "mid" | "deep" | "unknown"
#   unknown fallback은 "mid" 기준으로 처리

def _pullback_tier_ratio_min(settings, tier: str) -> float:
    # [2026-05-02] Golden v3: tiny/mini는 shallow와 동일 기준 적용 (가장 엄격)
    if tier in ("tiny", "mini", "shallow"):
        return float(getattr(settings, "pullback_tier_shallow_ratio_min", 0.50))
    if tier == "deep":
        return float(getattr(settings, "pullback_tier_deep_ratio_min", 0.35))
    return float(getattr(settings, "pullback_tier_mid_ratio_min", 0.45))


def _pullback_tier_imb_mult(settings, tier: str) -> float:
    if tier in ("tiny", "mini", "shallow"):
        return float(getattr(settings, "pullback_tier_shallow_imb_mult", 1.0))
    if tier == "deep":
        return float(getattr(settings, "pullback_tier_deep_imb_mult", 0.60))
    return float(getattr(settings, "pullback_tier_mid_imb_mult", 0.75))


def _pullback_tier_cvd10_mult(settings, tier: str) -> float:
    if tier in ("tiny", "mini", "shallow"):
        return float(getattr(settings, "pullback_tier_shallow_cvd10_mult", 1.0))
    if tier == "deep":
        return float(getattr(settings, "pullback_tier_deep_cvd10_mult", 0.50))
    return float(getattr(settings, "pullback_tier_mid_cvd10_mult", 0.70))


def _pullback_tier_position_mult(settings, tier: str) -> float:
    """[2026-05-02] Golden v3 — 티어별 포지션 배수 (Tiny=0.3 / Mini=0.5 / Shallow=0.8 / Mid=1.0 / Deep=1.2)."""
    if tier == "tiny":
        return float(getattr(settings, "pullback_tier_tiny_position_mult", 0.3))
    if tier == "mini":
        return float(getattr(settings, "pullback_tier_mini_position_mult", 0.5))
    if tier == "shallow":
        return float(getattr(settings, "pullback_depth_shallow_budget_mult", 0.6))
    if tier == "deep":
        return float(getattr(settings, "pullback_depth_deep_budget_mult", 1.0))
    return float(getattr(settings, "pullback_depth_mid_budget_mult", 1.0))


def _pullback_depth_tier(
    depth_pct: float,
    shallow_max: float,
    mid_max: float,
    *,
    tiny_max: float | None = None,
    mini_max: float | None = None,
) -> str:
    """5단계 티어 분류 (Tiny/Mini/Shallow/Mid/Deep).

    tiny_max/mini_max가 주어지면 5단계, 아니면 기존 3단계(Shallow/Mid/Deep) 호환.
    예: tiny_max=0.025, mini_max=0.04, shallow_max=0.06, mid_max=0.10
        depth=0.018 → tiny / 0.030 → mini / 0.045 → shallow / 0.075 → mid / 0.12 → deep
    """
    if tiny_max is not None and depth_pct < tiny_max:
        return "tiny"
    if mini_max is not None and depth_pct < mini_max:
        return "mini"
    if depth_pct < shallow_max:
        return "shallow"
    if depth_pct < mid_max:
        return "mid"
    return "deep"


def _dynamic_confirm_rvi_min(settings, pct_change_60s: float | None) -> float:
    base = max(0.1, float(settings.spike_confirm_rvi_min))
    if not getattr(settings, "spike_confirm_rvi_dynamic_enabled", False):
        return base
    if pct_change_60s is None:
        return base
    vol = abs(float(pct_change_60s))
    low_vol = max(0.0, float(settings.spike_confirm_rvi_dynamic_low_vol_pct))
    high_vol = max(low_vol + 1e-9, float(settings.spike_confirm_rvi_dynamic_high_vol_pct))
    low_mult = max(0.1, float(settings.spike_confirm_rvi_dynamic_low_mult))
    high_mult = max(0.1, float(settings.spike_confirm_rvi_dynamic_high_mult))
    if vol <= low_vol:
        mult = low_mult
    elif vol >= high_vol:
        mult = high_mult
    else:
        alpha = (vol - low_vol) / (high_vol - low_vol)
        mult = low_mult + ((high_mult - low_mult) * alpha)
    return max(0.1, base * mult)


def _patch_sklearn_lr_compat(model: Any) -> None:
    """sklearn ≥1.6에서 구버전 pickle 로드 시 LogisticRegression.multi_class 속성 누락 문제 패치.

    sklearn 1.5에서 multi_class='deprecated'로 변경된 후 1.6에서 __init__ 파라미터가 제거됐지만
    predict_proba 내부에서 self.multi_class를 참조하는 코드가 남아 있어 AttributeError가 발생.
    로드 후 누락된 속성을 직접 주입해 호환성을 유지한다.
    """
    try:
        from sklearn.pipeline import Pipeline
        from sklearn.linear_model import LogisticRegression
        targets = []
        if isinstance(model, Pipeline):
            targets = [step for _, step in model.steps]
        else:
            targets = [model]
        for t in targets:
            if isinstance(t, LogisticRegression) and not hasattr(t, "multi_class"):
                t.multi_class = "deprecated"
    except Exception:
        pass


class _TorchCompatUnpickler(pickle.Unpickler):
    """PyTorch 모델 pickle 로딩 시 __main__ 모듈 경로 문제를 해결하는 커스텀 Unpickler.

    train_entry_model_torch.py를 직접 실행(python scripts/...)하면
    TorchEntryPredictor·EntryMLP·ResidualBlock 등이 __main__으로 저장되는데,
    main.py의 __main__ 에는 해당 클래스가 없어 AttributeError 발생.
    이 Unpickler가 __main__에서 찾지 못하면 실제 모듈에서 재탐색한다.
    """
    _TORCH_CLASSES = {"TorchEntryPredictor", "EntryMLP", "ResidualBlock",
                      "PyTorchMLPClassifier"}

    def find_class(self, module: str, name: str):
        if name in self._TORCH_CLASSES and module in ("__main__", "train_entry_model_torch"):
            scripts_dir = str(Path(__file__).parent.parent / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            try:
                mod = importlib.import_module("train_entry_model_torch")
                return getattr(mod, name)
            except (ImportError, AttributeError):
                pass
        return super().find_class(module, name)


class AIGatePredictor:
    def __init__(
        self,
        vectorizer: Any,
        model: Any,
        invert_score: bool = False,
        recommended_threshold: float = 0.5,
    ) -> None:
        self.vectorizer = vectorizer
        self.model = model
        self.invert_score = invert_score
        self.recommended_threshold = recommended_threshold

    @classmethod
    def load(cls, path: str) -> "AIGatePredictor":
        with open(path, "rb") as f:
            payload = _TorchCompatUnpickler(f).load()
        model = payload["model"]
        _patch_sklearn_lr_compat(model)
        return cls(
            vectorizer=payload["vectorizer"],
            model=model,
            invert_score=bool(payload.get("invert_score", False)),
            recommended_threshold=float(payload.get("recommended_threshold", 0.5)),
        )

    def predict_proba(self, feature_dict: dict[str, float]) -> float:
        X = self.vectorizer.transform([feature_dict])
        p = float(self.model.predict_proba(X)[0, 1])
        return 1.0 - p if self.invert_score else p


class SegmentModelPredictor:
    def __init__(self, model: Any, features: list[str], label_col: str) -> None:
        self.model = model
        self.features = features
        self.label_col = label_col

    @classmethod
    def load(cls, path: str) -> "SegmentModelPredictor":
        with open(path, "rb") as f:
            payload = pickle.load(f)
        model = payload["model"]
        features = [str(x) for x in payload.get("features", [])]
        label_col = str(payload.get("label_col", "unknown"))
        if not features:
            raise ValueError("segment model has empty feature list")
        _patch_sklearn_lr_compat(model)
        return cls(model=model, features=features, label_col=label_col)

    def predict_proba(self, feature_map: dict[str, float]) -> float:
        row = [[float(feature_map.get(k, 0.0)) for k in self.features]]
        p = float(self.model.predict_proba(row)[0, 1])
        return p


def _bounded_ratio(value: float | None, minimum: float, cap: float = 3.0) -> float:
    if value is None or minimum <= 0:
        return 0.0
    return max(0.0, min(cap, float(value) / float(minimum)))


def _breakout_quality_score(
    signal,
    breakout_line: float,
    last_price: float,
    chase_pct: float,
    max_chase_pct: float,
    rvi_required: float,
    obp_required: float,
    pct_required: float,
    imbalance_required: float,
) -> float:
    # Weighted score to avoid low-quality breakout entries that pass edge thresholds.
    rvi_score = _bounded_ratio(signal.rvi, max(0.1, rvi_required), cap=3.0)
    obp_score = _bounded_ratio(signal.obp, max(0.01, obp_required), cap=3.0)
    pct_score = _bounded_ratio(signal.pct_change_60s, max(1e-6, pct_required), cap=3.0)
    imb_score = _bounded_ratio(signal.trade_imbalance, max(0.01, imbalance_required), cap=3.0)
    if breakout_line > 0:
        breakout_edge = max(0.0, (last_price - breakout_line) / breakout_line)
    else:
        breakout_edge = 0.0
    edge_score = min(3.0, breakout_edge / max(1e-6, max_chase_pct))
    chase_penalty = min(1.5, max(0.0, chase_pct) / max(1e-6, max_chase_pct))
    return (
        0.90 * rvi_score
        + 0.75 * edge_score
        + 0.65 * obp_score
        + 0.45 * pct_score
        + 0.35 * imb_score
        - 0.40 * chase_penalty
    )


def _rule_entry_score(signal, entry_trigger: str) -> float:
    # Compact rule score (0..100) for shadow analysis before hard gating.
    score = 50.0
    if signal.rvi is not None:
        score += max(-8.0, min(18.0, (float(signal.rvi) - 1.0) * 1.8))
    if signal.obp is not None:
        score += max(-10.0, min(14.0, (float(signal.obp) - 0.8) * 30.0))
    if signal.pa is not None:
        score += max(-10.0, min(12.0, float(signal.pa) * 18000.0))
    if signal.spread_pct is not None:
        score -= max(0.0, min(18.0, float(signal.spread_pct) * 1800.0))
    if signal.trade_imbalance is not None:
        ti = float(signal.trade_imbalance)
        if ti < 0.7:
            score -= 10.0
        elif ti > 18.0:
            score -= 6.0
        else:
            score += 3.0
    if signal.cvd_slope_30s is not None:
        score += max(-6.0, min(8.0, float(signal.cvd_slope_30s) * 1500.0))
    if signal.pct_change_60s is not None:
        pct = float(signal.pct_change_60s)
        if pct < 0.006:
            score -= 6.0
        elif pct > 0.03:
            score -= 3.0
        else:
            score += 3.0

    if entry_trigger == "pullback":
        score += 2.0
    elif entry_trigger == "breakout":
        score -= 1.0

    return max(0.0, min(100.0, score))


def _load_segment_insights_rules(path: str) -> dict[str, dict[str, float]]:
    with open(path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    top = payload.get("top_insights", []) if isinstance(payload, dict) else []
    out: dict[str, dict[str, float]] = {}
    for row in top:
        if not isinstance(row, dict):
            continue
        feature = str(row.get("feature", "")).strip()
        effect = row.get("effect_size")
        band = row.get("recommended_band_q25_q75")
        if not feature or not isinstance(band, list) or len(band) < 2:
            continue
        try:
            q25 = float(band[0])
            q75 = float(band[1])
            eff = float(effect if effect is not None else 0.0)
        except (TypeError, ValueError):
            continue
        if q75 < q25:
            q25, q75 = q75, q25
        out[feature] = {"q25": q25, "q75": q75, "effect": eff}
    return out


def _segment_insights_boost(
    signal,
    rules: dict[str, dict[str, float]] | None,
    hour_kst: int,
    max_abs_boost: float,
    runtime_features: dict[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    if not rules:
        return 0.0, {}
    boost = 0.0
    details: dict[str, float] = {}

    # Runtime 매핑 가능 feature만 사용한다.
    live_map: dict[str, float | None] = {
        "ret_1m": float(signal.pct_change_60s) if signal.pct_change_60s is not None else None,
        "hour_kst": float(hour_kst),
    }
    if runtime_features:
        for k, v in runtime_features.items():
            live_map[k] = v
    for feat, live_val in live_map.items():
        if live_val is None:
            continue
        rule = rules.get(feat)
        if not rule:
            continue
        q25 = float(rule.get("q25", 0.0))
        q75 = float(rule.get("q75", 0.0))
        effect = float(rule.get("effect", 0.0))
        direction = 1.0 if effect >= 0 else -1.0
        in_band = q25 <= live_val <= q75
        mag = min(3.0, abs(effect)) * 1.25
        delta = (mag if in_band else -0.6 * mag) * direction
        boost += delta
        details[f"segment_{feat}_delta"] = delta

    boost = max(-max_abs_boost, min(max_abs_boost, boost))
    details["segment_boost_total"] = boost
    return boost, details


def _range_mdd_from_ticks(
    price_ticks: deque[tuple[float, float]],
    lookback_sec: float,
) -> tuple[float | None, float | None]:
    if not price_ticks:
        return None, None
    now_ts = price_ticks[-1][0]
    cutoff = now_ts - lookback_sec
    window_prices = [p for ts, p in price_ticks if ts >= cutoff and p > 0]
    if len(window_prices) < 3:
        return None, None
    pmax = max(window_prices)
    pmin = min(window_prices)
    plast = window_prices[-1]
    range_v = ((pmax - pmin) / plast) if plast > 0 else None
    mdd_v = ((pmin / pmax) - 1.0) if pmax > 0 else None
    return range_v, mdd_v


def _pct_return_lookback(
    price_ticks: deque[tuple[float, float]],
    lookback_sec: float,
) -> float | None:
    if len(price_ticks) < 2:
        return None
    now_ts, now_price = price_ticks[-1]
    if now_price <= 0:
        return None
    cutoff = now_ts - lookback_sec
    base_price = None
    for ts, price in reversed(price_ticks):
        if ts <= cutoff and price > 0:
            base_price = price
            break
    if base_price is None or base_price <= 0:
        return None
    return (now_price - base_price) / base_price


def _vol_z_30m(minute_volumes: deque[float]) -> float | None:
    if len(minute_volumes) < 8:
        return None
    cur = float(minute_volumes[-1])
    win = [float(x) for x in list(minute_volumes)[-30:] if x is not None]
    if not win:
        return None
    mean = sum(win) / len(win)
    if mean <= 0:
        return None
    return (cur - mean) / mean


def _rvi_valley_recovery(
    snapshots: "deque[tuple[float, float, float]]",
    lookback_sec: float = 300.0,
) -> float | None:
    """N초(기본 5분) 내 RVI 최솟값 대비 현재 RVI 회복 배율을 반환한다.
    데이터가 3개 미만이거나 룩백 범위에 값이 없으면 None을 반환한다.
    배율 > 1.0 이면 바닥 대비 회복 중, >= 1.5 이면 강한 반등 신호.
    """
    if len(snapshots) < 5:
        return None
    now_ts = snapshots[-1][0]
    window = [x for x in snapshots if x[0] >= now_ts - lookback_sec]
    if len(window) < 3:
        return None
    min_rvi = min(x[1] for x in window)
    cur_rvi = snapshots[-1][1]
    return cur_rvi / max(min_rvi, 1e-9)


def _vol_ratio_rvi_ok(
    snapshots: "deque[tuple[float, float, float]]",
    current_rvi: float,
    window_sec: float = 60.0,
    min_ratio: float = 3.0,
) -> bool:
    """현재 RVI가 과거 window_sec 구간의 평균 RVI 대비 min_ratio 배 이상이면 True.
    절대적 RVI 임계값 대신 상대적 거래량 폭발을 감지해 pullback 진입 조건의 보조 허용 신호로 사용.
    데이터 부족(< 5개) 시 False 반환.
    """
    if len(snapshots) < 5:
        return False
    now_ts = snapshots[-1][0]
    window = [x for x in snapshots if x[0] >= now_ts - window_sec]
    if len(window) < 3:
        return False
    avg_rvi = sum(x[1] for x in window) / len(window)
    if avg_rvi <= 0:
        return False
    return (current_rvi / avg_rvi) >= min_ratio


def _swing_high_pullback_ok(
    price_ticks: "deque[tuple[float, float]]",
    current_price: float,
    lookback_sec: float = 600.0,
    min_drop_pct: float = 0.015,
    spike_depth_ratio: float = 0.0,
    min_age_sec: float = 0.0,
    min_decline_steps: int = 0,
) -> "float | None":
    """최근 lookback_sec 내 고점(Swing High) 대비 현재가가 min_drop_pct 이상 하락했으면
    그 고점 가격을 반환한다. 조건 미충족 시 None 반환.
    1분봉 스파이크 없이도 서서히 형성된 눌림목을 인식하기 위한 보조 트리거.
    데이터 부족(< 5개) 또는 lookback 내 틱 부족(< 3개) 시 None.

    추가 필터:
    - spike_depth_ratio > 0: lookback 평균 대비 spike_height 비례 최소 낙폭 요구 [P3]
    - min_age_sec > 0: 고점 이후 최소 경과 시간 요구 (1-2분봉 급락 차단) [P5-A]
    - min_decline_steps > 0: 최소 하락 분봉 단계 수 요구 (분봉 누적 눌림목 검증) [P5-B]
    """
    if len(price_ticks) < 5:
        return None
    now_ts = price_ticks[-1][0]
    window = [(ts, p) for ts, p in price_ticks if ts >= now_ts - lookback_sec]
    if len(window) < 3:
        return None
    window_prices = [p for _, p in window]
    swing_high = max(window_prices)
    if swing_high <= 0 or current_price <= 0:
        return None
    drop = (swing_high - current_price) / swing_high
    if drop < min_drop_pct:
        return None

    # [P3] 스파이크 비례 최소 되돌림: lookback 평균 대비 고점 높이에 비례한 낙폭 요구
    if spike_depth_ratio > 0.0:
        avg_price = sum(window_prices) / len(window_prices)
        spike_height = (swing_high - avg_price) / swing_high  # e.g. 0.07 = 7%
        if spike_height > 0:
            ratio_required_abs = swing_high * spike_height * spike_depth_ratio
            drop_abs = swing_high - current_price
            if drop_abs < ratio_required_abs:
                return None

    # [P5] 분봉 누적 눌림목 검증: 고점 발생 타임스탬프 탐색
    swing_high_ts: float = max(window, key=lambda x: x[1])[0]

    # [P5-A] 고점 이후 최소 경과 시간 (1-2분봉 급락 차단)
    if min_age_sec > 0 and (now_ts - swing_high_ts) < min_age_sec:
        return None

    # [P5-B] 분봉 단계 수: 고점 이후 60초 구간별 하락 구간 카운트
    if min_decline_steps > 0:
        post_high = [(ts, p) for ts, p in price_ticks if ts >= swing_high_ts]
        steps = 0
        t = swing_high_ts
        while t < now_ts:
            seg = [p for ts, p in post_high if t <= ts < t + 60.0]
            if len(seg) >= 2 and seg[0] > seg[-1]:
                steps += 1
            t += 60.0
        if steps < min_decline_steps:
            return None

    return swing_high


def _price_bottom_recovery(
    price_ticks: "deque[tuple[float, float]]",
    current_price: float,
    lookback_sec: float = 60.0,
    min_recovery_pct: float = 0.003,
) -> bool:
    """최근 lookback_sec 내 최저가(바닥) 대비 현재가가 min_recovery_pct 이상 상승했으면 True.
    눌림 이후 실제 반등이 시작됐음을 확인하는 Ah-ha point 감지.
    데이터 부족(< 5개) 또는 lookback 내 틱 부족(< 3개) 시 False.
    """
    if len(price_ticks) < 5:
        return False
    now_ts = price_ticks[-1][0]
    window_prices = [p for ts, p in price_ticks if ts >= now_ts - lookback_sec]
    if len(window_prices) < 3:
        return False
    bottom = min(window_prices)
    if bottom <= 0:
        return False
    recovery = (current_price - bottom) / bottom
    return recovery >= min_recovery_pct


def _vol_acceleration_ok(
    rvi_snapshots: "deque[tuple[float, float, float]]",
    window_sec: float = 180.0,
    min_steps: int = 3,
) -> bool:
    """최근 window_sec를 3등분한 구간별 평균 RVI가 단조 증가하면 True.
    단순 고거래량이 아닌 '점점 몰리는 중'임을 감지.
    rvi_snapshots: deque of (ts, rvi, ...) tuples.
    """
    if window_sec <= 0 or len(rvi_snapshots) < min_steps * 3:
        return False
    now_ts = rvi_snapshots[-1][0]
    cutoff = now_ts - window_sec
    window = [(ts, snap[1]) for snap in rvi_snapshots if (ts := snap[0]) >= cutoff and snap[1] is not None]
    if len(window) < min_steps * 3:
        return False
    third = len(window) // 3
    early_avg = sum(v for _, v in window[:third]) / third
    mid_avg = sum(v for _, v in window[third: third * 2]) / third
    late_avg = sum(v for _, v in window[third * 2:]) / max(len(window) - third * 2, 1)
    return early_avg < mid_avg < late_avg


def _price_momentum_ok(
    price_ticks: "deque[tuple[float, float]]",
    current_price: float,
    short_sec: float = 30.0,
    long_sec: float = 90.0,
) -> bool:
    """price_long_ago < price_short_ago < current_price 이면 True.
    잠깐의 1틱 반등이 아닌 연속 상승 모멘텀을 확인.
    short_sec, long_sec 이전의 첫 틱 가격을 비교.
    """
    if short_sec <= 0 or long_sec <= 0 or current_price <= 0:
        return False
    if len(price_ticks) < 5:
        return False
    now_ts = price_ticks[-1][0]
    # short_sec 이전 가격
    short_ticks = [p for ts, p in price_ticks if ts <= now_ts - short_sec]
    long_ticks = [p for ts, p in price_ticks if ts <= now_ts - long_sec]
    if not short_ticks or not long_ticks:
        return False
    price_short_ago = short_ticks[-1]
    price_long_ago = long_ticks[-1]
    return price_long_ago < price_short_ago < current_price


def _vol_exhaustion_ok(
    rvi_snapshots: "deque[tuple[float, float, float]]",
    price_ticks: "deque[tuple[float, float]]",
    current_price: float,
    window_sec: float = 180.0,
    min_peak_ratio: float = 3.0,
    max_dist_pct: float = 0.015,
) -> bool:
    """바닥 거래량 폭발(패닉셀 소진) 감지.
    - 최근 window_sec 안에서 peak RVI가 배경 RVI(창 이전 동일 길이 구간)의 min_peak_ratio배 이상
    - 현재가가 해당 창의 최저가 대비 max_dist_pct 이내 (바닥 근방)
    BIO/TRUST 타입: 급락 + 거래량 폭발 후 가격 안정화 순간을 감지.
    """
    if window_sec <= 0 or min_peak_ratio <= 0 or current_price <= 0:
        return False
    if len(rvi_snapshots) < 5 or len(price_ticks) < 5:
        return False
    now_ts = rvi_snapshots[-1][0]
    # 현재 창 RVI
    window_rvi = [snap[1] for snap in rvi_snapshots if snap[0] >= now_ts - window_sec and snap[1] is not None]
    if len(window_rvi) < 3:
        return False
    peak_rvi = max(window_rvi)
    # 배경 RVI: 창 이전 동일 길이 구간의 평균
    bg_rvi = [snap[1] for snap in rvi_snapshots if now_ts - 2 * window_sec <= snap[0] < now_ts - window_sec and snap[1] is not None]
    if not bg_rvi:
        # 배경 데이터 부족 시 창 평균의 절반을 배경으로 간주 (보수적)
        bg_avg = sum(window_rvi) / len(window_rvi) / max(min_peak_ratio, 1.0)
    else:
        bg_avg = sum(bg_rvi) / len(bg_rvi)
    if bg_avg <= 0:
        return False
    # peak RVI가 배경 대비 min_peak_ratio배 이상인지 확인
    if peak_rvi < bg_avg * min_peak_ratio:
        return False
    # 현재가가 창 내 최저가 근방인지 확인
    window_prices = [p for ts, p in price_ticks if ts >= now_ts - window_sec]
    if not window_prices:
        return False
    low_price = min(window_prices)
    if low_price <= 0:
        return False
    dist = (current_price - low_price) / low_price
    return 0.0 <= dist <= max_dist_pct


def _cvd_slope_reversal_ok(
    cvd_slope_history: "deque[tuple[float, float]]",
    window_sec: float = 60.0,
) -> bool:
    """window_sec 내에서 cvd_slope_30s가 음수→양수로 전환됐으면 True.
    바닥에서 매도세가 소진되고 매수 압력이 증가하는 시점을 감지.
    최신 slope가 양수이고, 직전 구간에 음수 slope가 있었을 때 발동.
    데이터 부족(< 3개) 또는 최신 slope 음수 시 False.
    """
    if len(cvd_slope_history) < 3:
        return False
    now_ts = cvd_slope_history[-1][0]
    recent = [(ts, s) for ts, s in cvd_slope_history if ts >= now_ts - window_sec]
    if len(recent) < 3:
        return False
    current_slope = recent[-1][1]
    if current_slope <= 0:
        return False
    prev_slopes = [s for _, s in recent[:-2]]
    return any(s < 0 for s in prev_slopes)


def _read_new_monitor_sell_events(
    monitor_log_path: str, cursor: int
) -> tuple[int, list[dict]]:
    events: list[dict] = []
    if not os.path.exists(monitor_log_path):
        return cursor, events
    with open(monitor_log_path, "r", encoding="utf-8") as f:
        f.seek(cursor)
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("status") == "sell_sent" and row.get("market"):
                events.append(row)
        return f.tell(), events


_LOG_ROTATE_BYTES: int = 50 * 1024 * 1024  # 50 MB — 초과 시 .prev로 rotate


def _rotate_if_needed(path: str) -> None:
    """파일 크기가 _LOG_ROTATE_BYTES 초과 시 .prev로 rename 후 새 파일 생성.
    .prev가 이미 있으면 덮어쓴다 (최대 2세대 보존).
    """
    try:
        if os.path.exists(path) and os.path.getsize(path) >= _LOG_ROTATE_BYTES:
            prev_path = path + ".prev"
            os.replace(path, prev_path)
    except OSError:
        pass


async def log_event(path: str, payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=True)

    def _write() -> None:
        _rotate_if_needed(path)
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            # iCloud Drive 일시 단절 / TTY 장치 해제 등 OS 레벨 I/O 오류.
            # 로그 유실은 감수하되 메인 루프 크래시는 방지한다.
            pass

    try:
        await asyncio.to_thread(_write)
    except OSError:
        pass


async def ensure_log_file(path: str) -> None:
    def _touch() -> None:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8"):
                pass
        except OSError:
            pass

    try:
        await asyncio.to_thread(_touch)
    except OSError:
        pass


async def log_error(path: str, context: str, err: Exception) -> None:
    await log_event(
        path,
        {
            "ts": time.time(),
            "context": context,
            "error": str(err),
        },
    )


async def _log_cleanup_loop(log_dir: str, keep: int = 5, interval_sec: float = 3600.0) -> None:
    """1시간마다 log_dir 내 ml_entry_dataset_*.csv 파일을 최신 keep개만 보존.
    과거 모델 훈련 임시 파일이 누적되어 디스크를 채우는 것을 방지한다.
    """
    while True:
        try:
            await asyncio.sleep(interval_sec)
            def _cleanup() -> int:
                import glob as _glob
                files = sorted(_glob.glob(os.path.join(log_dir, "ml_entry_dataset_*.csv")))
                to_delete = files[:-keep] if len(files) > keep else []
                for f in to_delete:
                    try:
                        os.remove(f)
                    except OSError:
                        pass
                return len(to_delete)

            deleted = await asyncio.to_thread(_cleanup)
            if deleted:
                print(f"[LogCleanup] ml_entry_dataset 오래된 파일 {deleted}개 정리", flush=True)
        except asyncio.CancelledError:
            break
        except Exception:
            pass


async def select_active_markets(
    rest_repo: UpbitRestRepository,
    limit: int,
    min_krw_volume: float,
    min_change_rate: float,
) -> list[str]:
    markets = await rest_repo.get_markets()
    krw_markets = [m.market for m in markets if m.market.startswith("KRW-")]
    tickers = await rest_repo.get_tickers(krw_markets)
    sorted_markets = sorted(
        tickers,
        key=lambda x: (
            float(x.signed_change_rate) if x.signed_change_rate is not None else -999.0,
            float(x.acc_trade_price_24h),
        ),
        reverse=True,
    )
    result = []
    for t in sorted_markets:
        if float(t.acc_trade_price_24h) < min_krw_volume:
            continue
        if t.signed_change_rate is not None and t.signed_change_rate < min_change_rate:
            continue
        result.append(t.market)
        if len(result) >= limit:
            break
    if "KRW-BTC" not in result:
        result.insert(0, "KRW-BTC")
    if len(result) > limit:
        result = result[:limit]
    return result


async def snapshot_market_ranks(
    rest_repo: UpbitRestRepository,
    limit: int,
    min_krw_volume: float,
    min_change_rate: float,
    subscribed_markets: set[str] | None = None,
) -> list[dict]:
    markets = await rest_repo.get_markets()
    krw_markets = [m.market for m in markets if m.market.startswith("KRW-")]
    tickers = await rest_repo.get_tickers(krw_markets)
    filtered = []
    for t in tickers:
        if float(t.acc_trade_price_24h) < min_krw_volume:
            continue
        if t.signed_change_rate is not None and t.signed_change_rate < min_change_rate:
            continue
        filtered.append(t)
    filtered.sort(
        key=lambda x: (
            float(x.signed_change_rate) if x.signed_change_rate is not None else -999.0,
            float(x.acc_trade_price_24h),
        ),
        reverse=True,
    )
    rows: list[dict] = []
    for i, t in enumerate(filtered[:limit], start=1):
        rows.append(
            {
                "rank": i,
                "market": t.market,
                "signed_change_rate": t.signed_change_rate,
                "acc_trade_price_24h": t.acc_trade_price_24h,
                "subscribed": t.market in (subscribed_markets or set()),
            }
        )
    return rows


async def refresh_markets_loop(
    rest_repo: UpbitRestRepository,
    store: ActiveMarketStore,
    interval_sec: float,
    limit: int,
    min_krw_volume: float,
    min_change_rate: float,
    error_log_path: str,
    market_change_rate_cache: dict | None = None,  # [2026-04-29 v3] per-market 24h 변화율 캐시
) -> None:
    while True:
        try:
            markets = await select_active_markets(
                rest_repo,
                limit=limit,
                min_krw_volume=min_krw_volume,
                min_change_rate=min_change_rate,
            )
            await store.set(markets)
            rank_limit = min(20, limit)
            ranked = await snapshot_market_ranks(
                rest_repo=rest_repo,
                limit=rank_limit,
                min_krw_volume=min_krw_volume,
                min_change_rate=min_change_rate,
                subscribed_markets=set(markets),
            )
            # top1 24h 변동률 저장 (레짐 감지용)
            if ranked:
                top1_rate = float(ranked[0].get("signed_change_rate") or 0.0)
                await store.set_top1_change_rate(top1_rate)
            # [2026-04-17] 전체 KRW 마켓 24h 변동률 기준 순위 저장 (CoinProfileResolver 입력)
            try:
                full_ranked = await snapshot_market_ranks(
                    rest_repo=rest_repo,
                    limit=300,  # KRW 마켓 전수 포괄
                    min_krw_volume=min_krw_volume,
                    min_change_rate=-999.0,  # 하락 코인도 포함해 Cold 대역 판정 가능
                    subscribed_markets=set(markets),
                )
                ordered_markets = [
                    str(row["market"]) for row in full_ranked if row.get("market")
                ]
                if ordered_markets:
                    await store.set_ranks(ordered_markets)
                # [2026-04-29 v3] per-market 24h 변화율 캐시 업데이트 (급등 종목 감지용)
                if market_change_rate_cache is not None:
                    for row in full_ranked:
                        mkt_key = str(row.get("market") or "")
                        rate_val = float(row.get("signed_change_rate") or 0.0)
                        if mkt_key:
                            market_change_rate_cache[mkt_key] = rate_val
            except Exception:
                pass
            await log_event(
                error_log_path,
                {"ts": time.time(), "context": "market_rank", "top": ranked},
            )
            rank_line = " ".join(
                "{}:{}({:+.2f}%){}".format(
                    row["rank"],
                    row["market"],
                    (row["signed_change_rate"] or 0.0) * 100.0,
                    "*" if row["subscribed"] else "",
                )
                for row in ranked[:10]
            )
            print(
                "[UpbitAgent] rank_by_change top{}/watch_limit={} subscribed={} :: {}".format(
                    rank_limit,
                    limit,
                    len(markets),
                    rank_line if rank_line else "n/a",
                ),
                flush=True,
            )
        except Exception as err:
            await log_error(error_log_path, "refresh_markets_loop", err)
        await asyncio.sleep(interval_sec)


async def refresh_minute_volumes_loop(
    rest_repo: UpbitRestRepository,
    store: ActiveMarketStore,
    data_service: MarketDataService,
    error_log_path: str,
) -> None:
    while True:
        markets = await store.get()
        for market in markets:
            try:
                candles = await rest_repo.get_minute_candles(market, unit=1, count=1)
                if not candles:
                    continue
                volume = float(candles[0].candle_acc_trade_volume)
                state = data_service.get_state(market)
                state.minute_volumes.append(volume)
            except Exception as err:
                await log_error(error_log_path, "refresh_minute_volumes_loop", err)
        await asyncio.sleep(60)


def _trade_tick_ts_sec(timestamp_ms: int | None, fallback_ts: float) -> float:
    if not timestamp_ms:
        return fallback_ts
    return float(timestamp_ms) / 1000.0


async def backfill_market_state(
    rest_repo: UpbitRestRepository,
    data_service: MarketDataService,
    market: str,
    rvi_window_minutes: int,
    pa_window_sec: int,
    trade_window_sec: int,
    # [2026-04-17] 시동 시 3시간 분봉 백필 — pullback_swing_lookback_sec=10800 워밍업 제거
    backfill_lookback_minutes: int = 185,
    backfill_ticks_per_minute: int = 3,
) -> dict[str, int]:
    state = data_service.get_state(market)
    now_ts = time.time()
    stats = {"candles": 0, "trades": 0, "orderbook": 0, "price_ticks_seeded": 0}

    # [2026-04-17] 백필 lookback을 3시간치로 확장 — _recent_high_price()가 재시작 즉시 유효
    lookback_min = max(rvi_window_minutes + 1, int(backfill_lookback_minutes))
    need_candles = (
        len(state.minute_volumes) < rvi_window_minutes + 1
        or len(state.price_ticks) < 10
    )
    if need_candles:
        candles = await rest_repo.get_minute_candles(
            market, unit=1, count=lookback_min
        )
        for candle in reversed(candles):
            state.minute_volumes.append(float(candle.candle_acc_trade_volume))
        if len(state.price_ticks) < 10:
            # [2026-04-17] 분봉당 high/close/low 3포인트 주입 — 3시간 고점/저점 즉시 가시화
            ordered = list(reversed(candles))  # 오래된 -> 최신
            ticks_per_min = max(1, min(3, int(backfill_ticks_per_minute)))
            seeded = 0
            for idx, candle in enumerate(ordered):
                # candle.timestamp는 업비트가 제공하는 unix ms (종료 시점)
                base_ts = (
                    float(candle.timestamp) / 1000.0
                    if candle.timestamp
                    else now_ts - (len(ordered) - idx) * 60.0
                )
                # 분봉 시작점 (60초 전)을 기준으로 10s/30s/50s 오프셋 주입
                minute_start = base_ts - 60.0
                if ticks_per_min >= 1 and candle.high_price and candle.high_price > 0:
                    state.price_ticks.append((minute_start + 10, float(candle.high_price)))
                    seeded += 1
                if ticks_per_min >= 2 and candle.trade_price and candle.trade_price > 0:
                    state.price_ticks.append((minute_start + 30, float(candle.trade_price)))
                    seeded += 1
                if ticks_per_min >= 3 and candle.low_price and candle.low_price > 0:
                    state.price_ticks.append((minute_start + 50, float(candle.low_price)))
                    seeded += 1
                # 분봉만으로는 high/low 순서가 실제와 다를 수 있으나,
                # _recent_high_price()는 max(), pullback depth는 고점-저점 비율만
                # 사용하므로 time-ordering은 무관. 다만 price_ticks는 시간 정렬된
                # deque여야 정상 작동하므로 minute_start 기준으로 단조 증가 유지.
            stats["price_ticks_seeded"] = seeded
        stats["candles"] = len(candles)

    # Backfill recent trades so PA/trade imbalance can work right after startup.
    needed_trade_ticks = max(30, trade_window_sec * 4, pa_window_sec * 4)
    if len(state.recent_trades) < 10 or len(state.price_ticks) < 5:
        trades = await rest_repo.get_trade_ticks(market, count=min(200, needed_trade_ticks))
        for tick in reversed(trades):
            ts = _trade_tick_ts_sec(tick.timestamp, now_ts)
            ask_bid = tick.ask_bid or "BID"
            vol = float(tick.trade_volume)
            price = float(tick.trade_price)
            if vol > 0:
                state.recent_trades.append((ts, ask_bid, vol))
            if price > 0:
                state.price_ticks.append((ts, price))
        stats["trades"] = len(trades)

    if state.orderbook is None:
        orderbooks = await rest_repo.get_orderbook([market])
        if orderbooks:
            payload = dict(orderbooks[0])
            if "market" not in payload and "code" in payload:
                payload["market"] = payload["code"]
            state.orderbook = Orderbook.model_validate(payload)
            stats["orderbook"] = 1

    # [2026-04-17] data_gap clear 방지:
    # last_ticker_ts/last_trade_ts를 과거 tick 시각이 아닌 현재 시각(now_ts)으로 고정.
    # 이유: run_ticker_consumer는 (now - last_ticker_ts) > data_gap_sec(=5s)일 때
    # price_ticks.clear()를 호출하는데, 백필 직후 웹소켓 첫 ticker가 5초 이상
    # 지연되면 백필한 555포인트가 모두 삭제되는 문제가 있었음.
    # now_ts로 설정하면 백필 완료 시점 기준 5초 카운트가 시작되어,
    # 첫 실거래 tick이 합리적인 시간 내 도착하는 한 시드가 보존됨.
    if state.price_ticks:
        state.last_ticker_ts = now_ts
    if state.recent_trades:
        state.last_trade_ts = now_ts
    if state.orderbook is not None:
        state.last_orderbook_ts = now_ts

    return stats


async def bootstrap_new_markets_loop(
    rest_repo: UpbitRestRepository,
    store: ActiveMarketStore,
    data_service: MarketDataService,
    error_log_path: str,
    rvi_window_minutes: int,
    pa_window_sec: int,
    trade_window_sec: int,
    interval_sec: float = 5.0,
    # [2026-04-17] 시동 시 3시간 분봉 백필 파라미터
    backfill_lookback_minutes: int = 185,
    backfill_concurrency: int = 8,
    backfill_ticks_per_minute: int = 3,
) -> None:
    bootstrapped: set[str] = set()
    # [2026-04-17] 업비트 market data rate limit 10req/s 안전 마진
    sem = asyncio.Semaphore(max(1, int(backfill_concurrency)))

    async def _bootstrap_one(market: str) -> None:
        if market in bootstrapped:
            return
        async with sem:
            try:
                stats = await backfill_market_state(
                    rest_repo=rest_repo,
                    data_service=data_service,
                    market=market,
                    rvi_window_minutes=rvi_window_minutes,
                    pa_window_sec=pa_window_sec,
                    trade_window_sec=trade_window_sec,
                    backfill_lookback_minutes=backfill_lookback_minutes,
                    backfill_ticks_per_minute=backfill_ticks_per_minute,
                )
                bootstrapped.add(market)
                await log_event(
                    error_log_path,
                    {
                        "ts": time.time(),
                        "context": "bootstrap_market",
                        "market": market,
                        "stats": stats,
                    },
                )
            except Exception as err:
                await log_error(error_log_path, f"bootstrap_market:{market}", err)

    while True:
        markets = await store.get()
        pending = [m for m in markets if m not in bootstrapped]
        if pending:
            await asyncio.gather(*[_bootstrap_one(m) for m in pending])
        await asyncio.sleep(interval_sec)


async def _resolve_allocation_krw(
    rest_repo: UpbitRestRepository,
    allocation_ratio: float | None,
    allocation_krw: float | None,
    allocation_reserve_ratio: float = 0.99,
) -> float | None:
    if allocation_krw is not None:
        return max(0.0, allocation_krw)
    if allocation_ratio is None:
        return None
    accounts = await rest_repo.get_accounts()
    for acc in accounts:
        if acc.currency == "KRW":
            try:
                balance = float(acc.balance)
            except ValueError:
                return None
            # Keep a small reserve for fees/locked KRW drift to avoid frequent
            # insufficient_funds_bid rejects while still allocating nearly all capital.
            reserve_ratio = max(0.90, min(1.0, float(allocation_reserve_ratio)))
            alloc_ratio = max(0.0, min(1.0, allocation_ratio))
            return max(0.0, balance * alloc_ratio * reserve_ratio)
    return None


async def refresh_allocation_loop(
    rest_repo: UpbitRestRepository,
    execution_service: ExecutionService,
    allocation_ratio: float,
    allocation_reserve_ratio: float,
    error_log_path: str,
    interval_sec: float = 5.0,
    min_change_krw: float = 3_000.0,
) -> None:
    last_applied = execution_service.max_position_krw()
    while True:
        try:
            allocation = await _resolve_allocation_krw(
                rest_repo=rest_repo,
                allocation_ratio=allocation_ratio,
                allocation_krw=None,
                allocation_reserve_ratio=allocation_reserve_ratio,
            )
            if allocation is not None and abs(allocation - last_applied) >= min_change_krw:
                execution_service.update_max_position_krw(allocation)
                last_applied = allocation
                await log_event(
                    error_log_path,
                    {
                        "ts": time.time(),
                        "context": "allocation_refreshed",
                        "allocation_krw": allocation,
                    },
                )
        except Exception as err:
            await log_error(error_log_path, "allocation_refresh", err)
        await asyncio.sleep(interval_sec)


async def bootstrap_positions_from_accounts(
    rest_repo: UpbitRestRepository,
    position_manager: PositionManager,
    min_notional_krw: float,
) -> list[dict]:
    accounts = await rest_repo.get_accounts()
    loaded: list[dict] = []
    for acc in accounts:
        if acc.currency == "KRW":
            continue
        try:
            qty = float(acc.balance)
            avg_buy = float(acc.avg_buy_price or "0")
        except ValueError:
            continue
        if qty <= 0 or avg_buy <= 0:
            continue
        notional = qty * avg_buy
        if notional < min_notional_krw:
            continue
        market = f"KRW-{acc.currency}"
        position_manager.open(market, qty, avg_buy)
        loaded.append(
            {
                "market": market,
                "qty": qty,
                "avg_buy": avg_buy,
                "notional_krw": notional,
            }
        )
    return loaded


async def reconcile_positions_with_accounts_loop(
    rest_repo: UpbitRestRepository,
    position_manager: PositionManager,
    min_notional_krw: float,
    error_log_path: str,
    interval_sec: float = 3.0,
) -> None:
    while True:
        try:
            accounts = await rest_repo.get_accounts()
            held_markets: set[str] = set()
            for acc in accounts:
                if acc.currency == "KRW":
                    continue
                try:
                    qty = float(acc.balance) + float(acc.locked or "0")
                    avg_buy = float(acc.avg_buy_price or "0")
                except ValueError:
                    continue
                if qty <= 0 or avg_buy <= 0:
                    continue
                if (qty * avg_buy) < min_notional_krw:
                    continue
                held_markets.add(f"KRW-{acc.currency}")

            for pos in position_manager.all_positions():
                if pos.market in held_markets:
                    continue
                # Keep in-process positions aligned with account state when
                # monitor or manual actions close them outside this process.
                position_manager.close(pos.market)
                await log_event(
                    error_log_path,
                    {
                        "ts": time.time(),
                        "context": "position_reconciled_closed",
                        "market": pos.market,
                    },
                )
        except Exception as err:
            await log_error(error_log_path, "position_reconcile", err)
        await asyncio.sleep(interval_sec)


async def run_agent(overrides: dict | None = None) -> None:
    settings = load_settings()
    if overrides:
        settings = settings.model_copy(update=overrides)
    sector_map = load_sector_map(settings.sector_map_path)
    print("[UpbitAgent] starting... (dry_run={})".format(settings.dry_run), flush=True)
    print(
        (
            "[UpbitAgent] thresholds "
            "zone1=({:.3f},{:.3f}) zone2=({:.3f},{:.3f}) zone3_block={:.3f} "
            "rvi>={:.2f} pa>{:.6f} obp>={:.2f} best_share>={:.3f} spread<={:.4f} trade_imbalance>={:.2f} "
            "imbalance_cap={:.2f} "
            "arm(enabled={} rvi>={:.2f} chg>={:.3f} imb>={:.2f} expire={}s breakout={}s+{:.3f} "
            "confirm_rvi=[{:.2f},{:.2f}] dyn_confirm(enabled={} low_vol={:.3f} high_vol={:.3f} low_mult={:.2f} high_mult={:.2f}) "
            "confirm_obp>={:.2f} confirm_pa>={:.6f} confirm_imb>={:.2f} "
            "confirm_pct60=[{:.3f},{:.3f}] max_chase<={:.3f} buy_share=[{:.2f},{:.2f}] hold_ticks>={} "
            "trace_top_n={} fast_lane(enabled={} top_n={} rvi_mult={:.2f} obp_mult={:.2f} imb_mult={:.2f} pct60>={:.3f} spread<={:.4f}) "
            "stale_trade_fallback={} stale_grace={} force_resub={}s top_stale_n={} top_stale_cd={}s) "
            "entry(mode={} maker_ttl={}s requote={} fallback={} fallback_spread<={:.4f} bid_buffer={:.4f} "
            "ioc_retry={} pullback_ioc_retry={} cooldown={}s ioc_fail_block={}x/{}s) "
            "sector_pair(enabled={} shadow_only={} map={} leader>={:.3f} laggard<={:.3f} cvd10>={:.3f}) "
            "pullback(mode={} enabled={} spike_min>={:.3f} ratio={:.2f}~{:.2f} spread<={:.4f} "
            "cvd10>={:.3f} cvd_slope>={:.4f} pa>={:.6f} pct60>={:.3f} wait={}s) "
            "internal_exit={}"
        ).format(
            settings.zone1_min_pct,
            settings.zone1_max_pct,
            settings.zone2_min_pct,
            settings.zone2_max_pct,
            settings.zone3_block_pct,
            settings.rvi_threshold,
            settings.pa_min,
            settings.obp_threshold,
            settings.obp_best_share_min,
            settings.max_spread_pct,
            settings.trade_imbalance_threshold,
            settings.trade_imbalance_cap,
            settings.spike_arm_enabled,
            settings.spike_arm_rvi_min,
            settings.spike_arm_change_min_pct,
            settings.spike_arm_trade_imbalance_min,
            int(settings.spike_arm_expire_sec),
            int(settings.spike_confirm_breakout_lookback_sec),
            settings.spike_confirm_breakout_buffer_pct,
            settings.spike_confirm_rvi_min,
            settings.spike_confirm_rvi_max,
            settings.spike_confirm_rvi_dynamic_enabled,
            settings.spike_confirm_rvi_dynamic_low_vol_pct,
            settings.spike_confirm_rvi_dynamic_high_vol_pct,
            settings.spike_confirm_rvi_dynamic_low_mult,
            settings.spike_confirm_rvi_dynamic_high_mult,
            settings.spike_confirm_obp_min,
            settings.spike_confirm_pa_min,
            settings.spike_confirm_trade_imbalance_min,
            settings.spike_confirm_pct_change_60s_min,
            settings.spike_confirm_pct_change_60s_max,
            settings.spike_confirm_max_chase_pct,
            settings.spike_confirm_buy_share_min,
            settings.spike_confirm_buy_share_max,
            settings.spike_confirm_hold_ticks,
            settings.spike_confirm_trace_top_n,
            settings.fast_lane_enabled,
            settings.fast_lane_top_n,
            settings.fast_lane_rvi_mult,
            settings.fast_lane_obp_mult,
            settings.fast_lane_imbalance_mult,
            settings.fast_lane_pct_change_min,
            settings.fast_lane_max_spread_pct,
            settings.stale_trade_fallback_enabled,
            settings.spike_confirm_stale_trade_grace_ticks,
            settings.force_resubscribe_sec,
            settings.top_rank_stale_resubscribe_n,
            settings.top_rank_stale_resubscribe_cooldown_sec,
            settings.entry_order_mode,
            settings.maker_first_ttl_sec,
            settings.maker_first_requote_count,
            settings.maker_first_fallback_enabled,
            settings.maker_first_fallback_max_spread_pct,
            settings.bid_fee_buffer_pct,
            settings.ioc_retry_count,
            settings.pullback_ioc_retry_count,
            settings.market_entry_cooldown_sec,
            settings.ioc_fail_block_count,
            settings.ioc_fail_block_sec,
            settings.sector_pair_enabled,
            settings.sector_pair_shadow_only,
            settings.sector_map_path,
            settings.sector_leader_min_pct_60s,
            settings.sector_laggard_max_pct_60s,
            settings.sector_pair_cvd10_min,
            settings.strategy_mode,
            settings.pullback_shadow_enabled,
            settings.pullback_spike_min_pct,
            settings.pullback_min_ratio,
            settings.pullback_max_ratio,
            settings.pullback_max_spread_pct,
            settings.pullback_confirm_cvd10_min,
            settings.pullback_confirm_cvd_slope_min,
            settings.pullback_entry_pa_min,
            settings.pullback_entry_pct_change_60s_min,
            int(settings.pullback_max_wait_sec),
            settings.internal_exit_enabled,
        ),
        flush=True,
    )
    if not settings.access_key or not settings.secret_key:
        print(
            "[UpbitAgent] missing UPBIT_ACCESS_KEY/UPBIT_SECRET_KEY. exiting.",
            flush=True,
        )
        return
    os.makedirs(settings.log_dir, exist_ok=True)
    log_path = os.path.join(settings.log_dir, "trades.jsonl")
    error_log_path = os.path.join(settings.log_dir, "errors.jsonl")
    decision_log_path = os.path.join(settings.log_dir, "decisions.jsonl")
    spike_log_path = os.path.join(settings.log_dir, "spikes.jsonl")
    monitor_log_path = os.path.join("Monitoring_agent", "logs", "monitor_events.jsonl")
    await ensure_log_file(log_path)
    await ensure_log_file(error_log_path)
    await ensure_log_file(decision_log_path)
    await ensure_log_file(spike_log_path)
    ai_gate_model: AIGatePredictor | None = None
    segment_model: SegmentModelPredictor | None = None
    segment_insights_rules: dict[str, dict[str, float]] | None = None
    ai_allowed_triggers = {
        t.strip()
        for t in str(getattr(settings, "ai_gate_allowed_triggers", "breakout,pullback")).split(",")
        if t.strip()
    }
    segment_model_allowed_triggers = {
        t.strip()
        for t in str(getattr(settings, "segment_model_allowed_triggers", "pullback")).split(",")
        if t.strip()
    }
    if getattr(settings, "ai_gate_enabled", False):
        try:
            ai_gate_model = AIGatePredictor.load(str(settings.ai_gate_model_path))
            print(
                "[UpbitAgent] ai_gate enabled shadow_only={} threshold={} model={} invert={} rec_threshold={}".format(
                    bool(getattr(settings, "ai_gate_shadow_only", True)),
                    float(getattr(settings, "ai_gate_threshold", 0.5)),
                    settings.ai_gate_model_path,
                    ai_gate_model.invert_score,
                    ai_gate_model.recommended_threshold,
                ),
                flush=True,
            )
        except Exception as err:
            print(
                f"[UpbitAgent] ai_gate disabled (load failed): {err}",
                flush=True,
            )
            ai_gate_model = None
    if bool(getattr(settings, "segment_model_gate_enabled", False)):
        try:
            segment_model = SegmentModelPredictor.load(str(getattr(settings, "segment_model_path", "")))
            gate_mode = str(getattr(settings, "segment_model_gate_mode", "shadow")).lower()
            if gate_mode not in {"shadow", "soft", "hard"}:
                gate_mode = "shadow"
            print(
                "[UpbitAgent] segment_model_gate enabled mode={} threshold={} model={} label={} features={}".format(
                    gate_mode,
                    float(getattr(settings, "segment_model_threshold", 0.55)),
                    getattr(settings, "segment_model_path", ""),
                    segment_model.label_col,
                    len(segment_model.features),
                ),
                flush=True,
            )
        except Exception as err:
            print(f"[UpbitAgent] segment_model_gate disabled (load failed): {err}", flush=True)
            segment_model = None
    if bool(getattr(settings, "segment_insights_enabled", False)):
        try:
            segment_insights_rules = _load_segment_insights_rules(
                str(getattr(settings, "segment_insights_path", "upbit_agent_v6/logs/segment_feature_insights.json"))
            )
            print(
                "[UpbitAgent] segment_insights enabled rules={} path={} max_boost={}".format(
                    len(segment_insights_rules),
                    getattr(settings, "segment_insights_path", ""),
                    float(getattr(settings, "segment_insights_max_boost", 8.0)),
                ),
                flush=True,
            )
        except Exception as err:
            print(f"[UpbitAgent] segment_insights disabled (load failed): {err}", flush=True)
            segment_insights_rules = None

    rate_limiter = TokenBucket(settings.max_rps, settings.token_bucket_capacity)
    timeout = aiohttp.ClientTimeout(total=settings.rest_timeout_sec)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        rest_repo = UpbitRestRepository(
            base_url=settings.rest_url,
            access_key=settings.access_key,
            secret_key=settings.secret_key,
            rate_limiter=rate_limiter,
            session=session,
            max_retries=settings.max_retries,
            retry_backoff_sec=settings.retry_backoff_sec,
        )
        allocation_ratio = None
        allocation_krw = None
        allocation_reserve_ratio = float(getattr(settings, "allocation_reserve_ratio", 0.99))
        show_balance = False
        if overrides:
            allocation_ratio = overrides.get("allocation_ratio")
            allocation_krw = overrides.get("allocation_krw")
            if overrides.get("allocation_reserve_ratio") is not None:
                allocation_reserve_ratio = float(overrides.get("allocation_reserve_ratio"))
            show_balance = bool(overrides.get("show_balance", False))
        if show_balance and allocation_ratio is None and allocation_krw is None:
            # If balance is requested without explicit allocation, default to
            # account-based allocation so available KRW is fully utilized.
            allocation_ratio = 1.0
        if allocation_ratio is not None or allocation_krw is not None or show_balance:
            try:
                accounts = await rest_repo.get_accounts()
                krw_balance = None
                for acc in accounts:
                    if acc.currency == "KRW":
                        krw_balance = float(acc.balance)
                        break
                if krw_balance is not None:
                    print("[UpbitAgent] KRW balance={:.0f}".format(krw_balance), flush=True)
                    await log_event(
                        error_log_path,
                        {
                            "ts": time.time(),
                            "context": "balance",
                            "krw_balance": krw_balance,
                        },
                    )
                allocation = await _resolve_allocation_krw(
                    rest_repo,
                    allocation_ratio,
                    allocation_krw,
                    allocation_reserve_ratio=allocation_reserve_ratio,
                )
                if allocation is not None:
                    settings = settings.model_copy(update={"max_position_krw": allocation})
                    print(
                        "[UpbitAgent] allocation_krw set to {:.0f}".format(allocation),
                        flush=True,
                    )
            except Exception as err:
                await log_error(
                    os.path.join(settings.log_dir, "errors.jsonl"),
                    "balance_fetch",
                    err,
                )
                print(
                    "[UpbitAgent] private authentication failed during balance check: {}".format(
                        str(err)
                    ),
                    flush=True,
                )
        ticker_queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        orderbook_queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        trade_queue: asyncio.Queue = asyncio.Queue(maxsize=3000)

        streamer = UpbitStreamer(
            ws_url=settings.ws_public_url,
            ticker_queue=ticker_queue,
            orderbook_queue=orderbook_queue,
            trade_queue=trade_queue,
            reconnect_backoff_sec=settings.reconnect_backoff_sec,
            stale_timeout_sec=settings.ws_stale_timeout_sec,
        )

        market_store = ActiveMarketStore()
        await market_store.set(settings.ticker_markets)
        # [2026-04-17] Coin Profile Adaptive Resolver (Hybrid 3축 분류)
        coin_profile_resolver = CoinProfileResolver(
            ttl_sec=float(getattr(settings, "coin_profile_cache_ttl_sec", 60.0))
        )
        coin_profile_adaptive_enabled = bool(
            getattr(settings, "coin_profile_adaptive_enabled", True)
        )
        data_service = MarketDataService(
            rest_repo=rest_repo,
            ticker_queue=ticker_queue,
            orderbook_queue=orderbook_queue,
            trade_queue=trade_queue,
            rvi_window=settings.rvi_window_minutes,
            data_gap_sec=settings.data_gap_sec,
        )
        signal_service = SignalService(
            rvi_window=settings.rvi_window_minutes,
            rvi_threshold=settings.rvi_threshold,
            pa_window_sec=settings.pa_window_sec,
            pa_min=settings.pa_min,
            obp_best_depth=settings.obp_best_depth,
            obp_best_weight=settings.obp_best_weight,
            obp_best_share_min=settings.obp_best_share_min,
            max_spread_pct=settings.max_spread_pct,
            trade_window_sec=settings.trade_window_sec,
            trade_imbalance_threshold=settings.trade_imbalance_threshold,
            trade_imbalance_cap=settings.trade_imbalance_cap,
            obp_threshold=settings.obp_threshold,
            intra_rvi_min_elapsed_sec=settings.spike_arm_intra_rvi_elapsed_min_sec,
            rvi_ladder_enabled=getattr(settings, "rvi_ladder_enabled", False),
            rvi_ladder_trigger_mult=getattr(settings, "rvi_ladder_trigger_mult", 10.0),
            rvi_ladder_step1_mult=getattr(settings, "rvi_ladder_step1_mult", 3.0),
            rvi_ladder_step2_mult=getattr(settings, "rvi_ladder_step2_mult", 1.8),
            rvi_ladder_step3_mult=getattr(settings, "rvi_ladder_step3_mult", 1.6),
            rvi_ladder_step4_mult=getattr(settings, "rvi_ladder_step4_mult", 1.4),
            rvi_ladder_step5_mult=getattr(settings, "rvi_ladder_step5_mult", 1.2),
            rvi_ladder_min_elapsed_sec=getattr(settings, "rvi_ladder_min_elapsed_sec", 5.0),
        )
        risk_service = RiskService(
            RiskFilters(
                btc_drop_block_pct_1m=settings.btc_drop_block_pct_1m,
                btc_kill_pct_1m=settings.btc_kill_switch_pct_1m,
                btc_trend_block_pct_5m=getattr(settings, "btc_trend_block_pct_5m", 0.0),
                btc_trend_block_pct_15m=getattr(settings, "btc_trend_block_pct_15m", 0.0),
            )
        )
        metrics = MetricsTracker()
        exporter = PrometheusExporter(settings.prometheus_port) if settings.prometheus_enabled else None
        if exporter:
            try:
                exporter.start()
            except OSError as err:
                await log_error(
                    os.path.join(settings.log_dir, "errors.jsonl"),
                    "prometheus_start",
                    err,
                )
                exporter = None
        order_manager = OrderManager(
            rest_repo=rest_repo,
            order_timeout_sec=settings.order_timeout_sec,
            fat_finger_max_notional_krw=settings.fat_finger_max_notional_krw,
            fat_finger_max_qty=settings.fat_finger_max_qty,
            max_orders_per_minute=settings.max_orders_per_minute,
            min_notional_krw=settings.min_notional_krw,
            metrics=metrics,
            exporter=exporter,
            dry_run=settings.dry_run,
        )
        position_manager = PositionManager(take_profit_pct=settings.take_profit_pct)
        try:
            boot_positions = await bootstrap_positions_from_accounts(
                rest_repo=rest_repo,
                position_manager=position_manager,
                min_notional_krw=settings.min_notional_krw,
            )
            if boot_positions:
                print(
                    "[UpbitAgent] restored positions from account: {}".format(
                        ", ".join(
                            "{}(qty={:.8f},avg={:.0f})".format(
                                p["market"], p["qty"], p["avg_buy"]
                            )
                            for p in boot_positions[:5]
                        )
                    ),
                    flush=True,
                )
                await log_event(
                    error_log_path,
                    {
                        "ts": time.time(),
                        "context": "positions_restored",
                        "count": len(boot_positions),
                        "positions": boot_positions[:20],
                    },
                )
        except Exception as err:
            await log_error(error_log_path, "positions_restore", err)
        execution_service = ExecutionService(
            order_manager=order_manager,
            position_manager=position_manager,
            risk_service=risk_service,
            max_position_krw=settings.max_position_krw,
            max_slippage_pct=settings.max_slippage_pct,
            max_open_positions=settings.max_open_positions,
            entry_order_mode=settings.entry_order_mode,
            maker_first_ttl_sec=settings.maker_first_ttl_sec,
            maker_first_requote_count=settings.maker_first_requote_count,
            maker_first_fallback_enabled=settings.maker_first_fallback_enabled,
            maker_first_fallback_max_spread_pct=settings.maker_first_fallback_max_spread_pct,
            bid_fee_buffer_pct=settings.bid_fee_buffer_pct,
            market_entry_cooldown_sec=settings.market_entry_cooldown_sec,
            ioc_retry_count=settings.ioc_retry_count,
            pullback_ioc_retry_count=settings.pullback_ioc_retry_count,
            ioc_fail_block_count=settings.ioc_fail_block_count,
            ioc_fail_block_sec=settings.ioc_fail_block_sec,
            max_entry_notional_krw=settings.fat_finger_max_notional_krw,
            insufficient_funds_block_sec=settings.insufficient_funds_block_sec,
            pullback_limit_offset_pct=settings.pullback_limit_offset_pct,
            pullback_limit_timeout_sec=settings.pullback_limit_timeout_sec,
        )

        # [2026-04-29 v3] market_change_rate_24h를 TaskGroup 이전에 초기화 (refresh_markets_loop 참조)
        market_change_rate_24h: dict[str, float] = {}

        async with asyncio.TaskGroup() as tg:
            tg.create_task(streamer.run())
            tg.create_task(data_service.run_ticker_consumer())
            tg.create_task(data_service.run_orderbook_consumer())
            tg.create_task(data_service.run_trade_consumer())
            tg.create_task(
                refresh_markets_loop(
                    rest_repo,
                    market_store,
                    interval_sec=30,
                    limit=settings.dynamic_market_limit,
                    min_krw_volume=settings.min_krw_volume_24h,
                    min_change_rate=settings.min_change_rate,
                    error_log_path=error_log_path,
                    market_change_rate_cache=market_change_rate_24h,
                )
            )
            tg.create_task(
                refresh_minute_volumes_loop(
                    rest_repo, market_store, data_service, error_log_path
                )
            )
            tg.create_task(
                bootstrap_new_markets_loop(
                    rest_repo=rest_repo,
                    store=market_store,
                    data_service=data_service,
                    error_log_path=error_log_path,
                    rvi_window_minutes=settings.rvi_window_minutes,
                    pa_window_sec=settings.pa_window_sec,
                    trade_window_sec=settings.trade_window_sec,
                    # [2026-04-17] 3시간 분봉 백필 확장
                    backfill_lookback_minutes=int(
                        getattr(settings, "backfill_lookback_minutes", 185)
                    ),
                    backfill_concurrency=int(
                        getattr(settings, "backfill_concurrency", 8)
                    ),
                    backfill_ticks_per_minute=int(
                        getattr(settings, "backfill_ticks_per_minute", 3)
                    ),
                )
            )
            tg.create_task(
                reconcile_positions_with_accounts_loop(
                    rest_repo=rest_repo,
                    position_manager=position_manager,
                    min_notional_krw=settings.min_notional_krw,
                    error_log_path=error_log_path,
                    interval_sec=3.0,
                )
            )
            if allocation_ratio is not None and allocation_krw is None:
                tg.create_task(
                    refresh_allocation_loop(
                        rest_repo=rest_repo,
                        execution_service=execution_service,
                        allocation_ratio=max(0.0, min(1.0, allocation_ratio)),
                        allocation_reserve_ratio=max(
                            0.90, min(1.0, allocation_reserve_ratio)
                        ),
                        error_log_path=error_log_path,
                    )
                )

            # [2026-04-15] 로그 디렉토리 주기적 정리 태스크 (ml_entry_dataset 최신 5개 외 삭제)
            tg.create_task(_log_cleanup_loop(settings.log_dir))

            last_markets: list[str] = []
            kill_switch_logged = False
            last_debug_ts = 0.0
            last_console_ts = 0.0
            recent_entry_reasons: deque[tuple[float, str]] = deque(maxlen=20000)
            armed_spikes: dict[str, ArmedSpike] = {}
            pullback_states: dict[str, PullbackShadowState] = {}
            breakout_confirm_streak: dict[str, int] = {}
            last_entry_reason_by_market: dict[str, str] = {}
            last_input_state_by_market: dict[str, str] = {}
            loop_counter = 0
            scan_loop_count = 0
            scan_market_count = 0
            scan_market_counter: Counter[str] = Counter()
            sector_pct_cache: dict[str, float] = {}
            last_data_recovery_ts = 0.0
            last_force_resubscribe_ts = 0.0
            last_top_rank_stale_resubscribe_ts = 0.0
            top_rank_stale_streak_by_market: dict[str, int] = {}
            market_loss_streak: dict[str, int] = {}
            market_loss_cooldown_until: dict[str, float] = {}
            market_tp_cooldown_until: dict[str, float] = {}
            # [2026-04-29 v3] 재진입 쿨다운: 청산 후 N초간 동일 종목 재진입 금지 (WIN/LOSS 무관)
            market_reentry_cooldown_until: dict[str, float] = {}
            # [2026-04-29 v3] 당일 동일 종목 진입 횟수 추적 (자정 리셋)
            market_daily_entry_count: dict[str, int] = {}
            market_daily_entry_date: str = ""
            # market_change_rate_24h: TaskGroup 진입 전 상위 스코프에서 이미 초기화됨
            market_cvd_slope_history: dict[str, deque] = {}
            # [2026-04-30] 코인별 지표 히스토리 (Relative 지표 계산용, deque maxlen=300 ≈ 5분)
            from collections import defaultdict as _dfl_agent
            market_indicator_history: dict[str, dict] = _dfl_agent(lambda: {
                "cvd_10s":   deque(maxlen=300),
                "cvd_slope": deque(maxlen=300),
                "pa":        deque(maxlen=300),
                "rvi_spike": deque(maxlen=50),   # 스파이크 발동 시점 RVI만 기록
            })
            # [2026-04-30] 연속 SL 쿨다운 — 동일 코인 연속 SL N회 → 장기 재진입 차단
            market_sl_streak: dict[str, int] = {}
            market_sl_streak_cooldown_until: dict[str, float] = {}
            market_cvd_slope_miss_streak: dict[str, int] = {}  # [2026-04-27] per-market cvd_slope_missing 연속 횟수
            segment_model_force_shadow = False
            segment_model_rollback_armed_ts = 0.0
            segment_model_recent_sells: deque[tuple[float, float, str, float]] = deque(maxlen=2000)
            monitor_log_cursor = (
                os.path.getsize(monitor_log_path) if os.path.exists(monitor_log_path) else 0
            )
            last_monitor_poll_ts = 0.0
            loss_block_scenarios: set[str] = set()
            loss_block_hours: set[int] = set()
            last_loss_block_refresh_ts = 0.0
            last_ai_gate_refresh_ts = 0.0
            last_ai_gate_mtime: float = (
                os.path.getmtime(str(settings.ai_gate_model_path))
                if getattr(settings, "ai_gate_enabled", False)
                and os.path.exists(str(settings.ai_gate_model_path))
                else 0.0
            )
            last_segment_model_refresh_ts = 0.0
            last_segment_model_mtime: float = (
                os.path.getmtime(str(getattr(settings, "segment_model_path", "")))
                if bool(getattr(settings, "segment_model_gate_enabled", False))
                and os.path.exists(str(getattr(settings, "segment_model_path", "")))
                else 0.0
            )
            # ── SC10 MTF 추세 진입 채널 상태 ──────────────────────────────────
            sc10_mtf_cache: dict[str, SC10MTFState] = {}   # market → MTF 상태
            sc10_last_entry_ts: dict[str, float] = {}      # market → 마지막 SC10 진입 ts
            last_sc10_mtf_refresh_ts: float = 0.0          # 마지막 MTF 갱신 ts
            sc10_allowed_hours: set[int] = set()
            _sc10_hours_raw = str(getattr(settings, "sc10_allowed_hours", "1,2,4,6,9,10,11,14,15,16,18"))
            for _h in _sc10_hours_raw.split(","):
                try:
                    _hv = int(_h.strip())
                    if 0 <= _hv <= 23:
                        sc10_allowed_hours.add(_hv)
                except (ValueError, TypeError):
                    pass
            # ── SC10 동적 파라미터 (best_sc10_params.json hot-reload) ──────────
            _sc10_params_path = str(
                os.path.join(os.path.dirname(__file__), "..", "upbit_agent_v6", "config", "best_sc10_params.json")
            )
            _sc10_params_path = os.path.normpath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "best_sc10_params.json")
            )
            sc10_dyn_params: dict = {}
            last_sc10_params_refresh_ts: float = 0.0
            last_sc10_params_mtime: float = 0.0
            try:
                if os.path.exists(_sc10_params_path):
                    sc10_dyn_params = json.loads(open(_sc10_params_path, encoding="utf-8").read())
                    last_sc10_params_mtime = os.path.getmtime(_sc10_params_path)
                    print(
                        f"[UpbitAgent][SC10] best_sc10_params 로드: "
                        f"source={sc10_dyn_params.get('source_scenario','?')} "
                        f"n={sc10_dyn_params.get('sample_n','?')} "
                        f"EV={sc10_dyn_params.get('shadow_ev_per_trade','?')}원/건",
                        flush=True,
                    )
            except Exception as _e:
                print(f"[UpbitAgent][SC10] best_sc10_params 로드 실패: {_e}", flush=True)
            while True:
                loop_start = time.monotonic()
                markets = await market_store.get()
                if not markets:
                    markets = list(settings.ticker_markets)
                market_set = set(markets)
                market_rank_map = {m: i + 1 for i, m in enumerate(markets)}
                armed_spikes = {
                    market: arm for market, arm in armed_spikes.items() if market in market_set
                }
                pullback_states = {
                    market: pb for market, pb in pullback_states.items() if market in market_set
                }
                breakout_confirm_streak = {
                    market: c for market, c in breakout_confirm_streak.items() if market in market_set
                }
                market_cvd_slope_miss_streak = {
                    market: c for market, c in market_cvd_slope_miss_streak.items() if market in market_set
                }
                sector_pct_cache = {
                    market: pct for market, pct in sector_pct_cache.items() if market in market_set
                }
                if markets != last_markets:
                    await streamer.update_markets(markets)
                    last_markets = list(markets)
                    await log_event(
                        error_log_path,
                        {
                            "ts": time.time(),
                            "context": "market_update",
                            "count": len(markets),
                            "sample": markets[:5],
                        },
                    )
                now_ts = time.time()
                # [2026-04-29 v3] 당일 진입 카운트 자정 리셋
                _today_str = time.strftime("%Y-%m-%d", time.localtime(now_ts))
                if _today_str != market_daily_entry_date:
                    market_daily_entry_count.clear()
                    market_daily_entry_date = _today_str
                if settings.loss_cooldown_enabled and now_ts - last_monitor_poll_ts >= 1.0:
                    last_monitor_poll_ts = now_ts
                    monitor_log_cursor, new_sell_events = await asyncio.to_thread(
                        _read_new_monitor_sell_events, monitor_log_path, monitor_log_cursor
                    )
                    for ev in new_sell_events:
                        market_ev = str(ev.get("market"))
                        pnl_pct = float(ev.get("pnl_pct") or 0.0)
                        sold_ts = float(ev.get("ts") or now_ts)
                        drawdown_pct = float(ev.get("drawdown_pct") or 0.0)
                        reason_ev = str(ev.get("reason") or "unknown")
                        segment_model_recent_sells.append((sold_ts, pnl_pct, reason_ev, drawdown_pct))
                        # [2026-04-24] TP cooldown: take_profit 청산 후 30분 동일 코인 재진입 차단.
                        #   HOLO류 TP 직후 고점 재진입 → 손실 패턴 구조적 방어.
                        if reason_ev == "take_profit":
                            _tp_cd_sec = 1800.0  # 30분
                            market_tp_cooldown_until[market_ev] = max(
                                market_tp_cooldown_until.get(market_ev, 0.0),
                                sold_ts + _tp_cd_sec,
                            )
                            await log_event(
                                error_log_path,
                                {
                                    "ts": time.time(),
                                    "context": "tp_cooldown_armed",
                                    "market": market_ev,
                                    "pnl_pct": pnl_pct,
                                    "cooldown_until": market_tp_cooldown_until[market_ev],
                                },
                            )
                        # [2026-04-29 v3] 재진입 쿨다운: WIN/LOSS 무관 청산 후 N초간 동일 종목 재진입 금지
                        _reentry_cd = float(getattr(settings, "market_reentry_cooldown_sec", 0.0))
                        if _reentry_cd > 0:
                            market_reentry_cooldown_until[market_ev] = max(
                                market_reentry_cooldown_until.get(market_ev, 0.0),
                                sold_ts + _reentry_cd,
                            )
                        # [2026-04-30] 연속 SL 쿨다운: 동일 코인 연속 SL N회 → 장기 재진입 차단
                        _sl_streak_enabled = bool(getattr(settings, "market_sl_streak_cooldown_enabled", False))
                        _sl_streak_cnt = int(getattr(settings, "market_sl_streak_count", 2))
                        _sl_streak_sec = float(getattr(settings, "market_sl_streak_cooldown_sec", 14400.0))
                        if reason_ev == "stop_loss":
                            market_sl_streak[market_ev] = market_sl_streak.get(market_ev, 0) + 1
                            if _sl_streak_enabled and market_sl_streak[market_ev] >= _sl_streak_cnt:
                                market_sl_streak_cooldown_until[market_ev] = max(
                                    market_sl_streak_cooldown_until.get(market_ev, 0.0),
                                    sold_ts + _sl_streak_sec,
                                )
                                await log_event(
                                    error_log_path,
                                    {
                                        "ts": time.time(),
                                        "context": "sl_streak_cooldown_armed",
                                        "market": market_ev,
                                        "sl_streak": market_sl_streak[market_ev],
                                        "cooldown_until": market_sl_streak_cooldown_until[market_ev],
                                    },
                                )
                        else:
                            # TP 또는 time_stop → SL streak 리셋
                            market_sl_streak[market_ev] = 0
                        win_reset = float(getattr(settings, "loss_cooldown_max_win_reset", 0.0))
                        if pnl_pct >= win_reset:
                            market_loss_streak[market_ev] = 0
                            market_loss_cooldown_until.pop(market_ev, None)
                            continue
                        if pnl_pct >= 0:
                            # [2026-04-23] 소승(0 <= pnl < win_reset)은 loss streak 증가 안 함.
                            #   win_reset=0.02 미만이지만 양수 이익인 거래가 쿨다운 오발동하던 버그 수정.
                            continue
                        market_loss_streak[market_ev] = market_loss_streak.get(market_ev, 0) + 1
                        streak_req = max(1, int(settings.loss_cooldown_loss_streak))
                        if market_loss_streak[market_ev] >= streak_req:
                            cooldown_until = sold_ts + max(0.0, float(settings.loss_cooldown_sec))
                            prev_until = market_loss_cooldown_until.get(market_ev, 0.0)
                            market_loss_cooldown_until[market_ev] = max(prev_until, cooldown_until)
                            await log_event(
                                error_log_path,
                                {
                                    "ts": time.time(),
                                    "context": "loss_cooldown_armed",
                                    "market": market_ev,
                                    "loss_streak": market_loss_streak[market_ev],
                                    "pnl_pct": pnl_pct,
                                    "cooldown_until": market_loss_cooldown_until[market_ev],
                                },
                            )
                    if (
                        segment_model is not None
                        and bool(getattr(settings, "segment_model_rollback_enabled", True))
                        and not segment_model_force_shadow
                    ):
                        window_sec = max(60.0, float(getattr(settings, "segment_model_rollback_window_sec", 21600.0)))
                        min_sells = max(3, int(getattr(settings, "segment_model_rollback_min_sells", 8)))
                        min_net = float(getattr(settings, "segment_model_rollback_net_pnl_pct_min", -0.03))
                        min_stop_loss_ratio = float(
                            getattr(settings, "segment_model_rollback_stop_loss_ratio_min", 0.75)
                        )
                        max_dd_pct = float(getattr(settings, "segment_model_rollback_max_drawdown_pct", 0.08))
                        recent = [x for x in segment_model_recent_sells if (now_ts - x[0]) <= window_sec]
                        if len(recent) >= min_sells:
                            net_pnl = sum(x[1] for x in recent)
                            stop_loss_ratio = sum(1 for x in recent if x[2] == "stop_loss") / len(recent)
                            worst_drawdown = min((x[3] for x in recent), default=0.0)
                            if (
                                net_pnl <= min_net
                                and stop_loss_ratio >= min_stop_loss_ratio
                                and worst_drawdown <= -abs(max_dd_pct)
                            ):
                                segment_model_force_shadow = True
                                segment_model_rollback_armed_ts = now_ts
                                await log_event(
                                    error_log_path,
                                    {
                                        "ts": now_ts,
                                        "context": "segment_model_auto_rollback_to_shadow",
                                        "window_sec": window_sec,
                                        "sells": len(recent),
                                        "net_pnl_pct_sum": net_pnl,
                                        "stop_loss_ratio": stop_loss_ratio,
                                        "worst_drawdown_pct": worst_drawdown,
                                        "thresholds": {
                                            "min_net_pnl_pct_sum": min_net,
                                            "min_stop_loss_ratio": min_stop_loss_ratio,
                                            "max_drawdown_pct": -abs(max_dd_pct),
                                        },
                                    },
                                )
                if now_ts - last_force_resubscribe_ts >= settings.force_resubscribe_sec:
                    try:
                        await streamer.update_markets(markets)
                        last_force_resubscribe_ts = now_ts
                        await log_event(
                            error_log_path,
                            {
                                "ts": now_ts,
                                "context": "force_resubscribe",
                                "count": len(markets),
                            },
                        )
                    except Exception as err:
                        await log_error(error_log_path, "force_resubscribe", err)
                last_ws_ts = streamer.last_message_ts()
                if (
                    last_ws_ts
                    and time.time() - last_ws_ts
                    > settings.ws_stale_timeout_sec * 2
                ):
                    await log_event(
                        error_log_path,
                        {"ts": time.time(), "context": "ws_reconnect"},
                    )
                    await streamer.reconnect()
                btc_state = data_service.get_state("KRW-BTC")
                risk_service.update_btc(btc_state)
                if risk_service.kill_switch:
                    if not kill_switch_logged:
                        await log_event(
                            error_log_path,
                            {"ts": time.time(), "context": "kill_switch", "event": "triggered"},
                        )
                        kill_switch_logged = True
                    prices = {}
                    for market in markets:
                        state = data_service.get_state(market)
                        if state.price_ticks:
                            prices[market] = state.price_ticks[-1][1]
                    await execution_service.liquidate_all(prices)
                    await asyncio.sleep(1)
                    continue
                zone_params = {
                    "zone1_min": settings.zone1_min_pct,
                    "zone1_max": settings.zone1_max_pct,
                    "zone2_min": settings.zone2_min_pct,
                    "zone2_max": settings.zone2_max_pct,
                    "zone3_block": settings.zone3_block_pct,
                }
                loop_counter += 1
                scan_loop_count += 1
                if (
                    getattr(settings, "loss_regression_block_enabled", False)
                    and time.time() - last_loss_block_refresh_ts
                    >= max(1.0, float(getattr(settings, "loss_regression_block_refresh_sec", 300.0)))
                ):
                    loss_block_scenarios, loss_block_hours = _load_loss_regression_blocks(
                        str(getattr(settings, "loss_regression_block_path", ""))
                    )
                    last_loss_block_refresh_ts = time.time()
                # ── AI Gate 모델 핫리로드 (30분마다 mtime 체크, 변경 시 즉시 교체) ──
                if (
                    getattr(settings, "ai_gate_enabled", False)
                    and ai_gate_model is not None
                    and time.time() - last_ai_gate_refresh_ts >= 300.0
                ):
                    last_ai_gate_refresh_ts = time.time()
                    _ai_model_path = str(settings.ai_gate_model_path)
                    try:
                        _new_mtime = os.path.getmtime(_ai_model_path)
                        if _new_mtime > last_ai_gate_mtime:
                            _new_model = AIGatePredictor.load(_ai_model_path)
                            ai_gate_model = _new_model
                            last_ai_gate_mtime = _new_mtime
                            print(
                                "[UpbitAgent] ai_gate_model hot-reloaded: "
                                f"auc=? threshold={getattr(settings, 'ai_gate_threshold', 0.5)} "
                                f"rec_threshold={ai_gate_model.recommended_threshold}",
                                flush=True,
                            )
                            await log_event(
                                error_log_path,
                                {
                                    "ts": time.time(),
                                    "context": "ai_gate_hot_reload",
                                    "rec_threshold": ai_gate_model.recommended_threshold,
                                    "mtime": _new_mtime,
                                },
                            )
                    except Exception as _e:
                        print(f"[UpbitAgent] ai_gate_model hot-reload failed: {_e}", flush=True)
                # ── Segment 모델 핫리로드 (5분마다 mtime 체크) ──
                if (
                    bool(getattr(settings, "segment_model_gate_enabled", False))
                    and segment_model is not None
                    and time.time() - last_segment_model_refresh_ts >= 300.0
                ):
                    last_segment_model_refresh_ts = time.time()
                    _seg_path = str(getattr(settings, "segment_model_path", ""))
                    try:
                        _new_seg_mtime = os.path.getmtime(_seg_path)
                        if _new_seg_mtime > last_segment_model_mtime:
                            _new_seg = SegmentModelPredictor.load(_seg_path)
                            segment_model = _new_seg
                            last_segment_model_mtime = _new_seg_mtime
                            print(
                                f"[UpbitAgent] segment_model hot-reloaded: features={len(segment_model.features)}",
                                flush=True,
                            )
                    except Exception as _e:
                        print(f"[UpbitAgent] segment_model hot-reload failed: {_e}", flush=True)
                # ── SC10 동적 파라미터 hot-reload (5분마다 mtime 체크) ──────────
                if time.time() - last_sc10_params_refresh_ts >= 300.0:
                    last_sc10_params_refresh_ts = time.time()
                    try:
                        if os.path.exists(_sc10_params_path):
                            _new_sc10_mtime = os.path.getmtime(_sc10_params_path)
                            if _new_sc10_mtime > last_sc10_params_mtime:
                                _new_sc10_params = json.loads(
                                    open(_sc10_params_path, encoding="utf-8").read()
                                )
                                sc10_dyn_params = _new_sc10_params
                                last_sc10_params_mtime = _new_sc10_mtime
                                print(
                                    f"[UpbitAgent][SC10] best_sc10_params hot-reloaded: "
                                    f"source={sc10_dyn_params.get('source_scenario','?')} "
                                    f"n={sc10_dyn_params.get('sample_n','?')} "
                                    f"EV={sc10_dyn_params.get('shadow_ev_per_trade','?')}원/건",
                                    flush=True,
                                )
                    except Exception as _e:
                        print(f"[UpbitAgent][SC10] best_sc10_params hot-reload failed: {_e}", flush=True)

                # ── SC10 MTF 캐시 갱신 (60초마다) ───────────────────────────────
                _sc10_enabled = bool(getattr(settings, "sc10_enabled", False))
                _sc10_refresh_interval = float(getattr(settings, "sc10_mtf_refresh_interval_sec", 60.0))
                if (
                    _sc10_enabled
                    and time.time() - last_sc10_mtf_refresh_ts >= _sc10_refresh_interval
                ):
                    last_sc10_mtf_refresh_ts = time.time()
                    _sc10_updated = 0
                    for _m in markets:
                        try:
                            # Upbit 1h 캔들 5개 조회
                            # ── Rate limit 보호: candle 요청 간 0.15s 대기 (50마켓×0.15s=7.5s 소요) ──
                            await asyncio.sleep(0.15)
                            _candles = await rest_repo.get_minute_candles(_m, unit=60, count=6)
                            if not _candles or len(_candles) < 2:
                                continue
                            # 완성된 봉 기준 (인덱스 1~5, 인덱스0=현재 미완성)
                            # MinuteCandle은 Pydantic 모델 (extra=allow) → getattr로 접근
                            _closed = list(reversed(_candles[1:6]))  # 오래된→최신 순
                            _highs = [float(getattr(c, "high_price", 0) or 0) for c in _closed]
                            _last_close = float(getattr(_candles[1], "trade_price", 0) or 0)
                            _prev_close = float(getattr(_candles[2], "trade_price", 0) or 0) if len(_candles) >= 3 else _last_close
                            _pct_1h = (_last_close - _prev_close) / _prev_close if _prev_close > 0 else 0.0
                            # is_higher_high_5h: 고점이 단조증가 여부 (오래된→최신)
                            _is_hh5h = int(all(_highs[i] < _highs[i + 1] for i in range(len(_highs) - 1))) if len(_highs) >= 2 else 0
                            _state = sc10_mtf_cache.get(_m)
                            if _state is None:
                                _state = SC10MTFState()
                                sc10_mtf_cache[_m] = _state
                            _state.pct_change_1h = _pct_1h
                            _state.is_higher_high_5h = _is_hh5h
                            _state.last_updated_ts = time.time()
                            _state.has_data = True
                            _sc10_updated += 1
                        except Exception as _e:
                            pass  # 개별 실패 무시
                    if _sc10_updated > 0:
                        print(
                            f"[UpbitAgent][SC10] MTF 캐시 갱신 완료: {_sc10_updated}/{len(markets)}개",
                            flush=True,
                        )

                data_gap_all_count = 0
                partial_stale_count = 0
                for market in markets:
                    market_rank = market_rank_map.get(market, 9999)
                    trace_confirm = market_rank <= max(0, settings.spike_confirm_trace_top_n)
                    scan_market_count += 1
                    scan_market_counter[market] += 1
                    state = data_service.get_state(market)
                    now_ts = time.time()
                    last_ticker_age = (
                        None if state.last_ticker_ts is None else now_ts - state.last_ticker_ts
                    )
                    last_orderbook_age = (
                        None
                        if state.last_orderbook_ts is None
                        else now_ts - state.last_orderbook_ts
                    )
                    last_trade_age = (
                        None if state.last_trade_ts is None else now_ts - state.last_trade_ts
                    )
                    gap_sec = settings.data_gap_sec
                    if market_rank <= max(0, settings.top_rank_data_gap_n):
                        gap_sec *= max(1.0, settings.top_rank_data_gap_sec_mult)
                    stale_ticker = (
                        state.last_ticker_ts is None
                        or now_ts - state.last_ticker_ts > gap_sec
                    )
                    stale_orderbook = (
                        state.last_orderbook_ts is None
                        or now_ts - state.last_orderbook_ts > gap_sec
                    )
                    stale_trade = (
                        state.last_trade_ts is None
                        or now_ts - state.last_trade_ts > gap_sec
                    )
                    is_top_rank = market_rank <= max(0, settings.top_rank_stale_resubscribe_n)
                    has_any_stale = stale_ticker or stale_orderbook or stale_trade
                    if is_top_rank and has_any_stale:
                        top_rank_stale_streak_by_market[market] = (
                            top_rank_stale_streak_by_market.get(market, 0) + 1
                        )
                    else:
                        top_rank_stale_streak_by_market[market] = 0
                    if (
                        is_top_rank
                        and has_any_stale
                        and top_rank_stale_streak_by_market.get(market, 0) >= 2
                        and now_ts - last_top_rank_stale_resubscribe_ts
                        >= settings.top_rank_stale_resubscribe_cooldown_sec
                    ):
                        try:
                            await streamer.update_markets(markets)
                            last_top_rank_stale_resubscribe_ts = now_ts
                            top_rank_stale_streak_by_market[market] = 0
                            await log_event(
                                error_log_path,
                                {
                                    "ts": now_ts,
                                    "context": "top_rank_stale_resubscribe",
                                    "market": market,
                                    "rank": market_rank,
                                    "stale_streak": top_rank_stale_streak_by_market.get(market, 0),
                                    "stale_ticker": stale_ticker,
                                    "stale_orderbook": stale_orderbook,
                                    "stale_trade": stale_trade,
                                },
                            )
                        except Exception as err:
                            await log_error(error_log_path, "top_rank_stale_resubscribe", err)
                    input_state = "ok"
                    if stale_ticker and stale_orderbook and stale_trade:
                        data_gap_all_count += 1
                        input_state = "data_gap_all"
                    elif not state.price_ticks:
                        input_state = "no_ticks"
                    elif stale_ticker or stale_orderbook or stale_trade:
                        partial_stale_count += 1
                        tags = []
                        if stale_ticker:
                            tags.append("ticker")
                        if stale_orderbook:
                            tags.append("orderbook")
                        if stale_trade:
                            tags.append("trade")
                        input_state = "partial_stale:" + ",".join(tags)
                    prev_input_state = last_input_state_by_market.get(market)
                    input_state_changed = prev_input_state != input_state
                    if input_state_changed:
                        last_input_state_by_market[market] = input_state
                        await log_event(
                            error_log_path,
                            {
                                "ts": time.time(),
                                "context": "signal_input_state",
                                "market": market,
                                "state": input_state,
                                "prev_state": prev_input_state or "init",
                                "last_ticker_age": last_ticker_age,
                                "last_orderbook_age": last_orderbook_age,
                                "last_trade_age": last_trade_age,
                                "gap_sec": gap_sec,
                                "price_ticks": len(state.price_ticks),
                                "recent_trades": len(state.recent_trades),
                            },
                        )
                    if stale_ticker and stale_orderbook and stale_trade:
                        if input_state_changed:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "data_gap",
                                },
                            )
                        continue
                    if not state.price_ticks:
                        if input_state_changed:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "no_ticks",
                                },
                            )
                        continue
                    last_price = state.price_ticks[-1][1]
                    # [2026-04-17] Coin Profile Adaptive — 마켓별 3축 프로필 resolve (60s TTL 캐시)
                    coin_profile_obj: CoinProfile | None = None
                    coin_profile_meta: dict = {}
                    if coin_profile_adaptive_enabled:
                        try:
                            _rank_for_profile = (
                                market_store.get_rank_snapshot().get(market)
                            )
                            coin_profile_obj = coin_profile_resolver.resolve(
                                market=market,
                                rank=_rank_for_profile,
                                price_ticks=state.price_ticks,
                                last_price=last_price,
                            )
                            coin_profile_meta = coin_profile_resolver.describe(market)
                        except Exception:
                            coin_profile_obj = None
                            coin_profile_meta = {}
                    if settings.internal_exit_enabled:
                        try:
                            await execution_service.on_price_update(market, last_price)
                        except Exception as err:
                            await log_error(
                                error_log_path,
                                f"on_price_update:{market}",
                                err,
                            )
                    signal = signal_service.build_signal(market, state, zone_params)
                    ok, reason = signal_service.entry_reason(signal)
                    # rvi_snapshots 갱신 — MTF 바닥 감지용 (5/10/30분 RVI 회복 비교)
                    if signal.rvi is not None and signal.pa is not None:
                        state.rvi_snapshots.append((now_ts, float(signal.rvi), float(signal.pa)))
                    # CVD slope 이력 기록 — 음→양 반전 감지용
                    if market not in market_cvd_slope_history:
                        market_cvd_slope_history[market] = deque(maxlen=150)
                    if signal.cvd_slope_30s is not None:
                        market_cvd_slope_history[market].append((now_ts, signal.cvd_slope_30s))
                    # [2026-04-30] Relative 지표 히스토리 업데이트 (코인별 유동성 정규화용)
                    if signal.cvd_10s is not None:
                        market_indicator_history[market]["cvd_10s"].append(signal.cvd_10s)
                    if signal.cvd_slope_30s is not None:
                        market_indicator_history[market]["cvd_slope"].append(signal.cvd_slope_30s)
                    if signal.pa is not None:
                        market_indicator_history[market]["pa"].append(signal.pa)
                    fast_lane_used = False
                    if (
                        not ok
                        and settings.fast_lane_enabled
                        and market_rank <= max(0, settings.fast_lane_top_n)
                        and signal.zone.should_enter
                    ):
                        fast_rvi_min = settings.rvi_threshold * settings.fast_lane_rvi_mult
                        fast_obp_min = settings.obp_threshold * settings.fast_lane_obp_mult
                        fast_imb_min = (
                            settings.trade_imbalance_threshold * settings.fast_lane_imbalance_mult
                        )
                        fast_spread_max = min(settings.max_spread_pct, settings.fast_lane_max_spread_pct)
                        fast_ok = (
                            signal.rvi is not None
                            and signal.rvi >= fast_rvi_min
                            and signal.pa is not None
                            and signal.pa > max(settings.pa_min, 0.0)
                            and signal.obp is not None
                            and signal.obp >= fast_obp_min
                            and signal.best_share is not None
                            and signal.best_share >= settings.obp_best_share_min
                            and signal.spread_pct is not None
                            and signal.spread_pct <= fast_spread_max
                            and signal.trade_imbalance is not None
                            and signal.trade_imbalance >= fast_imb_min
                            and signal.pct_change_60s is not None
                            and signal.pct_change_60s >= settings.fast_lane_pct_change_min
                        )
                        if fast_ok:
                            ok = True
                            reason = "ok_fast_lane"
                            fast_lane_used = True
                    stale_trade_soft = stale_trade and not stale_ticker and not stale_orderbook
                    if (
                        getattr(settings, "stale_trade_fallback_enabled", True)
                        and stale_trade_soft
                        and reason in {"trade_imbalance_low", "trade_imbalance_missing"}
                    ):
                        ok = True
                        reason = "ok_stale_trade_fallback"
                    pullback_ready = False
                    pullback_entry_ok = False
                    pullback_block_reason = ""
                    pullback_is_swing = False
                    pullback_price_bottom_triggered = False
                    sector_pair_ready = False
                    sector_pair_entry_ok = False
                    sector_pair_block_reason = ""
                    sector_name = sector_of(market, sector_map)
                    if signal.pct_change_60s is not None:
                        sector_pct_cache[market] = signal.pct_change_60s
                    if settings.pullback_shadow_enabled and settings.strategy_mode in (
                        "hybrid",
                        "pullback_shadow",
                        "pullback_only",
                    ):
                        entry_min_ratio = (
                            float(getattr(settings, "pullback_entry_min_ratio", 0.0))
                            if float(getattr(settings, "pullback_entry_min_ratio", 0.0)) > 0
                            else float(settings.pullback_min_ratio)
                        )
                        entry_max_ratio = (
                            float(getattr(settings, "pullback_entry_max_ratio", 0.0))
                            if float(getattr(settings, "pullback_entry_max_ratio", 0.0)) > 0
                            else float(settings.pullback_max_ratio)
                        )
                        ready_ttl_sec = max(
                            0.0, float(getattr(settings, "pullback_ready_ttl_sec", 8.0))
                        )
                        pb = pullback_states.get(market)
                        if pb is None:
                            pb = PullbackShadowState()
                            pullback_states[market] = pb
                        prev_phase = pb.phase
                        _swing_max_wait = float(getattr(settings, "pullback_swing_max_wait_sec", 0.0))
                        _eff_max_wait = (
                            _swing_max_wait
                            if (pb.is_swing_pullback and _swing_max_wait > 0)
                            else settings.pullback_max_wait_sec
                        )
                        timed_out = pb.started_ts > 0 and now_ts - pb.started_ts > _eff_max_wait
                        if timed_out and pb.phase != "IDLE":
                            pb.phase = "IDLE"
                            pb.ready_ts = 0.0
                            pb.pullback_ratio = 0.0
                            pb.is_swing_pullback = False
                            # [2026-04-17] trough/에스컬레이션 상태 리셋 (다음 스파이크 진입 시 재초기화됨)
                            pb.pullback_trough_price = 0.0
                            pb.last_new_low_ts = 0.0
                            pb.tier_escalating = False
                            pb.escalation_started_ts = 0.0
                        # [2026-04-15] 시장 레짐 체크: arm_seed / swing 모두 공유
                        _regime_thr_arm = float(getattr(settings, "pullback_low_regime_threshold", 0.0))
                        _top1_rate_arm = await market_store.get_top1_change_rate()
                        _is_low_regime_arm = _regime_thr_arm > 0 and _top1_rate_arm < _regime_thr_arm
                        _lr_spike_arm_pct = float(getattr(settings, "pullback_low_regime_spike_arm_pct", 0.0))
                        _lr_spike_min_pct = float(getattr(settings, "pullback_low_regime_spike_min_pct", 0.0))
                        _eff_spike_min_pct = (
                            _lr_spike_min_pct
                            if (_is_low_regime_arm and _lr_spike_min_pct > 0)
                            else settings.pullback_spike_min_pct
                        )
                        _eff_spike_arm_rvi = settings.spike_arm_rvi_min  # arm_rvi는 변경 없음
                        # [2026-04-17] Coin Profile override — Spike ARM pct / RVI
                        if coin_profile_obj is not None:
                            _eff_spike_min_pct = float(coin_profile_obj.get("spike_min_pct", _eff_spike_min_pct))
                            _eff_spike_arm_rvi = float(coin_profile_obj.get("spike_arm_rvi_min", _eff_spike_arm_rvi))
                        arm_seed = (
                            signal.pct_change_60s is not None
                            and signal.pct_change_60s >= _eff_spike_min_pct
                            and signal.rvi is not None
                            and signal.rvi >= _eff_spike_arm_rvi
                        )
                        # Swing High 기반 눌림목 감지: 1분봉 스파이크 없이도
                        # 최근 N분 고점 대비 K% 이상 하락했으면 PULLBACK_WAIT로 직진입
                        _swing_high: "float | None" = None
                        _swing_cooldown_sec = float(getattr(settings, "pullback_swing_cooldown_sec", 120.0))
                        _swing_cooled = (now_ts - pb.swing_failed_ts) >= _swing_cooldown_sec
                        if pb.phase == "IDLE" and not arm_seed and _swing_cooled and getattr(
                            settings, "pullback_swing_arm_enabled", False
                        ):
                            # arm_seed 블록에서 계산한 레짐 결과 재사용
                            _is_low_regime = _is_low_regime_arm
                            # [P2] 가격 구간별 swing 최소 낙폭 티어 계산
                            _base_drop = float(getattr(settings, "pullback_swing_min_drop_pct", 0.015))
                            _tier_low_price = float(getattr(settings, "pullback_swing_price_tier_low", 300.0))
                            _tier_mid_price = float(getattr(settings, "pullback_swing_price_tier_mid", 1000.0))
                            _drop_tier_low_cfg = float(getattr(settings, "pullback_swing_min_drop_tier_low", 0.0))
                            # 일반 레짐이면 low_regime_swing_drop_low로 완화
                            _low_regime_drop_low = float(getattr(settings, "pullback_low_regime_swing_drop_low", 0.0))
                            _drop_tier_low = (
                                _low_regime_drop_low
                                if (_is_low_regime and _low_regime_drop_low > 0)
                                else _drop_tier_low_cfg
                            )
                            _drop_tier_mid = float(getattr(settings, "pullback_swing_min_drop_tier_mid", 0.0))
                            # [2026-04-17] Coin Profile override — 프로필별 가격대 swing 최소 낙폭
                            if coin_profile_obj is not None:
                                _drop_tier_low = float(coin_profile_obj.get("swing_min_drop_low", _drop_tier_low))
                                _drop_tier_mid = float(coin_profile_obj.get("swing_min_drop_mid", _drop_tier_mid))
                                _base_drop = float(coin_profile_obj.get("swing_min_drop_default", _base_drop))
                            if last_price < _tier_low_price and _drop_tier_low > 0:
                                _effective_min_drop = max(_base_drop, _drop_tier_low)
                            elif last_price < _tier_mid_price and _drop_tier_mid > 0:
                                _effective_min_drop = max(_base_drop, _drop_tier_mid)
                            else:
                                _effective_min_drop = _base_drop
                            _swing_high = _swing_high_pullback_ok(
                                state.price_ticks,
                                current_price=last_price,
                                lookback_sec=float(getattr(settings, "pullback_swing_lookback_sec", 600.0)),
                                min_drop_pct=_effective_min_drop,
                                spike_depth_ratio=float(getattr(settings, "pullback_swing_spike_depth_ratio", 0.0)),
                                min_age_sec=float(getattr(settings, "pullback_swing_min_age_sec", 0.0)),
                                min_decline_steps=int(getattr(settings, "pullback_swing_min_decline_steps", 0)),
                            )
                        _swing_rvi_min = float(getattr(settings, "pullback_swing_rvi_min", 0.0))
                        # [2026-04-17] Coin Profile override — SWING RVI 임계값
                        if coin_profile_obj is not None:
                            _swing_rvi_min = float(coin_profile_obj.get("swing_rvi_min", _swing_rvi_min))
                        _eff_swing_rvi = _swing_rvi_min if _swing_rvi_min > 0 else settings.rvi_threshold
                        # [2026-04-15] T4: 깊은 하락 시 낮은 RVI로도 ARM 발동 (BIO/TRUST 14-19% 급락 케이스)
                        #   근거: 큰 하락폭 자체가 신뢰도를 높여주므로 RVI 조건을 완화해도 노이즈 위험 낮음
                        _swing_deep_rvi = float(getattr(settings, "pullback_swing_rvi_min_deep", 0.0))
                        if coin_profile_obj is not None:
                            _swing_deep_rvi = float(coin_profile_obj.get("swing_rvi_min_deep", _swing_deep_rvi))
                        _swing_deep_threshold = float(getattr(settings, "pullback_swing_deep_drop_threshold", 0.0))
                        _current_swing_drop = (
                            (_swing_high - last_price) / _swing_high
                            if _swing_high and last_price > 0
                            else 0.0
                        )
                        _eff_swing_rvi_final = (
                            _swing_deep_rvi
                            if (
                                _swing_deep_rvi > 0
                                and _swing_deep_threshold > 0
                                and _current_swing_drop >= _swing_deep_threshold
                            )
                            else _eff_swing_rvi
                        )
                        swing_arm_seed = (
                            _swing_high is not None
                            and signal.rvi is not None
                            and signal.rvi >= _eff_swing_rvi_final
                        )
                        if pb.phase == "IDLE" and arm_seed:
                            pct = max(0.0, signal.pct_change_60s or 0.0)
                            base = last_price / (1.0 + pct) if pct > 0 else last_price
                            pb.phase = "SPIKE_DETECTED"
                            pb.started_ts = now_ts
                            pb.ready_ts = 0.0
                            pb.spike_base_price = base
                            pb.spike_high_price = last_price
                            pb.pullback_ratio = 0.0
                            pb.is_swing_pullback = False
                            # [2026-04-17] trough 초기화: 저점 추적 출발점 = 현재 가격
                            pb.pullback_trough_price = last_price
                            pb.last_new_low_ts = now_ts
                            pb.tier_escalating = False
                            pb.escalation_started_ts = 0.0
                        elif pb.phase == "IDLE" and swing_arm_seed and _swing_high is not None:
                            # 이미 눌림 구간 → PULLBACK_WAIT 직진입
                            sh = _swing_high
                            actual_drop = (sh - last_price) / sh  # e.g. 0.015
                            # [2026-04-17] estimated_leg 2배 버그 수정: sh * drop (= sh - last_price) 로 정정
                            #   기존 (drop × 2) 로 계산 시 depth_pct = 2 × actual_drop 로 뻥튀기되어
                            #   Tier 경계(8/12/20%) 해석이 왜곡되고 pullback_ratio = 0.5 로 포화되었음.
                            #   이제 leg = 실제 낙폭 구간이 되고, pullback_ratio = 1.0 로 포화되므로
                            #   PULLBACK_WAIT 상한을 넘지 않도록 진입 직후 ratio를 min_ratio + 0.01 로 강제 배치.
                            estimated_leg = max(sh * actual_drop, sh * 0.003)
                            pb.spike_high_price = sh
                            pb.spike_base_price = sh - estimated_leg
                            pb.pullback_ratio = max(
                                float(settings.pullback_min_ratio) + 0.01,
                                min(1.0, (sh - last_price) / max(1e-9, estimated_leg)),
                            )
                            pb.phase = "PULLBACK_WAIT"
                            pb.started_ts = now_ts
                            pb.ready_ts = 0.0
                            pb.is_swing_pullback = True
                            pb.last_new_low_ts = now_ts
                            pb.new_low_streak_sec = 0.0
                            pb.tier_escalating = False
                            pb.escalation_started_ts = 0.0
                            # [2026-04-17] trough 초기화: swing 경로도 현재가에서 저점 추적 시작
                            pb.pullback_trough_price = last_price
                        elif pb.phase == "SPIKE_DETECTED":
                            pb.spike_high_price = max(pb.spike_high_price, last_price)
                            # [2026-04-17] BUGFIX: spike_base_price 는 고정 분모로 유지하고
                            #   저점 추적은 pullback_trough_price 로 분리한다.
                            #   기존 버그: base=last 로 갱신 후 ratio = (high-last)/(high-base) = 1.0 고정
                            if (
                                last_price > 0
                                and (pb.pullback_trough_price <= 0 or last_price < pb.pullback_trough_price)
                            ):
                                pb.pullback_trough_price = last_price
                                pb.last_new_low_ts = now_ts
                            leg = max(1e-9, pb.spike_high_price - pb.spike_base_price)
                            pb.pullback_ratio = max(0.0, (pb.spike_high_price - last_price) / leg)
                            if settings.pullback_min_ratio <= pb.pullback_ratio <= settings.pullback_max_ratio:
                                pb.phase = "PULLBACK_WAIT"
                                pb.is_swing_pullback = False
                            elif pb.pullback_ratio > settings.pullback_max_ratio + 0.2:
                                pb.phase = "IDLE"
                                pb.is_swing_pullback = False
                        elif pb.phase == "PULLBACK_WAIT":
                            # [2026-04-17] BUGFIX: 저점 추적은 trough 필드만 갱신, base 는 고정
                            #   prev_trough 는 tier_escalation_start 로그용
                            prev_trough = pb.pullback_trough_price
                            new_low_made = False
                            if (
                                last_price > 0
                                and (pb.pullback_trough_price <= 0 or last_price < pb.pullback_trough_price)
                            ):
                                pb.pullback_trough_price = last_price
                                pb.last_new_low_ts = now_ts
                                new_low_made = True
                            leg = max(1e-9, pb.spike_high_price - pb.spike_base_price)
                            pb.pullback_ratio = max(0.0, (pb.spike_high_price - last_price) / leg)
                            # [2026-04-17] Tier 진화(터닝포인트) 감지 — READY_TO_ENTER 홀드 조건 판정
                            #   "더 깊어질 중"이면 READY로 넘기지 않고 대기. 조건:
                            #   (a) 직전 저점 갱신 후 경과 시간 < 30s (여전히 활발히 새 저점 찍는 중)
                            #   (b) cvd_slope_30s < 0 (매도 모멘텀 지속)
                            #   (c) pct_change_60s < 0 (1분 가격 하락 지속)
                            #   반등 확인(30s 이상 새 저점 없음 + (price_bottom_ok OR cvd_reversal_ok OR vol_exhaustion_ok))
                            #   시점에 tier_escalating=False 로 해제하고 최종 tier로 확정.
                            _escal_hold_sec = (
                                float(coin_profile_obj.get("escalation_hold_max_sec", 180.0))
                                if coin_profile_obj is not None
                                else 180.0
                            )
                            _time_since_low = (
                                now_ts - pb.last_new_low_ts
                                if pb.last_new_low_ts > 0
                                else 999.0
                            )
                            _cvd_slope_val = float(signal.cvd_slope_30s or 0.0)
                            _pct_change_val = float(signal.pct_change_60s or 0.0)
                            _escalating_now = (
                                new_low_made
                                and _cvd_slope_val < 0.0
                                and _pct_change_val < 0.0
                            )
                            if _escalating_now:
                                if not pb.tier_escalating:
                                    pb.escalation_started_ts = now_ts
                                    await log_event(
                                        spike_log_path,
                                        {
                                            "ts": now_ts,
                                            "market": market,
                                            "stage": "tier_escalation_start",
                                            # [2026-04-17] depth/prev_* 필드를 trough 기반으로 정정
                                            "depth_pct": round(
                                                (pb.spike_high_price - pb.pullback_trough_price)
                                                / max(1e-9, pb.spike_high_price),
                                                4,
                                            ),
                                            "prev_trough": prev_trough,
                                            "new_trough": pb.pullback_trough_price,
                                            "spike_base_price": pb.spike_base_price,
                                            "cvd_slope_30s": _cvd_slope_val,
                                            "pct_change_60s": _pct_change_val,
                                        },
                                    )
                                pb.tier_escalating = True
                            elif pb.tier_escalating and _time_since_low >= 30.0:
                                # 30초 이상 저점 갱신 없음 → 진화 구간 종료 후보
                                #   (반등 시그널은 아래 READY 전환 지점에서 재확인)
                                pass
                            # 안전장치: 진화 상태가 너무 오래 지속되면 강제 해제
                            if (
                                pb.tier_escalating
                                and pb.escalation_started_ts > 0
                                and (now_ts - pb.escalation_started_ts) > _escal_hold_sec
                            ):
                                pb.tier_escalating = False
                                pb.escalation_started_ts = 0.0
                            cvd10 = signal.cvd_10s or 0.0
                            cvd_slope = signal.cvd_slope_30s or 0.0
                            cvd_ok = (
                                cvd10 >= settings.pullback_confirm_cvd10_min
                                and cvd_slope >= settings.pullback_confirm_cvd_slope_min
                            )
                            # RVI 반등 감지: N분 내 최솟값 대비 현재 RVI 회복 배율 체크
                            _rvi_rec = _rvi_valley_recovery(
                                state.rvi_snapshots,
                                float(getattr(settings, "pullback_rvi_recovery_lookback_sec", 300.0)),
                            )
                            rvi_ok = (
                                _rvi_rec is not None
                                and _rvi_rec >= float(getattr(settings, "pullback_rvi_recovery_min_ratio", 1.5))
                            )
                            # 거래량 폭발 감지: 과거 window 대비 RVI가 급격히 상승하면 CVD 없이 진입 허용
                            vol_ok = _vol_ratio_rvi_ok(
                                state.rvi_snapshots,
                                current_rvi=float(signal.rvi),
                                window_sec=float(getattr(settings, "vol_ratio_rvi_window_sec", 60.0)),
                                min_ratio=float(getattr(settings, "vol_ratio_rvi_min", 3.0)),
                            )
                            # Ah-ha point: 최근 lookback_sec 내 최저가 대비 현재가 반등 확인
                            # [P4] 가격 구간별 AH-HA recovery 티어 계산
                            _base_recovery = float(getattr(settings, "pullback_price_bottom_min_recovery_pct", 0.006))
                            # [2026-04-17] Coin Profile override — AH-HA recovery 하한
                            if coin_profile_obj is not None:
                                _base_recovery = float(coin_profile_obj.get("price_bottom_recovery_pct", _base_recovery))
                            _recovery_tier_low = float(getattr(settings, "pullback_price_bottom_recovery_tier_low", 0.0))
                            _recovery_tier_mid = float(getattr(settings, "pullback_price_bottom_recovery_tier_mid", 0.0))
                            _p4_tier_low = float(getattr(settings, "pullback_swing_price_tier_low", 300.0))
                            _p4_tier_mid = float(getattr(settings, "pullback_swing_price_tier_mid", 1000.0))
                            if last_price < _p4_tier_low and _recovery_tier_low > 0:
                                _effective_recovery = max(_base_recovery, _recovery_tier_low)
                            elif last_price < _p4_tier_mid and _recovery_tier_mid > 0:
                                _effective_recovery = max(_base_recovery, _recovery_tier_mid)
                            else:
                                _effective_recovery = _base_recovery
                            # [2026-04-15] AH-HA 동적 창: 고정 60초 → PULLBACK_WAIT 진입 시점(pb.started_ts) 이후 누적 저점 기준
                            #   근거: 저점이 60초 이전이면 무시되던 구조 → 장기 눌림목(IN류 70분) 에서 항상 False
                            #   fallback: pb.started_ts=0이면 pullback_price_bottom_lookback_sec(60s) 사용
                            _ahha_lookback = (
                                (now_ts - pb.started_ts)
                                if pb.started_ts > 0
                                else float(getattr(settings, "pullback_price_bottom_lookback_sec", 60.0))
                            )
                            price_bottom_ok = getattr(
                                settings, "pullback_price_bottom_enabled", False
                            ) and _price_bottom_recovery(
                                state.price_ticks,
                                current_price=last_price,
                                lookback_sec=max(30.0, _ahha_lookback),
                                min_recovery_pct=_effective_recovery,
                            )
                            # [2026-04-30] price_bottom CVD 확인: 가격 반등해도 CVD 뒷받침 없으면 노이즈로 처리
                            _pb_cvd_confirm_min = float(getattr(settings, "pullback_price_bottom_cvd_confirm_min", 0.0))
                            if price_bottom_ok and _pb_cvd_confirm_min > 0:
                                if (signal.cvd_10s or 0.0) < _pb_cvd_confirm_min:
                                    price_bottom_ok = False  # 가격 반등했어도 매수세 뒷받침 없음 → 노이즈
                            # CVD slope 음→양 반전 감지: 바닥에서 매도세 소진 + 매수 압력 전환 확인
                            cvd_reversal_ok = (
                                getattr(settings, "pullback_cvd_slope_reversal_enabled", False)
                                and _cvd_slope_reversal_ok(
                                    market_cvd_slope_history.get(market, deque()),
                                    window_sec=float(getattr(settings, "pullback_cvd_slope_reversal_window_sec", 60.0)),
                                )
                            )
                            # price_bottom_ok는 단독 진입 불가: CVD/RVI/vol 또는 CVD slope 반전과 함께여야 함
                            price_bottom_confirmed = price_bottom_ok and (cvd_ok or rvi_ok or vol_ok or cvd_reversal_ok)
                            # [2026-04-15] T6: 거래량 가속 감지 (점점 몰리는 중)
                            _vol_accel_window = float(getattr(settings, "vol_accel_window_sec", 0.0))
                            vol_accel_ok = (
                                _vol_accel_window > 0
                                and _vol_acceleration_ok(
                                    state.rvi_snapshots,
                                    window_sec=_vol_accel_window,
                                    min_steps=3,
                                )
                            )
                            # [2026-04-15] T6: 가격 모멘텀 감지 (연속 상승 모멘텀)
                            _price_mom_short = float(getattr(settings, "price_mom_short_sec", 0.0))
                            _price_mom_long = float(getattr(settings, "price_mom_long_sec", 0.0))
                            price_mom_ok = (
                                _price_mom_short > 0
                                and _price_mom_long > 0
                                and _price_momentum_ok(
                                    state.price_ticks,
                                    current_price=last_price,
                                    short_sec=_price_mom_short,
                                    long_sec=_price_mom_long,
                                )
                            )
                            # [2026-04-15] T1: 바닥 거래량 폭발 신호 (BIO/TRUST 타입 황금 타이밍)
                            #   근거: 급락 후 거래량 폭발(패닉셀 소진) + 가격 바닥 근방 = 즉시 READY_TO_ENTER
                            _vol_exhaust_window = float(getattr(settings, "vol_exhaust_window_sec", 0.0))
                            vol_exhaustion_ok = (
                                _vol_exhaust_window > 0
                                and _vol_exhaustion_ok(
                                    state.rvi_snapshots,
                                    state.price_ticks,
                                    current_price=last_price,
                                    window_sec=_vol_exhaust_window,
                                    min_peak_ratio=float(getattr(settings, "vol_exhaust_min_peak_ratio", 3.0)),
                                    max_dist_pct=float(getattr(settings, "vol_exhaust_max_dist_pct", 0.015)),
                                )
                            )
                            # [2026-04-27] 진입 확신 모델: cvd_ok를 OR 선택지 → AND 필수 조건으로 격상
                            #   근거: 4/16~4/27 데이터 분석, 승리 avg cvd_10s=108k vs 손실=34k (3배 차이)
                            #   cvd 없이 rvi/vol 단독 진입이 연속 손실 원인. cvd 확인 후 보조 신호 1개+ 필요.
                            _ready_signal = cvd_ok and (
                                rvi_ok or vol_ok or price_bottom_confirmed
                                or vol_accel_ok or price_mom_ok or vol_exhaustion_ok
                            )
                            # [2026-04-17] 티어 진화 중에는 READY 홀드. 다만 강력한 반등 시그널
                            #   (price_bottom_confirmed / vol_exhaustion_ok / cvd_ok)이 확인되면
                            #   tier_escalating 해제 + READY_TO_ENTER 전환.
                            _strong_reversal = (
                                price_bottom_confirmed or vol_exhaustion_ok or cvd_ok
                            )
                            if pb.tier_escalating and _strong_reversal:
                                # 반등 확정 → escalation 해제 후 최종 tier로 진입 허용
                                await log_event(
                                    spike_log_path,
                                    {
                                        "ts": now_ts,
                                        "market": market,
                                        "stage": "tier_escalation_release",
                                        # [2026-04-17] depth 계산을 trough 기반으로 정정
                                        "depth_pct": round(
                                            (pb.spike_high_price - pb.pullback_trough_price)
                                            / max(1e-9, pb.spike_high_price),
                                            4,
                                        ),
                                        "streak_sec": round(
                                            now_ts - pb.escalation_started_ts
                                            if pb.escalation_started_ts > 0
                                            else 0.0,
                                            2,
                                        ),
                                        "cvd_ok": cvd_ok,
                                        "price_bottom_ok": price_bottom_ok,
                                        "vol_exhaustion_ok": vol_exhaustion_ok,
                                    },
                                )
                                pb.tier_escalating = False
                                pb.escalation_started_ts = 0.0
                            if _ready_signal and not pb.tier_escalating:
                                pb.phase = "READY_TO_ENTER"
                                pb.ready_ts = now_ts
                                if price_bottom_ok:
                                    pullback_price_bottom_triggered = True
                            elif (
                                not pb.tier_escalating
                                and signal.pct_change_60s is not None
                                and signal.pct_change_60s < 0
                                and not pb.is_swing_pullback  # swing 진입 시 음수 pct60 리셋 비적용
                            ):
                                pb.phase = "IDLE"
                                pb.ready_ts = 0.0
                        elif pb.phase == "READY_TO_ENTER":
                            leg = max(1e-9, pb.spike_high_price - pb.spike_base_price)
                            pb.pullback_ratio = max(0.0, (pb.spike_high_price - last_price) / leg)
                            if ready_ttl_sec > 0 and pb.ready_ts > 0 and (now_ts - pb.ready_ts) > ready_ttl_sec:
                                # Avoid delayed entries that end up chasing the next bar's high.
                                if pb.is_swing_pullback:
                                    pb.swing_failed_ts = now_ts  # swing 실패 시 재감지 억제
                                pb.phase = "IDLE"
                                pb.ready_ts = 0.0
                                pb.pullback_ratio = 0.0
                                pb.is_swing_pullback = False
                                # [2026-04-17] trough/에스컬레이션 상태 리셋
                                pb.pullback_trough_price = 0.0
                                pb.last_new_low_ts = 0.0
                                pb.tier_escalating = False
                                pb.escalation_started_ts = 0.0
                        pullback_ready = pb.phase == "READY_TO_ENTER"
                        pullback_is_swing = pb.is_swing_pullback if pb is not None else False
                        if settings.strategy_mode in ("hybrid", "pullback_only") and pullback_ready:
                            # [2026-04-17] Tier 판정 (필터 진입 전 단계에서 수행)
                            #   낙폭 = (spike_high - trough) / spike_high  ← trough 기반으로 정정
                            #   Shallow(depth_min~shallow_max) / Mid(~mid_max) / Deep(>=mid_max)
                            #   depth_min 미만은 노이즈 구간으로 진입 전면 차단
                            #   trough 가 초기화되지 않았다면(0) last_price 를 fallback 으로 사용
                            if pb.spike_high_price > 0:
                                _trough_for_depth = (
                                    pb.pullback_trough_price
                                    if pb.pullback_trough_price > 0
                                    else last_price
                                )
                                _depth_pct = (pb.spike_high_price - _trough_for_depth) / pb.spike_high_price
                            else:
                                _depth_pct = 0.0
                            _shallow_max = float(getattr(settings, "pullback_depth_shallow_max", 0.12))
                            _mid_max = float(getattr(settings, "pullback_depth_mid_max", 0.20))
                            _depth_min_th = float(getattr(settings, "pullback_depth_min", 0.08))
                            # [2026-05-02] Golden v3 5단계 티어 — Tiny/Mini 경계
                            _tiny_max = float(getattr(settings, "pullback_depth_tiny_max", 0.0)) or None
                            _mini_max = float(getattr(settings, "pullback_depth_mini_max", 0.0)) or None
                            # [2026-05-11 v5] depth 경계 재매핑 (mini 폐지 → 4티어 통합).
                            #   tiny<0.015, shallow<0.030, mid<0.060, deep≥0.060
                            #   기존 5티어(tiny<0.025, mini<0.04, shallow<0.06, mid<0.10, deep≥0.10)에서
                            #   변별력 부족 + mini가 사실상 미사용 → 4티어로 단순화 + 경계 강화.
                            if bool(getattr(settings, "golden_v5_enabled", False)):
                                _shallow_max = float(getattr(settings, "golden_v5_depth_shallow_max", 0.030))
                                _mid_max = float(getattr(settings, "golden_v5_depth_mid_max", 0.060))
                                _tiny_max = float(getattr(settings, "golden_v5_depth_tiny_max", 0.015)) or None
                                _mini_max = None  # v5: mini 폐지 → 4티어로 작동
                            # [2026-05-02] Golden v3 활성 시 settings.pullback_depth_min 우선 적용
                            #   기존 v2: 프로필별 depth_min(2.5~6%)이 settings을 override → Tiny tier 진입 봉쇄
                            #   v3: settings의 1% min을 적용하고 노이즈 컷은 v3 점수(75점/dim_a≥30)에 위임
                            _gv3_active = bool(getattr(settings, "golden_v3_enabled", False))
                            # [2026-04-17] Coin Profile override — 프로필 값이 있으면 대체 (v3에선 depth_min만 settings 우선)
                            if coin_profile_obj is not None:
                                _shallow_max = float(coin_profile_obj.get("depth_shallow_max", _shallow_max))
                                _mid_max = float(coin_profile_obj.get("depth_mid_max", _mid_max))
                                if not _gv3_active:
                                    _depth_min_th = float(coin_profile_obj.get("depth_min", _depth_min_th))
                            # [2026-05-02] Golden v3 — depth 배수로 분류용 effective depth 보정.
                            #   Hot 코인(<1.0): 작은 풀백도 깊은 티어로 분류 (강한 신호로 인식)
                            #   Cold 코인(>1.0): 작은 풀백을 얕은 티어로 분류 (노이즈 회피)
                            _gv3_depth_mult = 1.0
                            if coin_profile_obj is not None:
                                _gv3_depth_mult = float(getattr(coin_profile_obj, "golden_v3_depth_mult", 1.0) or 1.0)
                            _eff_depth_for_tier = _depth_pct / max(0.01, _gv3_depth_mult)
                            _tier = _pullback_depth_tier(
                                _eff_depth_for_tier, _shallow_max, _mid_max,
                                tiny_max=_tiny_max, mini_max=_mini_max,
                            )
                            pb.depth_tier = _tier
                            pb.depth_pct = _depth_pct
                            _tier_ratio_min = _pullback_tier_ratio_min(settings, _tier)
                            _tier_imb_mult = _pullback_tier_imb_mult(settings, _tier)
                            _tier_cvd10_mult = _pullback_tier_cvd10_mult(settings, _tier)
                            # [2026-04-17] 프로필 오버라이드: Tier별 ratio/imb/cvd10 배수
                            if coin_profile_obj is not None:
                                if _tier == "shallow":
                                    _tier_ratio_min = float(coin_profile_obj.get("tier_shallow_ratio_min", _tier_ratio_min))
                                    _tier_imb_mult = float(coin_profile_obj.get("tier_shallow_imb_mult", _tier_imb_mult))
                                    _tier_cvd10_mult = float(coin_profile_obj.get("tier_shallow_cvd10_mult", _tier_cvd10_mult))
                                elif _tier == "deep":
                                    _tier_ratio_min = float(coin_profile_obj.get("tier_deep_ratio_min", _tier_ratio_min))
                                    _tier_imb_mult = float(coin_profile_obj.get("tier_deep_imb_mult", _tier_imb_mult))
                                    _tier_cvd10_mult = float(coin_profile_obj.get("tier_deep_cvd10_mult", _tier_cvd10_mult))
                                else:
                                    _tier_ratio_min = float(coin_profile_obj.get("tier_mid_ratio_min", _tier_ratio_min))
                                    _tier_imb_mult = float(coin_profile_obj.get("tier_mid_imb_mult", _tier_imb_mult))
                                    _tier_cvd10_mult = float(coin_profile_obj.get("tier_mid_cvd10_mult", _tier_cvd10_mult))
                            # Tier별 ratio 하한값을 기존 entry_min_ratio와 결합 (더 엄격한 쪽 적용)
                            _eff_entry_min_ratio = max(entry_min_ratio, _tier_ratio_min)
                            _eff_imb_threshold = settings.trade_imbalance_threshold * _tier_imb_mult
                            _eff_cvd10_min = settings.pullback_confirm_cvd10_min * _tier_cvd10_mult

                            # [2026-04-17] M-of-N 보조필터용 pct_change 임계값 계산 (기존 로직 재사용)
                            _pct_min_eff = (
                                float(getattr(settings, "pullback_swing_entry_pct_min", 0.0))
                                if (
                                    pb.is_swing_pullback
                                    and float(getattr(settings, "pullback_swing_deep_drop_threshold", 0.0)) > 0
                                    and float(getattr(settings, "pullback_swing_entry_pct_min", 0.0)) != 0.0
                                    and pb.spike_high_price > 0
                                    and last_price > 0
                                    and (pb.spike_high_price - last_price) / pb.spike_high_price
                                        >= float(getattr(settings, "pullback_swing_deep_drop_threshold", 0.0))
                                )
                                else float(settings.pullback_entry_pct_change_60s_min)
                            )

                            # [2026-04-17] Deep/Mid 티어 전용 RVI 상한: elif 체인 진입 전 사전 계산.
                            #   Deep/Mid 눌림목에서 RVI 급등은 긍정 신호 → 프로필별 상한으로 override.
                            #   [2026-04-18] Mid 티어도 추가:
                            #     ONT 10.27% Mid 케이스처럼 충분히 빠진 Mid 눌림목에서
                            #     RVI > 6.26으로 차단되는 문제 해소.
                            _eff_rvi_max = float(getattr(settings, "pullback_entry_rvi_max", 0.0))
                            _pb_depth_tier_for_rvi = getattr(pb, "depth_tier", None) if pb else None
                            if (
                                _pb_depth_tier_for_rvi == "deep"
                                and coin_profile_obj is not None
                                and getattr(coin_profile_obj, "tier_deep_rvi_max", None) is not None
                            ):
                                _eff_rvi_max = float(coin_profile_obj.tier_deep_rvi_max)
                            elif (
                                _pb_depth_tier_for_rvi == "mid"
                                and coin_profile_obj is not None
                                and getattr(coin_profile_obj, "tier_mid_rvi_max", None) is not None
                            ):
                                _eff_rvi_max = float(coin_profile_obj.tier_mid_rvi_max)

                            # [2026-04-27] CVD slope missing streak 업데이트
                            #   cvd_slope_30s가 없으면 연속 카운터 증가, 있으면 리셋.
                            #   이 카운터는 M-of-N 이후 streak gate에서 사용됨.
                            if signal.cvd_slope_30s is None:
                                market_cvd_slope_miss_streak[market] = (
                                    market_cvd_slope_miss_streak.get(market, 0) + 1
                                )
                            else:
                                market_cvd_slope_miss_streak[market] = 0

                            # [2026-04-17] 최소 낙폭 차단 (프로필별 depth_min 기반 노이즈 컷)
                            # [2026-05-02 v3.5.1] Golden v3 활성 시 임계값 1% → 0.3%로 추가 완화 (실측: 1271건/5000=25% 차단 주범).
                            #   분포: depth median 0.36%, max 0.93%로 99% 차단된 신호가 0.1~0.93% 범위.
                            #   v3 dim_d(컨텍스트)에서 depth 0~5점 가중 + dim_a≥30 가드가 작은 풀백 품질 검증.
                            _eff_depth_min_th = (
                                min(_depth_min_th, 0.003) if _gv3_active else _depth_min_th
                            )
                            if _depth_pct < _eff_depth_min_th:
                                pullback_block_reason = "pullback_depth_too_shallow"
                            # [2026-05-02] Golden v3 활성 시 ratio_too_shallow 우회 — v3 차원 D ratio 점수에서 평가.
                            #   pullback_ratio가 너무 얕으면(< 1.5%) v3 dim_d ratio 가중치(0~5점)가 0점이 되어
                            #   v3 점수에서 자연 감점. 사전 차단 시 v3 평가 도달 불가.
                            elif not _gv3_active and pb.pullback_ratio < _eff_entry_min_ratio:
                                pullback_block_reason = "pullback_ratio_too_shallow"
                            elif not _gv3_active and (
                                # [2026-04-17] SWING 경로는 ratio가 구조적으로 1.0 근처에서 시작함.
                                #   spike_base = sh - estimated_leg = last_price (진입 시점 저점)
                                #   → ratio = (sh - last) / estimated_leg ≈ 1.0 항상
                                #   반등 후에도 45% 복구 전까지 entry_max_ratio=0.55 통과 불가 → 구조 불일치.
                                #   SWING 전용 상한(pullback_swing_entry_max_ratio, 기본 1.5)을 적용해
                                #   바닥 아래로 50% 추가 이탈까지만 허용하고 그 외엔 통과.
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 D ratio(0.3~0.7=5점)이 평가.
                                #   너무 깊은 ratio(>0.65)는 점수 0점이 되어 v3 점수에서 자연 차단.
                                (
                                    pb.is_swing_pullback
                                    and pb.pullback_ratio
                                    > float(getattr(settings, "pullback_swing_entry_max_ratio", 1.5))
                                ) or (
                                    not pb.is_swing_pullback
                                    and pb.pullback_ratio > entry_max_ratio
                                )
                            ):
                                pullback_block_reason = "pullback_ratio_too_deep"
                            elif signal.spread_pct is None:
                                pullback_block_reason = "pullback_spread_missing"
                            elif signal.spread_pct > settings.pullback_max_spread_pct:
                                pullback_block_reason = "pullback_spread_high"
                            # [2026-04-15] best_share 필터 제거: segment_model이 호가창 품질 학습으로 중복
                            elif signal.trade_imbalance is None:
                                pullback_block_reason = "pullback_imbalance_missing"
                            elif (
                                getattr(settings, "pullback_trade_imbalance_max", 0.0) > 0
                                and signal.trade_imbalance
                                > settings.pullback_trade_imbalance_max
                            ):
                                pullback_block_reason = "pullback_imbalance_high"
                            elif signal.cvd_10s is None:
                                pullback_block_reason = "pullback_cvd10_missing"
                            elif (
                                # [2026-05-02] Golden v3 활성 시 우회 — cvd_slope_30s=None은 v3에서 0으로 처리.
                                #   v3 차원 A의 slope 가중치(15점)가 0점 처리되어 v3 점수에서 자연 감점.
                                #   사전 차단 시 모든 저유동 코인 신호가 v3 평가까지 도달조차 못함.
                                not _gv3_active
                                and signal.cvd_slope_30s is None
                                and (
                                    # [2026-04-17] cvd_slope_required=False 프로필(P_COLD_CALM/P_NORMAL):
                                    #   저유동 코인은 체결 희박으로 cvd_slope_30s 계산 불가.
                                    #   해당 프로필에서는 cvd_10s > 0 (단기 매수 압력 존재) 이면 통과.
                                    coin_profile_obj is None
                                    or getattr(coin_profile_obj, "cvd_slope_required", True)
                                    or signal.cvd_10s <= 0
                                )
                            ):
                                pullback_block_reason = "pullback_cvd_slope_missing"
                            elif (
                                # [2026-04-22] Hard gate: cvd_slope_30s < pullback_confirm_cvd_slope_min
                                #   M-of-N 투표와 별개로 음수 slope는 매도 모멘텀 지속 신호 → 진입 거부.
                                #   CARV(-465)/CYBER처럼 cvd_slope 음수임에도 타 지표 3/4 통과로 진입되던 문제 해소.
                                # [2026-04-25] AH-HA 면제: price_bottom_ok=True(바닥 반등 확인)이면 slope
                                #   음수도 허용. 반등 초기 단계에서 slope가 아직 양전환 전인 경우를 포착.
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 A의 cvd_slope_30s 가중치(15점)이 평가.
                                #   바닥 미확인 + slope 음수도 v3 점수가 낮으면 자연 차단되므로 사전 차단 불필요.
                                not _gv3_active
                                and not pullback_price_bottom_triggered
                                and signal.cvd_slope_30s is not None
                                and signal.cvd_slope_30s < settings.pullback_confirm_cvd_slope_min
                            ):
                                pullback_block_reason = "pullback_cvd_slope_negative"
                            elif (
                                # [2026-04-26] Hard gate: cvd_slope_30s > pullback_confirm_cvd_slope_max
                                #   CVD slope 과도 시 이미 모멘텀 피크 이후 뒤늦은 진입 방지.
                                #   4/25 손실 분석: KAT(slope=86k,-25k), LINEA(slope=46k,-4k) 차단 근거.
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 A의 slope 가중치가 평가.
                                #   극과열 slope는 v3 점수에서 가중치 감점되어 자연 차단.
                                not _gv3_active
                                and signal.cvd_slope_30s is not None
                                and getattr(settings, "pullback_confirm_cvd_slope_max", 0.0) > 0
                                and signal.cvd_slope_30s > float(getattr(settings, "pullback_confirm_cvd_slope_max", 0.0))
                            ):
                                pullback_block_reason = "pullback_cvd_slope_overheat"
                            elif (
                                # [2026-04-23] Hard gate: cvd_10s < 0 (shallow tier 전용)
                                #   CPOOL/SOON처럼 cvd10 음수임에도 3/4 통과로 진입되던 문제 해소.
                                # [2026-04-24] shallow tier 전용으로 제한:
                                #   mid/deep 바닥 낙폭 구간에서 cvd_10s 일시 음수는 정상 패턴.
                                #   해당 tier에서는 M-of-N 투표로 처리 (KAT류 오차단 해소).
                                # [2026-04-25] AH-HA 면제: price_bottom_ok=True(바닥 반등 확인)이면
                                #   shallow tier에서도 cvd10 음수 허용 (BLUR+11.55% 유형 포착).
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 B(매수세, 30점)가 cvd_10s 평가.
                                not _gv3_active
                                and not pullback_price_bottom_triggered
                                and getattr(pb, "depth_tier", "shallow") == "shallow"
                                and signal.cvd_10s is not None
                                and signal.cvd_10s < 0
                            ):
                                pullback_block_reason = "pullback_cvd10_negative"
                            elif (
                                # [2026-04-26] Hard gate: mid 티어 CVD10 극단 음수 차단 (AH-HA 면제)
                                #   ZBT(-22,446) 사례: cvd_10s 극단 음수임에도 mid tier라 차단 안되고 12분 손절.
                                #   pullback_cvd10_mid_min(e.g., -10000) 이하 극단값만 차단 → 일반 음수는 허용.
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 B(매수세, 30점)가 cvd_10s를 평가.
                                not _gv3_active
                                and not pullback_price_bottom_triggered
                                and getattr(pb, "depth_tier", "shallow") == "mid"
                                and signal.cvd_10s is not None
                                and getattr(settings, "pullback_confirm_cvd10_mid_min", 0.0) < 0
                                and signal.cvd_10s < float(getattr(settings, "pullback_confirm_cvd10_mid_min", 0.0))
                            ):
                                pullback_block_reason = "pullback_cvd10_mid_extreme"
                            elif (
                                # [2026-04-27] Hard gate: deep 티어 cvd10 음수 + 저slope 차단 (AH-HA 면제)
                                #   cvd10 < 0이면 현재 매도 압력 지속 중 → deep 눌림목이라도 반등 동력 부재.
                                #   단, slope ≥ exempt_min(e.g., 5000)이면 강한 단기 반등 모멘텀으로 면제.
                                #   MASK(cvd10=-4294, slope=608<5000): 차단. SONIC 17:21(slope=11137≥5000): 통과.
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 B가 cvd_10s + slope 종합 평가.
                                not _gv3_active
                                and not pullback_price_bottom_triggered
                                and getattr(pb, "depth_tier", "shallow") == "deep"
                                and signal.cvd_10s is not None
                                and signal.cvd_10s < 0
                                and getattr(settings, "pullback_cvd10_deep_slope_exempt_min", 0.0) > 0
                                and (
                                    signal.cvd_slope_30s is None
                                    or signal.cvd_slope_30s < float(getattr(settings, "pullback_cvd10_deep_slope_exempt_min", 0.0))
                                )
                            ):
                                pullback_block_reason = "pullback_cvd10_deep_weak"
                            elif signal.pct_change_60s is None:
                                pullback_block_reason = "pullback_pct_change_missing"
                            elif (
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 D pct_change 평가.
                                #   pct_change > max(0.5%)는 추격 위험이지만, v3는 dim_d ratio + pct로 평가.
                                not _gv3_active
                                and getattr(settings, "pullback_entry_pct_change_60s_max", 0.0) > 0
                                and signal.pct_change_60s > float(getattr(settings, "pullback_entry_pct_change_60s_max", 0.0))
                            ):
                                pullback_block_reason = "pullback_pct_change_high"
                            elif (
                                # [2026-04-26] Hard gate: 급락 중 진입 차단
                                #   pct_change_60s가 floor 이하면 현재 가격이 자유낙하 중 → 진입 거부.
                                #   RAY(-2.22%) 사례: M-of-N 3/4 통과임에도 -2.22% 급락 중 진입 후 56초 손절.
                                #   AH-HA 면제 없음: 바닥 반등 확인과 무관하게 급락 중은 진입 불가.
                                signal.pct_change_60s is not None
                                and getattr(settings, "pullback_entry_pct_change_60s_floor", 0.0) < 0
                                and signal.pct_change_60s < float(getattr(settings, "pullback_entry_pct_change_60s_floor", 0.0))
                            ):
                                pullback_block_reason = "pullback_pct_change_freefall"
                            elif (
                                # [2026-04-27] Hard gate: 복합 모멘텀 품질 필터 (AH-HA 면제 없음)
                                #   slope < quality_min AND cvd10 < cvd10_bypass 시 모멘텀 미확인 → 진입 거부.
                                #   ENSO(slope=83,cvd10=2858): 양자 모두 미달 → 차단.
                                #   INJ(slope=-161,cvd10=1610): 양자 모두 미달 → 차단.
                                #   SAHARA(slope=101,cvd10=786K): cvd10 bypass(>50K) → 통과.
                                #   SONIC 12:49(slope=-611,cvd10=72K): cvd10 bypass → 통과.
                                # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 B(매수세, 30점)가 모멘텀 종합 평가.
                                not _gv3_active
                                and getattr(settings, "pullback_momentum_quality_min", 0.0) > 0
                                and not (
                                    (
                                        signal.cvd_slope_30s is not None
                                        and signal.cvd_slope_30s >= float(getattr(settings, "pullback_momentum_quality_min", 0.0))
                                    )
                                    or (
                                        getattr(settings, "pullback_momentum_cvd10_bypass", 0.0) > 0
                                        and signal.cvd_10s is not None
                                        and signal.cvd_10s >= float(getattr(settings, "pullback_momentum_cvd10_bypass", 0.0))
                                    )
                                )
                            ):
                                pullback_block_reason = "pullback_momentum_weak"
                            elif getattr(settings, "rvi_ladder_enabled", False) and not signal.rvi_ladder_triggered:
                                pullback_block_reason = "pullback_rvi_ladder_not_triggered"
                            elif getattr(settings, "rvi_ladder_enabled", False) and not signal.rvi_ladder_pass:
                                pullback_block_reason = "pullback_rvi_ladder_low"
                            elif (
                                # [2026-04-17] Deep 티어 전용 RVI 상한 적용:
                                #   _eff_rvi_max는 위에서 사전 계산 (Deep은 tier_deep_rvi_max override).
                                # [2026-05-02] Golden v3 활성 시 RVI 사전 게이트 추가 완화 (7.0 → 12.0):
                                #   실측 결과 5.5분에 RVI>7.0 차단 278건 — spike 직후 풀백 RVI는 5~15 흔함.
                                #   v3 차원 C가 RVI 적정 범위(0.5~3.0)에서 8점, 그 외 0점 가중하므로
                                #   극단값(>12)만 노이즈 컷으로 차단하고 나머지는 v3 점수에 위임.
                                # [2026-05-02 v3.5.1] 12.0 → 16.0 추가 완화 (실측: 503건/5000=10% 차단).
                                #   v3 dim_c가 RVI 0.5~3.0 sweet spot 8점/그 외 0점 평가하므로
                                #   16~∞ 극단값만 노이즈 컷, 12~16은 v3 점수에 위임.
                                _eff_rvi_max > 0
                                and signal.rvi is not None
                                and signal.rvi > (_eff_rvi_max if not _gv3_active else max(_eff_rvi_max, 16.0))
                            ):
                                pullback_block_reason = "pullback_rvi_overheat"
                            elif (
                                # [2026-05-02] Golden v3 활성 시 spike_drop 임계값 완화:
                                #   v2: 1.5% 미만 spike_drop 차단 → Tiny(1~2.5%) 121건 모두 사전 차단
                                #   v3: 임계값을 settings.pullback_depth_min(1%)으로 낮춰 노이즈 컷만 유지.
                                #   추격성 차단은 v3 차원 D ratio(0.3~0.7=5점)와 ratio>=1.0 하드블록이 담당.
                                getattr(settings, "pullback_min_spike_drop_pct", 0.0) > 0
                                and pb.spike_high_price > 0
                                and (pb.spike_high_price - last_price) / pb.spike_high_price
                                < (
                                    max(float(getattr(settings, "pullback_depth_min", 0.005)), 0.001)
                                    if _gv3_active else
                                    float(getattr(settings, "pullback_min_spike_drop_pct", 0.0))
                                )
                            ):
                                pullback_block_reason = "pullback_spike_drop_shallow"
                            elif (
                                # [2026-04-18] Mid/Deep 티어에서 near_recent_high 비활성화:
                                #   Mid/Deep 눌림목은 이미 충분히 하락한 상태 (depth > shallow_max).
                                #   하락 추세 중 1분 내 미니반등(횡보) 고점이 근거리 최고가로 잡혀
                                #   정상적인 눌림목 진입을 차단하는 역효과 발생.
                                #   Shallow 티어에서만 고점 추격 방지 필터를 유지한다.
                                # [2026-05-02] Golden v3: 모든 티어 비활성 (반등 신호는 v3 차원 D ratio로 평가).
                                #   v3는 pullback_ratio 0.3~0.7을 5점 가중 + ratio>=1.0은 별도 하드블록(L3776)으로 차단.
                                #   따라서 1분 고점 근접 추격은 v3 점수에서 자연 감점되며 사전 차단 불필요.
                                not _gv3_active
                                and getattr(pb, "depth_tier", "shallow") not in ("mid", "deep", "tiny", "mini")
                                and getattr(settings, "pullback_entry_recent_high_lookback_sec", 0.0) > 0
                                and getattr(settings, "pullback_entry_max_pct_from_recent_high", 0.0) > 0
                                and (
                                    lambda _rh: _rh is not None
                                    and _rh > 0
                                    and last_price >= _rh * (1.0 - float(getattr(settings, "pullback_entry_max_pct_from_recent_high", 0.0)))
                                )(_recent_high_price(
                                    state.price_ticks,
                                    lookback_sec=float(getattr(settings, "pullback_entry_recent_high_lookback_sec", 0.0)),
                                ))
                            ):
                                pullback_block_reason = "pullback_near_recent_high"
                            else:
                                # [2026-04-17] M-of-N 보조필터 투표
                                #   후보 4지표: imbalance / cvd_10s / cvd_slope_30s / pct_change_60s
                                #   프로필별 M threshold (2~4): COLD_CALM/NORMAL=2, HOT_VOLATILE/EXTREME=3
                                #   fast-lane 통과(강력 반등 확인) → M-of-N 우회
                                _m_threshold = (
                                    int(coin_profile_obj.m_of_n_threshold)
                                    if coin_profile_obj is not None
                                    else int(getattr(settings, "pullback_m_of_n_threshold", 3))
                                )
                                _fast_lane_ok_profile = (
                                    bool(getattr(coin_profile_obj, "fast_lane_enabled", True))
                                    if coin_profile_obj is not None
                                    else True
                                )
                                _fast_lane_pass = (
                                    # [2026-04-26] cvd_slope_30s=None이면 fast lane 불허:
                                    #   KAT 사례: slope=null + price_bottom_ok=True → fast lane 우회 후 67초 손절.
                                    #   slope 데이터 없으면 반등 방향 확인 불가 → 신뢰 기반 없는 패스트레인 진입 차단.
                                    _fast_lane_ok_profile
                                    and pullback_price_bottom_triggered
                                    and signal.cvd_slope_30s is not None
                                )
                                _votes: list[tuple[str, bool]] = [
                                    ("imbalance", bool(signal.trade_imbalance is not None and signal.trade_imbalance >= _eff_imb_threshold)),
                                    ("cvd10", bool(signal.cvd_10s is not None and signal.cvd_10s >= _eff_cvd10_min)),
                                    # cvd_slope_30s는 저유동 코인에서 None 가능 → None이면 False 처리
                                    ("cvd_slope", bool(signal.cvd_slope_30s is not None and signal.cvd_slope_30s >= settings.pullback_confirm_cvd_slope_min)),
                                    ("pct_change", bool(signal.pct_change_60s is not None and signal.pct_change_60s >= _pct_min_eff)),
                                ]
                                _passed = [n for n, ok in _votes if ok]
                                _failed = [n for n, ok in _votes if not ok]
                                # [2026-05-02] Golden v3 활성 시 M-of-N 투표 우회 — 모든 신호를 v3 점수로 평가.
                                #   v3 차원 B(매수세, 30점)에 4개 vote 지표(imbalance, cvd10, cvd_slope, pct_change)가
                                #   가중 평가되며, dim_a≥30/threshold≥78 가드가 실제 품질을 보증.
                                #   사전 차단 시 v3 평가 자체가 일어나지 않아 v3 시스템 무효화됨.
                                if _gv3_active or _fast_lane_pass or len(_passed) >= _m_threshold:
                                    # [2026-04-27] CVD slope missing streak gate
                                    #   M-of-N 통과 후 최종 관문: cvd_slope_30s 누락이 N틱 이상
                                    #   연속된 경우 CVD 데이터가 불안정한 구간으로 판단 → 진입 보류.
                                    #   ORCA 00:53 사례: 31회 연속 missing 구간에서 진입 → SL.
                                    _miss_streak_cur = market_cvd_slope_miss_streak.get(market, 0)
                                    _miss_streak_max = int(getattr(settings, "pullback_cvd_slope_miss_streak_max", 0))
                                    if _miss_streak_max > 0 and _miss_streak_cur >= _miss_streak_max:
                                        pullback_block_reason = "pullback_cvd_slope_miss_streak"
                                    else:
                                        pullback_entry_ok = True
                                        pullback_block_reason = ""
                                else:
                                    # 가장 약한 단일 항목을 대표 block reason 으로 기록 (로그 호환)
                                    _priority = [
                                        ("pullback_imbalance_low", "imbalance"),
                                        ("pullback_cvd10_low", "cvd10"),
                                        ("pullback_cvd_slope_low", "cvd_slope"),
                                        ("pullback_pct_change_low", "pct_change"),
                                    ]
                                    for _reason_name, _vote_name in _priority:
                                        if _vote_name in _failed:
                                            pullback_block_reason = _reason_name
                                            break
                                    if not pullback_block_reason:
                                        pullback_block_reason = "pullback_m_of_n_failed"
                        if prev_phase != pb.phase:
                            await log_event(
                                spike_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "stage": "pullback_shadow_transition",
                                    "from_phase": prev_phase,
                                    "to_phase": pb.phase,
                                    "pullback_ratio": pb.pullback_ratio,
                                    "spike_base_price": pb.spike_base_price,
                                    "spike_high_price": pb.spike_high_price,
                                    "last_price": last_price,
                                    "cvd_10s": signal.cvd_10s,
                                    "cvd_slope_30s": signal.cvd_slope_30s,
                                    "pct_change_60s": signal.pct_change_60s,
                                    "pullback_entry_ok": pullback_entry_ok,
                                    "pullback_block_reason": pullback_block_reason or None,
                                    "is_swing_pullback": pb.is_swing_pullback if pb else False,
                                    "price_bottom_ok": pullback_price_bottom_triggered,
                                    "pullback_depth_tier": getattr(pb, "depth_tier", None) if pb else None,
                                    "pullback_depth_pct": round(getattr(pb, "depth_pct", 0.0), 4) if pb else None,
                                },
                            )
                    if settings.sector_pair_enabled and sector_name:
                        leader_market = None
                        leader_pct = None
                        for other_market, other_pct in sector_pct_cache.items():
                            if other_market == market or other_market not in market_set:
                                continue
                            if sector_of(other_market, sector_map) != sector_name:
                                continue
                            if leader_pct is None or other_pct > leader_pct:
                                leader_pct = other_pct
                                leader_market = other_market
                        current_pct = signal.pct_change_60s
                        if leader_pct is None:
                            sector_pair_block_reason = "sector_no_leader"
                        elif current_pct is None:
                            sector_pair_block_reason = "sector_pct_missing"
                        elif leader_pct < settings.sector_leader_min_pct_60s:
                            sector_pair_block_reason = "sector_leader_weak"
                        elif current_pct > settings.sector_laggard_max_pct_60s:
                            sector_pair_block_reason = "sector_not_laggard"
                        elif signal.cvd_10s is None:
                            sector_pair_block_reason = "sector_cvd10_missing"
                        elif signal.cvd_10s < settings.sector_pair_cvd10_min:
                            sector_pair_block_reason = "sector_cvd10_low"
                        else:
                            sector_pair_ready = True
                            if not settings.sector_pair_shadow_only:
                                sector_pair_entry_ok = True
                        if sector_pair_ready:
                            await log_event(
                                spike_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "stage": "sector_pair_candidate",
                                    "sector": sector_name,
                                    "leader_market": leader_market,
                                    "leader_pct_60s": leader_pct,
                                    "laggard_pct_60s": current_pct,
                                    "cvd_10s": signal.cvd_10s,
                                    "entry_ok": sector_pair_entry_ok,
                                    "shadow_only": settings.sector_pair_shadow_only,
                                },
                            )

                    # ── SC10 MTF 추세 진입 채널 (독립 채널, pullback/breakout과 무관) ──────
                    _sc10_enabled = bool(getattr(settings, "sc10_enabled", False))
                    if _sc10_enabled and not position_manager.get(market):
                        _sc10_now_ts = time.time()
                        _sc10_hour_kst = datetime.datetime.now(KST).hour
                        _sc10_cooldown = float(getattr(settings, "sc10_cooldown_sec", 300.0))
                        _sc10_last_entry = sc10_last_entry_ts.get(market, 0.0)
                        _sc10_cooldown_ok = (_sc10_now_ts - _sc10_last_entry) >= _sc10_cooldown
                        _sc10_hour_ok = _sc10_hour_kst in sc10_allowed_hours
                        _sc10_mtf = sc10_mtf_cache.get(market)
                        _sc10_mtf_ok = (
                            _sc10_mtf is not None
                            and _sc10_mtf.has_data
                            and (_sc10_now_ts - _sc10_mtf.last_updated_ts) < 300.0  # 5분 이내 갱신
                        )
                        if _sc10_hour_ok and _sc10_cooldown_ok and _sc10_mtf_ok:
                            # best_sc10_params.json 동적 파라미터 우선, fallback → settings
                            _sc10_entry_dyn = sc10_dyn_params.get("entry", {})
                            _sc10_pct_1h_min = float(
                                _sc10_entry_dyn.get("pct_1h_min")
                                or getattr(settings, "sc10_pct_1h_min", 0.006)
                            )
                            _sc10_rvi_min = float(
                                _sc10_entry_dyn.get("rvi_min")
                                or getattr(settings, "sc10_rvi_min", 0.96)
                            )
                            _sc10_spread_max = float(
                                _sc10_entry_dyn.get("max_spread_pct")
                                or getattr(settings, "sc10_max_spread_pct", 0.005)
                            )
                            _sc10_cond_hh5h = _sc10_mtf.is_higher_high_5h == 1
                            _sc10_cond_pct1h = _sc10_mtf.pct_change_1h >= _sc10_pct_1h_min
                            _sc10_cond_rvi = signal.rvi is not None and signal.rvi >= _sc10_rvi_min
                            _sc10_cond_spread = signal.spread_pct is not None and signal.spread_pct <= _sc10_spread_max
                            _sc10_entry_cond = _sc10_cond_hh5h and _sc10_cond_pct1h and _sc10_cond_rvi and _sc10_cond_spread
                            if _sc10_entry_cond:
                                # 포지션 한도 체크 (max_open_positions)
                                if len(position_manager.all_positions()) < settings.max_open_positions:
                                    # AI Gate (SC10 전용 threshold 사용)
                                    _sc10_ai_gate_enabled = bool(getattr(settings, "sc10_ai_gate_enabled", True))
                                    _sc10_ai_pass = True
                                    _sc10_ai_score: float | None = None
                                    if (
                                        _sc10_ai_gate_enabled
                                        and ai_gate_model is not None
                                        and not bool(getattr(settings, "ai_gate_shadow_only", True))
                                    ):
                                        _sc10_ai_feature = {
                                            "rvi": float(signal.rvi or 0.0),
                                            "pa": float(signal.pa or 0.0),
                                            "obp": float(signal.obp or 0.0),
                                            "best_share": float(signal.best_share or 0.0),
                                            "spread_pct": float(signal.spread_pct or 0.0),
                                            "chase_pct": 0.0,
                                            "confirm_rvi_required": 0.0,
                                            "pct_change_60s": float(signal.pct_change_60s or 0.0),
                                            "trade_imbalance": float(signal.trade_imbalance or 0.0),
                                            "trade_imbalance_raw": float(signal.trade_imbalance_raw or 0.0),
                                            "entry_hour_kst": float(_sc10_hour_kst),
                                            "confirm_cond_breakout": 0.0,
                                            "confirm_cond_rvi": 0.0,
                                            "confirm_cond_obp": 0.0,
                                            "confirm_cond_pct": 0.0,
                                            "entry_trigger=sc10": 1.0,
                                            "scenario_id=SC10_MTF_TREND_ENTRY": 1.0,
                                            f"zone={signal.zone.zone}": 1.0,
                                        }
                                        _sc10_ai_score = ai_gate_model.predict_proba(_sc10_ai_feature)
                                        _sc10_ai_threshold = float(getattr(settings, "sc10_ai_gate_threshold", 0.40))
                                        if _sc10_ai_score < _sc10_ai_threshold:
                                            _sc10_ai_pass = False
                                            await log_event(
                                                decision_log_path,
                                                {
                                                    "ts": _sc10_now_ts,
                                                    "market": market,
                                                    "status": "skip",
                                                    "reason": "sc10_ai_gate_block",
                                                    "entry_trigger": "sc10",
                                                    "ai_score": _sc10_ai_score,
                                                    "ai_threshold": _sc10_ai_threshold,
                                                },
                                            )
                                    if _sc10_ai_pass:
                                        # SC10 진입 실행
                                        sc10_last_entry_ts[market] = _sc10_now_ts
                                        _sc10_order, _sc10_exec_reason = await execution_service.on_signal(
                                            signal,
                                            last_price,
                                            btc_state,
                                            state.orderbook,
                                            force_entry=True,
                                            entry_tag="sc10",
                                        )
                                        if _sc10_order:
                                            await log_event(
                                                log_path,
                                                {
                                                    "ts": _sc10_now_ts,
                                                    "ts_iso": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                                    "ts_kst": datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
                                                    "market": market,
                                                    "price": last_price,
                                                    "entry_trigger": "sc10",
                                                    "scenario_id": "SC10_MTF_TREND_ENTRY",
                                                    "zone": signal.zone.zone,
                                                    "rvi": signal.rvi,
                                                    "pct_change_1h": _sc10_mtf.pct_change_1h,
                                                    "is_higher_high_5h": _sc10_mtf.is_higher_high_5h,
                                                    "spread_pct": signal.spread_pct,
                                                    "sc10_ai_score": _sc10_ai_score,
                                                },
                                            )
                                            try:
                                                print(
                                                    f"[UpbitAgent][SC10] 진입 완료: {market} "
                                                    f"price={last_price:,.0f} pct_1h={_sc10_mtf.pct_change_1h:.3%} "
                                                    f"rvi={signal.rvi:.2f} hour={_sc10_hour_kst}",
                                                    flush=True,
                                                )
                                            except OSError:
                                                pass
                                            continue
                                        else:
                                            await log_event(
                                                decision_log_path,
                                                {
                                                    "ts": _sc10_now_ts,
                                                    "market": market,
                                                    "status": "skip",
                                                    "reason": "sc10_order_failed",
                                                    "exec_reason": _sc10_exec_reason,
                                                },
                                            )

                    strategy_mode = str(getattr(settings, "strategy_mode", "breakout"))
                    if strategy_mode == "pullback_only":
                        effective_ok = pullback_entry_ok
                        effective_reason = "pullback_ok" if pullback_entry_ok else "pullback_not_ready"
                        if pullback_ready and not pullback_entry_ok and pullback_block_reason:
                            effective_reason = pullback_block_reason
                        entry_trigger = "pullback"
                    else:
                        effective_ok = ok or pullback_entry_ok or sector_pair_entry_ok
                        effective_reason = "pullback_ok" if pullback_entry_ok and not ok else reason
                        if sector_pair_entry_ok and not ok and not pullback_entry_ok:
                            effective_reason = "sector_pair_ok"
                        if pullback_ready and not pullback_entry_ok and not ok and pullback_block_reason:
                            effective_reason = pullback_block_reason
                        if sector_pair_entry_ok and not ok and not pullback_entry_ok:
                            entry_trigger = "sector_pair"
                        else:
                            entry_trigger = "pullback" if pullback_entry_ok and not ok else "breakout"
                    chase_pct: float | None = None
                    confirm_rvi_required: float | None = None
                    cond_breakout: bool | None = None
                    cond_chase: bool | None = None
                    cond_rvi: bool | None = None
                    cond_obp: bool | None = None
                    cond_pct: bool | None = None
                    cond_score: bool | None = None
                    segment_model_score: float | None = None
                    segment_model_threshold: float | None = None
                    rule_score_base = _rule_entry_score(signal, entry_trigger)
                    hour_kst_now = datetime.datetime.now(KST).hour
                    range_30m_rt, mdd_30m_rt = _range_mdd_from_ticks(state.price_ticks, 1800.0)
                    range_60m_rt, mdd_60m_rt = _range_mdd_from_ticks(state.price_ticks, 3600.0)
                    ret_5m_rt = _pct_return_lookback(state.price_ticks, 300.0)
                    ret_15m_rt = _pct_return_lookback(state.price_ticks, 900.0)
                    ret_30m_rt = _pct_return_lookback(state.price_ticks, 1800.0)
                    ret_60m_rt = _pct_return_lookback(state.price_ticks, 3600.0)
                    vol_z_30m_rt = _vol_z_30m(state.minute_volumes)
                    runtime_segment_features: dict[str, float] = {}
                    if range_30m_rt is not None:
                        runtime_segment_features["range_30m"] = range_30m_rt
                    if mdd_30m_rt is not None:
                        runtime_segment_features["mdd_30m"] = mdd_30m_rt
                    if range_60m_rt is not None:
                        runtime_segment_features["range_60m"] = range_60m_rt
                    if mdd_60m_rt is not None:
                        runtime_segment_features["mdd_60m"] = mdd_60m_rt
                    segment_boost, segment_boost_details = _segment_insights_boost(
                        signal=signal,
                        rules=segment_insights_rules,
                        hour_kst=hour_kst_now,
                        max_abs_boost=float(getattr(settings, "segment_insights_max_boost", 8.0)),
                        runtime_features=runtime_segment_features,
                    )
                    segment_model_features = {
                        "ret_1m": float(signal.pct_change_60s) if signal.pct_change_60s is not None else 0.0,
                        "ret_5m": 0.0 if ret_5m_rt is None else ret_5m_rt,
                        "ret_15m": 0.0 if ret_15m_rt is None else ret_15m_rt,
                        "ret_30m": 0.0 if ret_30m_rt is None else ret_30m_rt,
                        "ret_60m": 0.0 if ret_60m_rt is None else ret_60m_rt,
                        "range_30m": 0.0 if range_30m_rt is None else range_30m_rt,
                        "range_60m": 0.0 if range_60m_rt is None else range_60m_rt,
                        "mdd_30m": 0.0 if mdd_30m_rt is None else mdd_30m_rt,
                        "mdd_60m": 0.0 if mdd_60m_rt is None else mdd_60m_rt,
                        "vol_z_30m": 0.0 if vol_z_30m_rt is None else vol_z_30m_rt,
                        "hour_kst": float(hour_kst_now),
                    }
                    rule_score = max(0.0, min(100.0, rule_score_base + segment_boost))
                    rule_score_tier = (
                        "high" if rule_score >= 70.0 else "mid" if rule_score >= 55.0 else "low"
                    )
                    if effective_ok and loop_counter % settings.debug_signal_every == 0:
                        await log_event(
                            error_log_path,
                            {
                                "ts": time.time(),
                                "context": "rule_score_shadow",
                                "market": market,
                                "entry_trigger": entry_trigger,
                                "rule_score_base": rule_score_base,
                                "segment_boost": segment_boost,
                                "rule_score": rule_score,
                                "rule_score_tier": rule_score_tier,
                                "spread_pct": signal.spread_pct,
                                "rvi": signal.rvi,
                                "obp": signal.obp,
                                "pa": signal.pa,
                                "trade_imbalance": signal.trade_imbalance,
                                "cvd_slope_30s": signal.cvd_slope_30s,
                                "pct_change_60s": signal.pct_change_60s,
                                "range_30m_rt": range_30m_rt,
                                "mdd_30m_rt": mdd_30m_rt,
                                "range_60m_rt": range_60m_rt,
                                "mdd_60m_rt": mdd_60m_rt,
                                **segment_boost_details,
                            },
                        )
                    # [2026-05-02] Golden v3 활성 시 rule_score 사전 게이트 우회.
                    #   v3 점수의 차원 D(컨텍스트, 20점)에 rule_score 가중치(0~10점)가 포함되므로
                    #   사전 차단(rule_score<50)은 v3 점수 평가까지 도달조차 못하게 함 → 우회.
                    #   품질 컷은 v3 임계값(Tiny=78/30, Mini=75/28, ...)이 담당.
                    _gv3_rule_skip = bool(getattr(settings, "golden_v3_enabled", False))
                    if (
                        not _gv3_rule_skip
                        and effective_ok
                        and entry_trigger == "pullback"
                        and bool(getattr(settings, "pullback_rule_score_gate_enabled", False))
                        and rule_score < float(getattr(settings, "pullback_rule_score_min", 0.0))
                    ):
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "pullback_rule_score_low",
                                "entry_trigger": entry_trigger,
                                "rule_score_base": rule_score_base,
                                "segment_boost": segment_boost,
                                "rule_score": rule_score,
                                "rule_score_min": float(getattr(settings, "pullback_rule_score_min", 0.0)),
                                "rule_score_tier": rule_score_tier,
                            },
                        )
                        continue
                    # [2026-04-27] Deep 티어 전용 rule_score 게이트
                    #   Deep 진입(낙폭 ≥ depth_mid_max)은 SL 폭이 커서(-4%) 손실 시 타격이 큼.
                    #   pullback_deep_rule_score_min > 0 설정 시, deep 티어에 한해 더 높은
                    #   rule_score 임계값을 적용하여 저품질 deep 진입 차단.
                    #   실거래 근거: MASK(rule=40 → -4.19%), API3(rule=44 → -2.20%) 차단 목적.
                    _pb_deep_check = pullback_states.get(market)
                    _deep_rule_min = float(getattr(settings, "pullback_deep_rule_score_min", 0.0))
                    # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 D에서 rule_score 가중 평가됨.
                    if (
                        not _gv3_rule_skip
                        and pullback_entry_ok
                        and _pb_deep_check is not None
                        and getattr(_pb_deep_check, "depth_tier", "") == "deep"
                        and _deep_rule_min > 0
                        and rule_score < _deep_rule_min
                    ):
                        pullback_entry_ok = False
                        pullback_block_reason = "pullback_deep_rule_score_low"
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "pullback_deep_rule_score_low",
                                "entry_trigger": entry_trigger,
                                "pullback_depth_tier": "deep",
                                "rule_score": rule_score,
                                "pullback_deep_rule_score_min": _deep_rule_min,
                            },
                        )
                        continue
                    # [2026-04-29 v3] 황금 진입점 복합 게이트 (9성 체계, golden_score_min개 이상 충족 시 진입)
                    #   ★1 RVI >= golden_score_rvi_min
                    #   ★2 cvd_10s × price >= golden_score_cvd_krw_min (KRW 실질 매수 압력)
                    #   ★3 pullback_depth_pct >= golden_score_depth_min
                    #   ★4 rule_score >= golden_score_rule_min
                    #   ★5 pct_change30s >= golden_score_pct_min (강화: 양수 반등 확인)
                    #   ★6 intra_rvi_projected < golden_score_intra_rvi_max (★5에서 분리 독립)
                    #   ★7 pa > golden_score_pa_min (가격 반등 가속 확인, 신규)
                    #   ★8 cvd_slope_30s >= golden_score_cvd_slope_min (매수 압력 증가 추세, 신규)
                    #   ★9 segment_model_score >= golden_score_segment_min (ML 확신도, 신규)
                    #   패널티: pullback_ratio >= golden_score_ratio_penalty_threshold 이면 -1점
                    #   하드게이트: depth < golden_score_depth_hard_min 이면 즉시 차단
                    #   동적 golden_min 조정: 당일 반복 진입·급등 종목 시 +1
                    _golden_min = int(getattr(settings, "golden_score_min", 0))
                    # ── 동적 golden_min 조정 (daily limit + hotcoin) ──
                    _effective_golden_min = _golden_min
                    if _golden_min > 0:
                        _daily_limit = int(getattr(settings, "market_daily_entry_limit", 0))
                        _daily_bump = int(getattr(settings, "market_daily_limit_golden_bump", 1))
                        if _daily_limit > 0 and market_daily_entry_count.get(market, 0) >= _daily_limit:
                            _effective_golden_min += _daily_bump
                        _hot_thr = float(getattr(settings, "market_hotcoin_24h_pct", 0.0))
                        _hot_bump = int(getattr(settings, "market_hotcoin_golden_bump", 1))
                        if _hot_thr > 0 and market_change_rate_24h.get(market, 0.0) >= _hot_thr:
                            _effective_golden_min += _hot_bump
                        # [2026-04-30] 24h 급락 코인 필터: 급락 코인은 golden_min +N 또는 즉시 차단
                        _crash_thr = float(getattr(settings, "market_crash_coin_24h_pct", 0.0))
                        _crash_bump = int(getattr(settings, "market_crash_coin_golden_bump", 0))
                        _coin_rate_24h = market_change_rate_24h.get(market, 0.0)
                        if _crash_thr < 0 and _coin_rate_24h <= _crash_thr:
                            if _crash_bump > 0:
                                _effective_golden_min += _crash_bump
                            else:
                                await log_event(
                                    decision_log_path,
                                    {
                                        "ts": time.time(),
                                        "market": market,
                                        "status": "skip",
                                        "reason": "crash_coin_block",
                                        "rate_24h": round(_coin_rate_24h * 100, 2),
                                        "crash_thr": round(_crash_thr * 100, 2),
                                    },
                                )
                                continue
                    # [2026-04-30] 연속 SL 쿨다운 체크 (재진입 쿨다운 체크 직전)
                    if now_ts < market_sl_streak_cooldown_until.get(market, 0.0):
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "sl_streak_cooldown",
                                "sl_streak": market_sl_streak.get(market, 0),
                                "cooldown_until": market_sl_streak_cooldown_until[market],
                            },
                        )
                        continue
                    # [2026-05-05 fix] v3 path 진입 조건 완화.
                    #   기존: _effective_golden_min > 0 (CLI --golden-score-min 인자 의존)
                    #   변경: golden_v3_enabled=True 또는 _effective_golden_min > 0 중 하나만 만족하면 진입.
                    #   이유: macOS ps args 1024 char 제한으로 CLI 인자가 잘려 누락되는 경우 v3 게이트 전체가
                    #         우회되어 24h 동안 v3/v4.1/F2/F5 안전장치가 0회 발동되는 회귀 버그 발생.
                    #         v3가 enabled면 (기본 True) v3 게이트는 항상 평가되어야 한다.
                    _gv3_path_enabled = bool(getattr(settings, "golden_v3_enabled", True))
                    if effective_ok and entry_trigger == "pullback" and (_gv3_path_enabled or _effective_golden_min > 0):
                        _pb_for_gs = pullback_states.get(market)
                        _cvd_krw = (signal.cvd_10s or 0.0) * (last_price or 1.0)
                        _pb_depth_gs = getattr(_pb_for_gs, "depth_pct", 0.0) if _pb_for_gs else 0.0
                        _pct_gs = signal.pct_change_60s or 0.0
                        _intra_gs = signal.intra_rvi_projected or 0.0
                        _gs_rvi_min = float(getattr(settings, "golden_score_rvi_min", 0.3))
                        _gs_rvi_max = float(getattr(settings, "golden_score_rvi_max", 99.0))
                        _gs_cvd_krw_min = float(getattr(settings, "golden_score_cvd_krw_min", 0.0))
                        _gs_depth_min = float(getattr(settings, "golden_score_depth_min", 0.09))
                        _gs_rule_min = float(getattr(settings, "golden_score_rule_min", 60.0))
                        _gs_pct_min = float(getattr(settings, "golden_score_pct_min", 0.0))
                        _gs_intra_max = float(getattr(settings, "golden_score_intra_rvi_max", 50.0))
                        _gs_pa_min = float(getattr(settings, "golden_score_pa_min", 0.0))
                        _gs_slope_min = float(getattr(settings, "golden_score_cvd_slope_min", -1.0))
                        _gs_seg_min = float(getattr(settings, "golden_score_segment_min", 0.0))
                        _gs_depth_hard = float(getattr(settings, "golden_score_depth_hard_min", 0.0))
                        _gs_ratio_penalty = bool(getattr(settings, "golden_score_ratio_penalty_enabled", False))
                        _gs_ratio_thr = float(getattr(settings, "golden_score_ratio_penalty_threshold", 1.0))
                        # [2026-04-30] CoinProfile override: golden_rvi_min / golden_rvi_max
                        if coin_profile_obj is not None:
                            _prof_rvi_min = coin_profile_obj.golden_rvi_min
                            _prof_rvi_max = coin_profile_obj.golden_rvi_max
                            if _prof_rvi_min is not None:
                                _gs_rvi_min = float(_prof_rvi_min)
                            if _prof_rvi_max is not None:
                                _gs_rvi_max = float(_prof_rvi_max)
                        # [2026-04-30] Relative 지표 임계값
                        _gs_rvi_pct_min = float(getattr(settings, "golden_score_rvi_percentile_min", 0.0))
                        _gs_cvd_rel_min = float(getattr(settings, "golden_score_cvd_relative_min", 0.0))
                        _gs_pa_rel_min = float(getattr(settings, "golden_score_pa_relative_min", 0.0))
                        _gs_slope_rel_min = float(getattr(settings, "golden_score_slope_relative_min", 0.0))
                        # ① depth 선행 하드 게이트 (복합 점수 계산 전)
                        # [2026-05-02] Golden v3 활성 시 우회 — Tiny(1~2.5%)/Mini(2.5~4%) 진입 봉쇄 해제.
                        #   v2 9성 게이트(_gs_depth_hard=0.04)는 4% 미만 모든 신호를 사전 차단했으나
                        #   v3는 차원 D(컨텍스트)에서 depth + ratio + 티어 + 위치 보너스를 종합 평가하므로
                        #   사전 차단 불필요. depth 노이즈 컷은 settings.pullback_depth_min(1%)에서 이미 처리.
                        _gv3_pre_gate = bool(getattr(settings, "golden_v3_enabled", False))
                        if not _gv3_pre_gate and _gs_depth_hard > 0 and _pb_depth_gs < _gs_depth_hard:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "golden_depth_hard_block",
                                    "pb_depth_pct": round(_pb_depth_gs * 100, 2),
                                    "depth_hard_min_pct": round(_gs_depth_hard * 100, 2),
                                },
                            )
                            continue
                        # [2026-04-30] ① 하드 차단 A: pullback_ratio >= 1.0 — 스파이크 고점 재돌파 추격매수 차단
                        #   근거: ENSO(ratio=1.13)/DRIFT(ratio=1.0) 분석 — 고점 도달/돌파 상태는 눌림목이 아닌 추격
                        #   패널티(-1점)만으로는 부족 → 완전 차단으로 격상
                        # [2026-05-02 v3.5.1] Golden v3 활성 시 우회 — 1057건/5000 = 21% 차단 주범.
                        #   v3 dim_d(컨텍스트)에서 ratio 0~5점 가중치로 자연 평가되며,
                        #   ratio≥1.0이면 dim_d=0점이라 임계값 통과 어려움 → 사전 hard block 불필요.
                        _pb_ratio_hard = getattr(_pb_for_gs, "pullback_ratio", None) if _pb_for_gs else None
                        if not _gv3_pre_gate and _pb_ratio_hard is not None and _pb_ratio_hard >= 1.0:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "golden_ratio_hard_block",
                                    "pullback_ratio": round(_pb_ratio_hard, 4),
                                },
                            )
                            continue
                        # [2026-04-30→2026-05-01] price_bottom_ok 차단 정책 개정
                        #   변경 전: 모든 진입에 하드 차단 → 정상 풀백(4~6%)도 전부 차단됨
                        #   변경 후: SWING 진입만 하드 차단, 일반 풀백은 -1 패널티로 완화
                        #   근거: SWING 진입(is_swing_pullback=True)은 기본 depth 필터를 우회하므로
                        #         CVD 바닥 확인이 필수 품질 조건. 일반 풀백은 depth 자체가 품질 신호.
                        # [2026-05-02] Golden v3 활성 시 우회 — v3 차원 A가 price_bottom_ok 평가.
                        #   실측: 5.5분에 SWING + price_bottom 미확인 차단 93건 → v3 평가 빈도 크게 저해.
                        #   v3 dim_a(45점)에 price_bottom_ok 가중치 포함되어 점수 부족 시 자연 차단.
                        #   추가로 dim_a≥(20~30) 임계값 가드가 SWING 품질 보증.
                        _is_swing_entry = getattr(_pb_for_gs, "is_swing_pullback", False)
                        if not _gv3_pre_gate and not pullback_price_bottom_triggered and _is_swing_entry:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "golden_no_price_bottom",
                                    "cvd_10s": round(signal.cvd_10s or 0.0),
                                    "pullback_ratio": round(_pb_ratio_hard or 0.0, 4),
                                    "is_swing": True,
                                },
                            )
                            continue
                        # [2026-04-30] ① 하드 차단 C: PA < 0 — 가격 가속도 음수(하락 중) 진입 차단
                        #   근거: DRIFT(PA=-0.000129) — 가속도가 음수이면 반등이 아닌 하락 모멘텀 지속 중
                        #   ★7 별점 실패만으로는 부족 → PA < 0이면 완전 차단
                        _pa_hard = signal.pa or 0.0
                        if _pa_hard < 0.0:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "golden_pa_negative_block",
                                    "pa": _pa_hard,
                                },
                            )
                            continue
                        # ② ★9 segment_model_score 미리 계산 (golden gate에서 사용 시)
                        _gs_seg_score = 0.0
                        if _gs_seg_min > 0 and segment_model is not None:
                            try:
                                _gs_seg_score = float(segment_model.predict_proba(segment_model_features))
                            except Exception:
                                _gs_seg_score = 0.0
                        # ③ Relative 지표 계산 (히스토리 20개 미만이면 None → 절대값 fallback)
                        _hist = market_indicator_history[market]
                        _rvi_pct = compute_rvi_percentile(
                            signal.rvi or 0.0, _hist["rvi_spike"]
                        ) if _gs_rvi_pct_min > 0 else None
                        _cvd_rel = compute_relative(
                            signal.cvd_10s or 0.0, _hist["cvd_10s"]
                        ) if _gs_cvd_rel_min > 0 else None
                        _pa_rel = compute_relative(
                            signal.pa or 0.0, _hist["pa"]
                        ) if _gs_pa_rel_min > 0 else None
                        _slope_rel = compute_relative(
                            signal.cvd_slope_30s or 0.0, _hist["cvd_slope"]
                        ) if _gs_slope_rel_min > 0 else None
                        # [2026-05-02] Golden v3 분기 — 100점 다차원 점수제 vs 기존 9성
                        _gv3_enabled = bool(getattr(settings, "golden_v3_enabled", False))
                        _pb_ratio_gs = getattr(_pb_for_gs, "pullback_ratio", None) if _pb_for_gs else None
                        _rvi_val = signal.rvi or 0.0
                        # gv3 변수 초기화 (else 분기 진입 시 trades.jsonl 로깅 방어용)
                        _gv3_total = None
                        _gv3_dim_a = None
                        _gv3_dim_b = None
                        _gv3_dim_c = None
                        _gv3_dim_d = None
                        _gv3_tier = None
                        _gv3_threshold = None
                        _gv3_dim_a_min = None
                        _gv3_score_adjust = 0.0
                        _gv3_position_mult = 1.0
                        _gv3_breakdown = None
                        # [2026-05-02] Golden v3.5 — armed-window 메타 (진입 trades.jsonl 로깅용)
                        _armed_wait_sec: float | None = None
                        _armed_to_entry_drop_pct: float | None = None
                        _armed_max_drop_pct: float | None = None
                        if _gv3_enabled:
                            # ── Phase 3: v3 점수 + 티어 임계값 게이트 ──────────────
                            _gv3_tier = getattr(_pb_for_gs, "depth_tier", "mid") if _pb_for_gs else "mid"

                            # ═══════════════════════════════════════════════════════
                            # [2026-05-11 v5] Tier-Adaptive Golden Entry — 강제 게이트
                            # ═══════════════════════════════════════════════════════
                            _v5_enabled = bool(getattr(settings, "golden_v5_enabled", False))
                            if _v5_enabled:
                                # ── V5-G1: 시나리오 차단 (S4_LOW_MOMO / S5_OVERHEAT / S2_WIDE_SPREAD) ──
                                _v5_blocked = str(getattr(settings, "golden_v5_blocked_scenarios", ""))
                                _v5_blocked_set = {s.strip() for s in _v5_blocked.split(",") if s.strip()}
                                _scenario_id = str(getattr(signal, "scenario_id", "") or "")
                                if _v5_blocked_set and _scenario_id in _v5_blocked_set:
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "golden_v5_scenario_blocked",
                                            "scenario_id": _scenario_id,
                                            "blocked_set": sorted(_v5_blocked_set),
                                            "tier": _gv3_tier,
                                        },
                                    )
                                    continue

                                # ── V5-G2: 동일 마켓 손실 쿨다운 ──────────────────
                                #   직전 손실 거래 후 같은 코인 N초간 재진입 차단.
                                #   _GV5_LOSS_COOLDOWN: {market: cooldown_until_ts}
                                _v5_cooldown_sec = float(getattr(settings, "golden_v5_same_market_loss_cooldown_sec", 0.0))
                                if _v5_cooldown_sec > 0.0:
                                    _v5_loss_dict = globals().setdefault("_GV5_LOSS_COOLDOWN", {})
                                    _cooldown_until = float(_v5_loss_dict.get(market, 0.0))
                                    if now_ts < _cooldown_until:
                                        await log_event(
                                            decision_log_path,
                                            {
                                                "ts": time.time(),
                                                "market": market,
                                                "status": "skip",
                                                "reason": "golden_v5_same_market_loss_cooldown",
                                                "cooldown_remain_sec": round(_cooldown_until - now_ts, 1),
                                                "tier": _gv3_tier,
                                            },
                                        )
                                        continue

                                # ── V5-G3: price_bottom_ok 강제 (no_swing 케이스만) ──
                                _v5_bot_req = bool(getattr(settings, "golden_v5_price_bottom_required", False))
                                _v5_is_swing = bool(locals().get("_is_swing_entry", False))
                                if _v5_bot_req and (not _v5_is_swing) and (not pullback_price_bottom_triggered):
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "golden_v5_price_bottom_required",
                                            "tier": _gv3_tier,
                                            "is_swing": _v5_is_swing,
                                        },
                                    )
                                    continue
                            # ═══════════════════════════════════════════════════════

                            # CVD slope_reversal: cvd_slope_30s 가 음→양 전환 추정 (절대값 양수면 OK)
                            _slope_val = signal.cvd_slope_30s or 0.0
                            _slope_reversal = _slope_val > 0.0
                            _spread_pct_v3 = float(getattr(signal, "spread_pct", 0.0) or 0.0)
                            _gv3 = compute_golden_score_v3(
                                price_bottom_ok=bool(pullback_price_bottom_triggered),
                                cvd_slope_reversal=_slope_reversal,
                                pa=float(signal.pa or 0.0),
                                pct_change_60s=float(_pct_gs),
                                cvd_krw=float(_cvd_krw),
                                cvd_relative=_cvd_rel,
                                trade_imbalance=float(getattr(signal, "trade_imbalance", 0.0) or 0.0),
                                rvi=float(_rvi_val),
                                intra_rvi=float(_intra_gs),
                                spread_pct=_spread_pct_v3,
                                rule_score=float(rule_score),
                                segment_score=float(_gs_seg_score),
                                pullback_ratio=float(_pb_ratio_gs) if _pb_ratio_gs is not None else 0.5,
                            )
                            _gv3_total = _gv3["total"]
                            _gv3_dim_a = _gv3["dim_a"]
                            _gv3_dim_b = _gv3["dim_b"]
                            _gv3_dim_c = _gv3["dim_c"]
                            _gv3_dim_d = _gv3["dim_d"]
                            _gv3_breakdown = _gv3["breakdown"]
                            # 티어별 임계값 (총점, dim_a 최소)
                            _gv3_threshold, _gv3_dim_a_min = get_golden_v3_tier_threshold(_gv3_tier, settings)
                            _gv3_position_mult = _pullback_tier_position_mult(settings, _gv3_tier)
                            # ── Phase 4: 무거래 시간 동적 보정 ────────────────────
                            if bool(getattr(settings, "golden_v3_no_trade_adjust_enabled", True)):
                                _last_entry_ts = globals().get("_GV3_LAST_ENTRY_TS", 0.0)
                                _hours_since = (now_ts - _last_entry_ts) / 3600.0 if _last_entry_ts > 0 else 0.0
                                if _hours_since >= 12.0:
                                    _gv3_score_adjust = float(getattr(settings, "golden_v3_no_trade_12h_adjust", -15.0))
                                elif _hours_since >= 6.0:
                                    _gv3_score_adjust = float(getattr(settings, "golden_v3_no_trade_6h_adjust", -12.0))
                                elif _hours_since >= 3.0:
                                    _gv3_score_adjust = float(getattr(settings, "golden_v3_no_trade_3h_adjust", -7.0))
                                elif _hours_since >= 1.0:
                                    _gv3_score_adjust = float(getattr(settings, "golden_v3_no_trade_1h_adjust", -3.0))
                                else:
                                    _gv3_score_adjust = 0.0
                            _eff_threshold = max(0.0, _gv3_threshold + _gv3_score_adjust)
                            _eff_dim_a_min = max(0.0, _gv3_dim_a_min + _gv3_score_adjust * 0.5)
                            # 호환용 정수 _gs (trades.jsonl 기존 필드 보존)
                            _gs = int(round(_gv3_total))
                            _ratio_penalty_applied = False
                            _no_bottom_penalty = (not pullback_price_bottom_triggered) and (not _is_swing_entry)
                            # 게이트 1: 총점
                            if _gv3_total < _eff_threshold:
                                await log_event(
                                    decision_log_path,
                                    {
                                        "ts": time.time(),
                                        "market": market,
                                        "status": "skip",
                                        "reason": "golden_v3_score_low",
                                        "gv3_total": _gv3_total,
                                        "gv3_threshold": round(_eff_threshold, 2),
                                        "gv3_tier": _gv3_tier,
                                        "gv3_dim_a": _gv3_dim_a,
                                        "gv3_dim_b": _gv3_dim_b,
                                        "gv3_dim_c": _gv3_dim_c,
                                        "gv3_dim_d": _gv3_dim_d,
                                        "gv3_score_adjust": _gv3_score_adjust,
                                        "gv3_breakdown": _gv3_breakdown,
                                        "gs_depth_pct": round(_pb_depth_gs * 100, 2),
                                        "gs_pullback_ratio": round(_pb_ratio_gs, 4) if _pb_ratio_gs is not None else None,
                                        "coin_profile": coin_profile_meta.get("coin_profile"),
                                    },
                                )
                                continue
                            # 게이트 2: dim_a (반등 신호 차원) — 작은 풀백일수록 강한 반등 필수
                            if _gv3_dim_a < _eff_dim_a_min:
                                await log_event(
                                    decision_log_path,
                                    {
                                        "ts": time.time(),
                                        "market": market,
                                        "status": "skip",
                                        "reason": "golden_v3_dim_a_weak",
                                        "gv3_total": _gv3_total,
                                        "gv3_dim_a": _gv3_dim_a,
                                        "gv3_dim_a_min": round(_eff_dim_a_min, 2),
                                        "gv3_tier": _gv3_tier,
                                        "gv3_threshold": round(_eff_threshold, 2),
                                        "gv3_score_adjust": _gv3_score_adjust,
                                        "gv3_breakdown": _gv3_breakdown,
                                        "gs_depth_pct": round(_pb_depth_gs * 100, 2),
                                        "coin_profile": coin_profile_meta.get("coin_profile"),
                                    },
                                )
                                continue
                            # [2026-05-02] 게이트 3 (Golden v3.5): Armed-Window 진입 confirmation
                            #   v3 점수 통과 신호를 즉시 진입하지 않고 "추가 하락 → 횡보 →
                            #   반등 전환"이 확인된 시점에 진입한다. 14건 분석에서 12/12 거래가
                            #   진입 후 60s 내 평균 -0.44% 추가 하락 → 100% 조기 진입 패턴 검출.
                            if bool(getattr(settings, "golden_v3_armed_enabled", True)):
                                _armed_max_wait = float(getattr(settings, "golden_v3_armed_max_wait_sec", 180.0))
                                _armed_required_drop = float(getattr(settings, "golden_v3_armed_required_drop_pct", 0.003))
                                _armed_reject_drop = float(getattr(settings, "golden_v3_armed_reject_drop_pct", 0.005))
                                _armed_uptrend_window = float(getattr(settings, "golden_v3_armed_uptrend_window_sec", 30.0))
                                # [v4.0] 자기참조 V자 (deprecated, 기본 0=비활성)
                                _armed_v_drop = float(getattr(settings, "golden_v3_armed_v_drop_pct", 0.0))
                                _armed_v_recovery = float(getattr(settings, "golden_v3_armed_v_recovery_pct", 0.0))
                                _armed_intra_rvi_max = float(getattr(settings, "golden_v3_armed_intra_rvi_max", 5.0))
                                # [v4.1] armed 시점 *이전* V자 검증 — 진짜 반등 시작점 식별
                                _armed_prior_window = float(getattr(settings, "golden_v3_armed_prior_window_sec", 60.0))
                                _armed_prior_drop_min = float(getattr(settings, "golden_v3_armed_prior_drop_min_pct", 0.005))
                                _armed_recovery_min = float(getattr(settings, "golden_v3_armed_recovery_min_pct", 0.002))
                                _armed_recovery_max = float(getattr(settings, "golden_v3_armed_recovery_max_pct", 0.010))
                                _gv3_armed_dict = globals().setdefault("_GV3_ARMED", {})
                                _armed_state = _gv3_armed_dict.get(market)

                                # [F2] 저가 코인 tick 슬리피지 가드 — armed 등록 전 차단.
                                # tick_size / price 비율이 임계 이상이면 1 tick 슬리피지가
                                # TP/SL을 무력화시킬 수 있어 진입을 거부한다.
                                _f2_min_tick_pct = float(getattr(settings, "golden_v3_min_tick_pct", 0.0))
                                if _armed_state is None and _f2_min_tick_pct > 0.0 and last_price > 0:
                                    if last_price < 10:
                                        _f2_tick = 0.01
                                    elif last_price < 100:
                                        _f2_tick = 0.1
                                    elif last_price < 1000:
                                        _f2_tick = 1.0
                                    elif last_price < 10000:
                                        _f2_tick = 5.0
                                    elif last_price < 50000:
                                        _f2_tick = 10.0
                                    elif last_price < 100000:
                                        _f2_tick = 50.0
                                    elif last_price < 500000:
                                        _f2_tick = 100.0
                                    elif last_price < 1000000:
                                        _f2_tick = 500.0
                                    else:
                                        _f2_tick = 1000.0
                                    _f2_tick_pct = _f2_tick / last_price
                                    if _f2_tick_pct >= _f2_min_tick_pct:
                                        await log_event(
                                            decision_log_path,
                                            {
                                                "ts": time.time(),
                                                "market": market,
                                                "status": "skip",
                                                "reason": "golden_v3_tick_too_wide",
                                                "last_price": last_price,
                                                "tick_size": _f2_tick,
                                                "tick_pct": round(_f2_tick_pct * 100, 4),
                                                "min_tick_pct": round(_f2_min_tick_pct * 100, 4),
                                            },
                                        )
                                        continue

                                # [F5] D 컨텍스트 최소조건 — D ≥ dim_d_min OR intra_rvi_projected ≥ projected_min.
                                # 둘 다 미달이면 추세/모멘텀 약한 신호로 보고 차단.
                                _f5_dim_d_min = float(getattr(settings, "golden_v3_dim_d_min", 0.0))
                                _f5_proj_min = float(getattr(settings, "golden_v3_intra_rvi_projected_min", 0.0))
                                if _armed_state is None and (_f5_dim_d_min > 0.0 or _f5_proj_min > 0.0):
                                    _f5_dim_d_v = float(_gv3_dim_d) if _gv3_dim_d is not None else 0.0
                                    _f5_proj_raw = signal.intra_rvi_projected
                                    if _f5_proj_raw is None or float(_f5_proj_raw or 0.0) > 50.0:
                                        _f5_proj_v = float(signal.intra_rvi or 0.0)
                                    else:
                                        _f5_proj_v = float(_f5_proj_raw)
                                    _f5_dim_d_ok = (_f5_dim_d_min <= 0.0) or (_f5_dim_d_v >= _f5_dim_d_min)
                                    _f5_proj_ok = (_f5_proj_min <= 0.0) or (_f5_proj_v >= _f5_proj_min)
                                    if not (_f5_dim_d_ok or _f5_proj_ok):
                                        await log_event(
                                            decision_log_path,
                                            {
                                                "ts": time.time(),
                                                "market": market,
                                                "status": "skip",
                                                "reason": "golden_v3_context_weak",
                                                "gv3_dim_d": round(_f5_dim_d_v, 2),
                                                "intra_rvi_projected": round(_f5_proj_v, 2),
                                                "dim_d_min": _f5_dim_d_min,
                                                "intra_rvi_projected_min": _f5_proj_min,
                                            },
                                        )
                                        continue

                                if _armed_state is None:
                                    # [v4.1] armed 등록 시점에 직전 prior_window_sec 시계열에서 V자 패턴 추출.
                                    #   prior_min = 직전 N초 동안의 최저점 (V자 바닥)
                                    #   prior_max = 직전 N초 동안의 최고점 (V자 시작 또는 회복 후 정점)
                                    #   armed 직전에 V자 패턴이 있었다면 prior_min < prior_max이고
                                    #   현재가는 prior_min에서 일부 회복한 상태여야 진정한 반등.
                                    _prior_min = last_price
                                    _prior_max = last_price
                                    try:
                                        _ticks_prior = list(state.price_ticks) if state.price_ticks else []
                                        if _ticks_prior:
                                            _cutoff = now_ts - _armed_prior_window
                                            _vals = [float(p) for ts_, p in _ticks_prior if ts_ >= _cutoff]
                                            if _vals:
                                                _prior_min = min(_vals)
                                                _prior_max = max(_vals)
                                    except Exception:
                                        pass
                                    # v3 통과 신호 첫 도착 → armed 등록 후 다음 tick부터 confirmation 평가
                                    _gv3_armed_dict[market] = {
                                        "armed_ts": now_ts,
                                        "armed_price": last_price,
                                        "min_price": last_price,
                                        "prior_min": _prior_min,
                                        "prior_max": _prior_max,
                                        "gv3_total": _gv3_total,
                                        "gv3_tier": _gv3_tier,
                                        "entry_trigger": entry_trigger,
                                    }
                                    _prior_drop_pct = (
                                        (_prior_min - _prior_max) / _prior_max
                                        if _prior_max > 0
                                        else 0.0
                                    )
                                    _prior_recovery_pct = (
                                        (last_price - _prior_min) / _prior_min
                                        if _prior_min > 0
                                        else 0.0
                                    )
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "golden_v3_armed",
                                            "armed_price": last_price,
                                            "prior_min": _prior_min,
                                            "prior_max": _prior_max,
                                            "prior_drop_pct": round(_prior_drop_pct, 5),
                                            "prior_recovery_pct": round(_prior_recovery_pct, 5),
                                            "gv3_total": _gv3_total,
                                            "gv3_tier": _gv3_tier,
                                        },
                                    )
                                    continue

                                # 이미 armed → confirmation 조건 평가
                                _armed_age = now_ts - float(_armed_state["armed_ts"])
                                _armed_price_v = float(_armed_state["armed_price"]) or last_price
                                _drop_from_armed = (last_price - _armed_price_v) / _armed_price_v
                                if last_price < float(_armed_state.get("min_price", last_price)):
                                    _armed_state["min_price"] = last_price
                                _max_drop = (
                                    float(_armed_state["min_price"]) - _armed_price_v
                                ) / _armed_price_v  # 음수 = 하락폭

                                # 거부 1: 시간 초과
                                if _armed_age > _armed_max_wait:
                                    _gv3_armed_dict.pop(market, None)
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "golden_v3_armed_timeout",
                                            "armed_age_sec": round(_armed_age, 1),
                                            "max_drop_pct": round(_max_drop * 100, 3),
                                        },
                                    )
                                    continue
                                # 거부 2: 추가 하락 reject_drop_pct 이상
                                if _drop_from_armed <= -_armed_reject_drop:
                                    _gv3_armed_dict.pop(market, None)
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "golden_v3_armed_rejected",
                                            "drop_from_armed_pct": round(_drop_from_armed * 100, 3),
                                            "armed_age_sec": round(_armed_age, 1),
                                        },
                                    )
                                    continue

                                # ── [v4.1] Floor Detection — armed 시점 *이전* V자 검증 (5 AND) ──
                                # ① 직전 N초 V자 drop:  prior_min/prior_max 비율 ≤ -prior_drop_min_pct
                                # ② 현재 회복률:        last_price/prior_min ≥ recovery_min_pct
                                # ③ 회복 비추격:        last_price/prior_min < recovery_max_pct
                                # ④ CVD turn:          cvd_10s > 0
                                # ⑤ 30s 양봉:          ut_close > ut_open
                                # ⑥ RVI 비과열:         intra_rvi_now < intra_rvi_max
                                _prior_min_v = float(_armed_state.get("prior_min", last_price))
                                _prior_max_v = float(_armed_state.get("prior_max", last_price))
                                _prior_drop_pct_v = (
                                    (_prior_min_v - _prior_max_v) / _prior_max_v
                                    if _prior_max_v > 0
                                    else 0.0
                                )
                                _prior_recovery_pct_v = (
                                    (last_price - _prior_min_v) / _prior_min_v
                                    if _prior_min_v > 0
                                    else 0.0
                                )
                                # ① 직전 V자 drop (음수, prior_drop_min_pct는 양수로 입력 → 비교 시 -로)
                                _armed_cond_prior_v_drop = _prior_drop_pct_v <= -_armed_prior_drop_min
                                # ② 현재 회복률 (양수)
                                _armed_cond_recovery_min = _prior_recovery_pct_v >= _armed_recovery_min
                                # ③ 회복 비추격 (recovery_max 미만이어야 함, 0이면 무한대 허용)
                                _armed_cond_recovery_not_overdone = (
                                    _armed_recovery_max <= 0.0
                                    or _prior_recovery_pct_v < _armed_recovery_max
                                )
                                # ⑤ 30s 양봉
                                _ut_open: float | None = None
                                _ut_close: float | None = None
                                _armed_cond_uptrend = False
                                try:
                                    _ticks = list(state.price_ticks) if state.price_ticks else []
                                    if _ticks:
                                        _ut_close = float(_ticks[-1][1])
                                        _ut_cutoff = now_ts - _armed_uptrend_window
                                        for _t_ts, _t_p in _ticks:
                                            if _t_ts >= _ut_cutoff:
                                                _ut_open = float(_t_p)
                                                break
                                        if _ut_open is not None and _ut_close is not None:
                                            _armed_cond_uptrend = _ut_close > _ut_open
                                except Exception:
                                    _armed_cond_uptrend = False
                                # ④ CVD turn
                                _armed_cond_cvd = (signal.cvd_10s or 0.0) > 0.0
                                # ⑥ RVI 비과열 — intra_rvi_projected 이상치 클립 (>50이면 fallback)
                                _intra_rvi_raw = signal.intra_rvi_projected
                                if _intra_rvi_raw is None or float(_intra_rvi_raw or 0.0) > 50.0:
                                    _intra_rvi_now = signal.intra_rvi or 0.0
                                else:
                                    _intra_rvi_now = _intra_rvi_raw
                                _armed_cond_rvi_ok = float(_intra_rvi_now or 0.0) < _armed_intra_rvi_max

                                # [v4.0 잔존] 자기참조 v_drop/v_recovery — 임계 0이면 통과
                                _min_price_v = float(_armed_state.get("min_price", last_price))
                                _self_recovery_pct = (
                                    (last_price - _min_price_v) / _min_price_v
                                    if _min_price_v > 0
                                    else 0.0
                                )
                                _armed_cond_v_drop = (
                                    _armed_v_drop <= 0.0 or _max_drop <= -_armed_v_drop
                                )
                                _armed_cond_v_recovery = (
                                    _armed_v_recovery <= 0.0 or _self_recovery_pct >= _armed_v_recovery
                                )

                                _armed_all_ok = (
                                    _armed_cond_prior_v_drop
                                    and _armed_cond_recovery_min
                                    and _armed_cond_recovery_not_overdone
                                    and _armed_cond_cvd
                                    and _armed_cond_uptrend
                                    and _armed_cond_rvi_ok
                                    and _armed_cond_v_drop
                                    and _armed_cond_v_recovery
                                )

                                if not _armed_all_ok:
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "golden_v3_armed_waiting",
                                            "armed_age_sec": round(_armed_age, 1),
                                            "drop_from_armed_pct": round(_drop_from_armed * 100, 3),
                                            "max_drop_pct": round(_max_drop * 100, 3),
                                            "prior_drop_pct": round(_prior_drop_pct_v * 100, 3),
                                            "prior_recovery_pct": round(_prior_recovery_pct_v * 100, 3),
                                            "cond_prior_v_drop": _armed_cond_prior_v_drop,
                                            "cond_recovery_min": _armed_cond_recovery_min,
                                            "cond_recovery_not_overdone": _armed_cond_recovery_not_overdone,
                                            "cond_cvd": _armed_cond_cvd,
                                            "cond_uptrend": _armed_cond_uptrend,
                                            "cond_rvi_ok": _armed_cond_rvi_ok,
                                            "intra_rvi_now": round(float(_intra_rvi_now or 0.0), 2),
                                        },
                                    )
                                    continue

                                # 모든 조건 충족 → confirmation OK, 진입 진행
                                _armed_wait_sec = round(_armed_age, 2)
                                _armed_to_entry_drop_pct = round(_drop_from_armed, 5)
                                _armed_max_drop_pct = round(_max_drop, 5)

                                # ─── [V5-G4] 티어별 armed_wait 최소시간 강제 ───
                                #   tiny=5초, shallow=3초, mid=2초, deep=1초
                                #   armed 직후(<0.5초) 즉시 진입 패턴 차단 — V자 안정화 대기.
                                if _v5_enabled:
                                    _v5_wait_map = {
                                        "tiny":    float(getattr(settings, "golden_v5_armed_wait_min_tiny", 5.0)),
                                        "mini":    float(getattr(settings, "golden_v5_armed_wait_min_tiny", 5.0)),
                                        "shallow": float(getattr(settings, "golden_v5_armed_wait_min_shallow", 3.0)),
                                        "mid":     float(getattr(settings, "golden_v5_armed_wait_min_mid", 2.0)),
                                        "deep":    float(getattr(settings, "golden_v5_armed_wait_min_deep", 1.0)),
                                    }
                                    _v5_wait_min = _v5_wait_map.get(_gv3_tier, 2.0)
                                    if _armed_age < _v5_wait_min:
                                        await log_event(
                                            decision_log_path,
                                            {
                                                "ts": time.time(),
                                                "market": market,
                                                "status": "skip",
                                                "reason": "golden_v5_armed_wait_too_short",
                                                "tier": _gv3_tier,
                                                "armed_age_sec": round(_armed_age, 2),
                                                "min_wait_sec": _v5_wait_min,
                                                "gv3_total": _gv3_total,
                                            },
                                        )
                                        # disarm 하지 않고 유지 — 다음 틱에 다시 평가 (wait 충족까지)
                                        continue

                                _gv3_armed_dict.pop(market, None)
                                await log_event(
                                    decision_log_path,
                                    {
                                        "ts": time.time(),
                                        "market": market,
                                        "status": "armed_confirmed",
                                        "reason": "golden_v3_armed_pass",
                                        "armed_wait_sec": _armed_wait_sec,
                                        "armed_to_entry_drop_pct": _armed_to_entry_drop_pct,
                                        "armed_max_drop_pct": _armed_max_drop_pct,
                                        "prior_drop_pct": round(_prior_drop_pct_v, 5),
                                        "prior_recovery_pct": round(_prior_recovery_pct_v, 5),
                                        "intra_rvi_now": round(float(_intra_rvi_now or 0.0), 2),
                                        "gv3_total": _gv3_total,
                                        "gv3_tier": _gv3_tier,
                                    },
                                )
                        else:
                            # ── 기존 9성 점수 (golden_v3_enabled=False 롤백 경로) ──
                            _gs = 0
                            _rvi_ok_abs = _gs_rvi_min <= _rvi_val <= _gs_rvi_max
                            _rvi_ok_pct = (_gs_rvi_pct_min > 0 and _rvi_pct is not None and _rvi_pct >= _gs_rvi_pct_min)
                            _gs += 1 if (_rvi_ok_abs or _rvi_ok_pct) else 0                                         # ★1
                            _cvd_ok_abs = _gs_cvd_krw_min > 0 and _cvd_krw >= _gs_cvd_krw_min
                            _cvd_ok_rel = (_gs_cvd_rel_min > 0 and _cvd_rel is not None and _cvd_rel >= _gs_cvd_rel_min)
                            _gs += 1 if (_cvd_ok_abs or _cvd_ok_rel) else 0                                         # ★2
                            _gs += 1 if _pb_depth_gs >= _gs_depth_min else 0                                        # ★3
                            _gs += 1 if rule_score >= _gs_rule_min else 0                                           # ★4
                            _gs += 1 if _pct_gs >= _gs_pct_min else 0                                               # ★5
                            _gs += 1 if (_intra_gs < _gs_intra_max or _intra_gs == 0) else 0                        # ★6
                            _pa_ok_abs = (signal.pa or 0.0) > _gs_pa_min
                            _pa_ok_rel = (_gs_pa_rel_min > 0 and _pa_rel is not None and _pa_rel >= _gs_pa_rel_min)
                            _gs += 1 if (_pa_ok_abs or _pa_ok_rel) else 0                                           # ★7
                            _slope_ok_abs = _gs_slope_min >= 0 and (signal.cvd_slope_30s or 0) >= _gs_slope_min
                            _slope_ok_rel = (_gs_slope_rel_min > 0 and _slope_rel is not None and _slope_rel >= _gs_slope_rel_min)
                            _gs += 1 if (_slope_ok_abs or _slope_ok_rel) else 0                                     # ★8
                            _gs += 1 if _gs_seg_min > 0 and _gs_seg_score >= _gs_seg_min else 0                     # ★9
                            _ratio_penalty_applied = False
                            if _gs_ratio_penalty and _pb_ratio_gs is not None and _pb_ratio_gs >= _gs_ratio_thr:
                                _gs -= 1
                                _ratio_penalty_applied = True
                            _no_bottom_penalty = False
                            if not pullback_price_bottom_triggered and not _is_swing_entry:
                                _gs -= 1
                                _no_bottom_penalty = True
                            if _gs < _effective_golden_min:
                                await log_event(
                                    decision_log_path,
                                    {
                                        "ts": time.time(),
                                        "market": market,
                                        "status": "skip",
                                        "reason": "golden_score_low",
                                        "golden_score": _gs,
                                        "golden_score_min": _effective_golden_min,
                                        "gs_rvi": round(_rvi_val, 2),
                                        "gs_rvi_max": round(_gs_rvi_max, 2),
                                        "gs_rvi_pct": round(_rvi_pct, 3) if _rvi_pct is not None else None,
                                        "gs_cvd_krw": round(_cvd_krw),
                                        "gs_cvd_rel": round(_cvd_rel, 3) if _cvd_rel is not None else None,
                                        "gs_depth_pct": round(_pb_depth_gs * 100, 2),
                                        "gs_rule_score": round(rule_score, 1),
                                        "gs_pct_change": round(_pct_gs * 100, 4),
                                        "gs_intra_rvi": round(_intra_gs, 2),
                                        "gs_pa": round(signal.pa or 0.0, 6),
                                        "gs_pa_rel": round(_pa_rel, 3) if _pa_rel is not None else None,
                                        "gs_cvd_slope": round(signal.cvd_slope_30s or 0, 1),
                                        "gs_slope_rel": round(_slope_rel, 3) if _slope_rel is not None else None,
                                        "gs_segment": round(_gs_seg_score, 4),
                                        "gs_ratio_penalty": _ratio_penalty_applied,
                                        "gs_no_bottom_penalty": _no_bottom_penalty,
                                        "gs_pullback_ratio": round(_pb_ratio_gs, 4) if _pb_ratio_gs is not None else None,
                                        "gs_daily_count": market_daily_entry_count.get(market, 0),
                                        "gs_rate_24h": round(market_change_rate_24h.get(market, 0.0) * 100, 2),
                                        "coin_profile": coin_profile_meta.get("coin_profile"),
                                    },
                                )
                                continue
                    else:
                        _gs = -1  # golden_score 비활성 시 로깅용 마커
                        _cvd_krw = (signal.cvd_10s or 0.0) * (last_price or 1.0)
                        _rvi_pct = None
                        _cvd_rel = None
                        _pa_rel = None
                        _slope_rel = None
                        # gv3 변수도 초기화 (golden 비활성 진입에서도 안전 로깅)
                        _gv3_total = None
                        _gv3_dim_a = None
                        _gv3_dim_b = None
                        _gv3_dim_c = None
                        _gv3_dim_d = None
                        _gv3_tier = None
                        _gv3_threshold = None
                        _gv3_dim_a_min = None
                        _gv3_score_adjust = 0.0
                        _gv3_position_mult = 1.0
                        _gv3_breakdown = None
                    prev_reason = last_entry_reason_by_market.get(market)
                    if prev_reason != reason:
                        last_entry_reason_by_market[market] = reason
                        await log_event(
                            error_log_path,
                            {
                                "ts": time.time(),
                                "context": "signal_transition",
                                "market": market,
                                "from_reason": prev_reason or "init",
                                "to_reason": reason,
                                "zone": signal.zone.zone,
                                "rvi": signal.rvi,
                                "pa": signal.pa,
                                "obp": signal.obp,
                                "trade_imbalance": signal.trade_imbalance,
                                "cvd_10s": signal.cvd_10s,
                                "cvd_30s": signal.cvd_30s,
                                "cvd_slope_30s": signal.cvd_slope_30s,
                                "pct_change_60s": signal.pct_change_60s,
                            },
                        )
                    if settings.spike_arm_enabled:
                        armed = armed_spikes.get(market)
                        if armed and now_ts - armed.armed_ts > settings.spike_arm_expire_sec:
                            armed_spikes.pop(market, None)
                            armed = None
                            if loop_counter % settings.debug_signal_every == 0:
                                await log_event(
                                    decision_log_path,
                                    {
                                        "ts": time.time(),
                                        "market": market,
                                        "status": "skip",
                                        "reason": "spike_arm_expired",
                                    },
                                )
                        arm_ready = (
                            signal.pct_change_60s is not None
                            and signal.pct_change_60s >= settings.spike_arm_change_min_pct
                            and signal.rvi is not None
                            and signal.rvi >= settings.spike_arm_rvi_min
                            and signal.trade_imbalance is not None
                            and signal.trade_imbalance >= settings.spike_arm_trade_imbalance_min
                        )
                        # Intra-Minute RVI 조기 ARM: 현재 분봉 폭발적 거래량 감지 시 즉시 ARM
                        # (일반 arm_ready 조건 불충족이어도 intra_rvi 기준 충족 시 ARM 가능)
                        intra_arm_ready = (
                            getattr(settings, "spike_arm_intra_rvi_enabled", True)
                            and signal.intra_rvi_projected is not None
                            and signal.intra_rvi_projected >= settings.spike_arm_intra_rvi_min
                            and signal.trade_imbalance is not None
                            and signal.trade_imbalance >= settings.spike_arm_trade_imbalance_min
                        )
                        if armed is None and (arm_ready or intra_arm_ready):
                            breakout_ref = _recent_high_price(
                                state.price_ticks,
                                settings.spike_confirm_breakout_lookback_sec,
                            )
                            if breakout_ref is None:
                                breakout_ref = last_price
                            armed = ArmedSpike(
                                armed_ts=now_ts,
                                arm_price=last_price,
                                breakout_ref_price=breakout_ref,
                            )
                            armed_spikes[market] = armed
                            recent_entry_reasons.append((time.time(), "spike_armed"))
                            await log_event(
                                spike_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "stage": "armed",
                                    "zone": signal.zone.zone,
                                    "pct_change_60s": signal.pct_change_60s,
                                    "rvi": signal.rvi,
                                    "intra_rvi": signal.intra_rvi,
                                    "intra_rvi_projected": signal.intra_rvi_projected,
                                    "intra_arm_used": intra_arm_ready and not arm_ready,
                                    "trade_imbalance": signal.trade_imbalance,
                                    "trade_imbalance_raw": signal.trade_imbalance_raw,
                                    "input_state": input_state,
                                    "arm_price": last_price,
                                    "breakout_ref_price": breakout_ref,
                                },
                            )
                    if signal.zone.should_enter or pullback_ready or (
                        signal.pct_change_60s is not None and signal.pct_change_60s >= 0.01
                    ):
                        recent_entry_reasons.append(
                            (time.time(), "ok" if effective_ok else effective_reason)
                        )
                        await log_event(
                            spike_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "zone": signal.zone.zone,
                                "pct_change_60s": signal.pct_change_60s,
                                "rvi": signal.rvi,
                                "pa": signal.pa,
                                "obp": signal.obp,
                                "best_share": signal.best_share,
                                "spread_pct": signal.spread_pct,
                                "trade_imbalance": signal.trade_imbalance,
                                "trade_imbalance_raw": signal.trade_imbalance_raw,
                                "cvd_10s": signal.cvd_10s,
                                "cvd_30s": signal.cvd_30s,
                                "cvd_slope_30s": signal.cvd_slope_30s,
                                "pullback_ready": pullback_ready,
                                "pullback_entry_ok": pullback_entry_ok,
                                "pullback_block_reason": pullback_block_reason or None,
                                "is_swing_pullback": pullback_is_swing,
                                "price_bottom_ok": pullback_price_bottom_triggered,
                                "pullback_depth_tier": getattr(pb, "depth_tier", None) if pb else None,
                                "pullback_depth_pct": round(getattr(pb, "depth_pct", 0.0), 4) if pb else None,
                                "sector": sector_name,
                                "sector_pair_ready": sector_pair_ready,
                                "sector_pair_entry_ok": sector_pair_entry_ok,
                                "sector_pair_block_reason": sector_pair_block_reason or None,
                                "entry_ok": effective_ok,
                                "entry_reason": effective_reason,
                                "entry_trigger_candidate": entry_trigger,
                                "input_state": input_state,
                                "fast_lane_used": fast_lane_used,
                            },
                        )
                    if loop_counter % settings.debug_signal_every == 0 and market == "KRW-BTC":
                        await log_event(
                            error_log_path,
                            {
                                "ts": time.time(),
                                "context": "signal_debug",
                                "market": market,
                                "price": last_price,
                                "zone": signal.zone.zone,
                                "rvi": signal.rvi,
                                "pa": signal.pa,
                                "obp": signal.obp,
                                "best_share": signal.best_share,
                                "spread_pct": signal.spread_pct,
                                "trade_imbalance": signal.trade_imbalance,
                                "trade_imbalance_raw": signal.trade_imbalance_raw,
                                "cvd_10s": signal.cvd_10s,
                                "cvd_30s": signal.cvd_30s,
                                "cvd_slope_30s": signal.cvd_slope_30s,
                            },
                        )
                    if not effective_ok:
                        if stale_trade_soft and (
                            signal.zone.should_enter
                            or pullback_ready
                            or (
                                signal.pct_change_60s is not None
                                and signal.pct_change_60s >= 0.01
                            )
                        ):
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "stale_trade_block",
                                    "block_reason": effective_reason,
                                    "input_state": input_state,
                                    "last_trade_age": last_trade_age,
                                    "recent_trades": len(state.recent_trades),
                                },
                            )
                        if signal.zone.should_enter or pullback_ready or sector_pair_ready:
                            _decision_evt = {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": effective_reason,
                                # [2026-04-17] Tier 분석 가시성: skip 로그에도 tier/depth 기록
                                "pullback_depth_tier": getattr(pb, "depth_tier", None) if pb else None,
                                "pullback_depth_pct": round(getattr(pb, "depth_pct", 0.0), 4) if pb else None,
                                "tier_escalating": bool(getattr(pb, "tier_escalating", False)) if pb else False,
                            }
                            # [2026-04-17] Coin Profile 관측 필드 (report --by-profile 집계용)
                            if coin_profile_meta:
                                _decision_evt.update({
                                    "coin_profile": coin_profile_meta.get("coin_profile"),
                                    "rank_band": coin_profile_meta.get("rank_band"),
                                    "atr_band": coin_profile_meta.get("atr_band"),
                                    "price_band": coin_profile_meta.get("price_band"),
                                    "coin_rank": coin_profile_meta.get("rank"),
                                    "atr_1h_pct": coin_profile_meta.get("atr_1h_pct"),
                                })
                            await log_event(decision_log_path, _decision_evt)
                        continue
                    if settings.spike_arm_enabled and not pullback_entry_ok:
                        if sector_pair_entry_ok:
                            pass
                        else:
                            armed = armed_spikes.get(market)
                            if armed is None:
                                if (signal.zone.should_enter and loop_counter % settings.debug_signal_every == 0) or trace_confirm:
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "spike_not_armed",
                                            "rank": market_rank,
                                            "input_state": input_state,
                                            "pct_change_60s": signal.pct_change_60s,
                                            "rvi": signal.rvi,
                                        },
                                    )
                                continue
                            breakout_line = max(armed.arm_price, armed.breakout_ref_price) * (
                                1.0 + settings.spike_confirm_breakout_buffer_pct
                            )
                            confirm_rvi_required = _dynamic_confirm_rvi_min(
                                settings, signal.pct_change_60s
                            )
                            chase_pct = (
                                ((last_price - breakout_line) / breakout_line)
                                if breakout_line > 0
                                else 0.0
                            )
                            relaxed_rvi_required = confirm_rvi_required
                            relaxed_obp_min = settings.spike_confirm_obp_min
                            relaxed_pct_min = settings.spike_confirm_pct_change_60s_min
                            intra_confirm_boost = False
                            # Intra-Minute RVI Confirm 가속:
                            # projected RVI가 spike_confirm_intra_rvi_min 이상이면
                            # RVI 요건을 20% 완화 (이미 폭발적 거래량이 관측됨)
                            if (
                                getattr(settings, "spike_arm_intra_rvi_enabled", True)
                                and signal.intra_rvi_projected is not None
                                and signal.intra_rvi_projected >= settings.spike_confirm_intra_rvi_min
                            ):
                                intra_confirm_boost = True
                                relaxed_rvi_required = max(
                                    0.1, confirm_rvi_required * 0.80
                                )
                            stale_confirm_relaxed = False
                            if (
                                settings.stale_confirm_relax_enabled
                                and stale_trade_soft
                                and market_rank <= max(0, settings.stale_confirm_relax_top_n)
                            ):
                                stale_confirm_relaxed = True
                                stale_rvi_required = max(
                                    0.1, confirm_rvi_required * settings.stale_confirm_relax_rvi_mult
                                )
                                # intra_confirm_boost와 stale_relax 중 더 낮은(더 완화된) 값 적용
                                relaxed_rvi_required = min(relaxed_rvi_required, stale_rvi_required)
                                relaxed_obp_min = max(
                                    0.0, settings.spike_confirm_obp_min * settings.stale_confirm_relax_obp_mult
                                )
                                relaxed_pct_min = max(
                                    0.0,
                                    settings.spike_confirm_pct_change_60s_min
                                    * settings.stale_confirm_relax_pct_mult,
                                )
                            if (
                                entry_trigger == "breakout"
                                and stale_trade_soft
                                and settings.breakout_block_on_stale_trade
                            ):
                                breakout_confirm_streak[market] = 0
                                await log_event(
                                    decision_log_path,
                                    {
                                        "ts": time.time(),
                                        "market": market,
                                        "status": "skip",
                                        "reason": "breakout_stale_trade_block",
                                        "rank": market_rank,
                                        "input_state": input_state,
                                        "last_trade_age": last_trade_age,
                                    },
                                )
                                continue
                            # ARM 경과 시간 필터: 이미 수 분 전에 스파이크가 시작된 종목은
                            # 현재 진입 시 상승 끝물일 가능성이 높으므로 차단한다.
                            _breakout_max_arm_age = float(
                                getattr(settings, "breakout_max_arm_age_sec", 0.0)
                            )
                            if (
                                _breakout_max_arm_age > 0
                                and entry_trigger == "breakout"
                                and (now_ts - armed.armed_ts) > _breakout_max_arm_age
                            ):
                                breakout_confirm_streak[market] = 0
                                if (signal.zone.should_enter and loop_counter % settings.debug_signal_every == 0) or trace_confirm:
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "breakout_arm_too_old",
                                            "arm_age_sec": now_ts - armed.armed_ts,
                                            "max_arm_age_sec": _breakout_max_arm_age,
                                            "rank": market_rank,
                                            "input_state": input_state,
                                        },
                                    )
                                continue
                            cond_breakout = last_price >= breakout_line
                            cond_chase = chase_pct <= settings.spike_confirm_max_chase_pct
                            cond_rvi = (
                                signal.rvi is not None
                                and signal.rvi >= relaxed_rvi_required
                                and signal.rvi <= settings.spike_confirm_rvi_max
                            )
                            cond_obp = (
                                signal.obp is not None and signal.obp >= relaxed_obp_min
                            )
                            cond_pa = (
                                signal.pa is not None and signal.pa >= settings.spike_confirm_pa_min
                            )
                            trade_imbalance_ok = (
                                signal.trade_imbalance is not None
                                and signal.trade_imbalance >= settings.spike_confirm_trade_imbalance_min
                            )
                            stale_trade_fallback_used = False
                            if (
                                getattr(settings, "stale_trade_fallback_enabled", True)
                                and stale_trade_soft
                                and not trade_imbalance_ok
                            ):
                                # In trade-stale windows, keep confirm chain alive with
                                # price/orderbook strength and dynamic RVI checks.
                                trade_imbalance_ok = True
                                stale_trade_fallback_used = True
                            cond_buy_share = (
                                signal.trade_buy_share is None
                                or (
                                    signal.trade_buy_share >= settings.spike_confirm_buy_share_min
                                    and signal.trade_buy_share <= settings.spike_confirm_buy_share_max
                                )
                            )
                            cond_pct = (
                                signal.pct_change_60s is not None
                                and signal.pct_change_60s >= relaxed_pct_min
                                and signal.pct_change_60s <= settings.spike_confirm_pct_change_60s_max
                            )
                            confirm_ok = (
                                cond_breakout
                                and cond_chase
                                and cond_rvi
                                and cond_obp
                                and trade_imbalance_ok
                                and cond_pct
                            )
                            cond_score = True
                            breakout_score = _breakout_quality_score(
                                signal=signal,
                                breakout_line=breakout_line,
                                last_price=last_price,
                                chase_pct=chase_pct,
                                max_chase_pct=settings.spike_confirm_max_chase_pct,
                                rvi_required=relaxed_rvi_required,
                                obp_required=relaxed_obp_min,
                                pct_required=relaxed_pct_min,
                                imbalance_required=settings.spike_confirm_trade_imbalance_min,
                            )
                            if (
                                confirm_ok
                                and settings.breakout_score_gate_enabled
                                and entry_trigger == "breakout"
                                and breakout_score < settings.breakout_score_min
                            ):
                                cond_score = False
                                confirm_ok = False
                            if not confirm_ok:
                                prev_streak = breakout_confirm_streak.get(market, 0)
                                grace_ticks = max(
                                    0, int(getattr(settings, "spike_confirm_stale_trade_grace_ticks", 0))
                                )
                                if stale_trade_soft and grace_ticks > 0 and prev_streak > 0:
                                    breakout_confirm_streak[market] = max(0, prev_streak - 1)
                                else:
                                    breakout_confirm_streak[market] = 0
                                if (signal.zone.should_enter and loop_counter % settings.debug_signal_every == 0) or trace_confirm:
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "spike_wait_confirmation",
                                            "last_price": last_price,
                                            "breakout_line": breakout_line,
                                            "chase_pct": chase_pct,
                                            "rvi": signal.rvi,
                                            "intra_rvi": signal.intra_rvi,
                                            "intra_rvi_projected": signal.intra_rvi_projected,
                                            "intra_confirm_boost": intra_confirm_boost,
                                            "confirm_rvi_required": confirm_rvi_required,
                                            "relaxed_rvi_required": relaxed_rvi_required,
                                            "pct_change_60s": signal.pct_change_60s,
                                            "trade_buy_share": signal.trade_buy_share,
                                            "confirm_hold_ticks": breakout_confirm_streak.get(market, 0),
                                            "trade_imbalance": signal.trade_imbalance,
                                            "stale_trade_soft": stale_trade_soft,
                                            "stale_trade_fallback_used": stale_trade_fallback_used,
                                            "last_trade_age": last_trade_age,
                                            "rank": market_rank,
                                            "input_state": input_state,
                                            "cond_breakout": cond_breakout,
                                            "cond_chase": cond_chase,
                                            "cond_rvi": cond_rvi,
                                            "cond_obp": cond_obp,
                                            "cond_pa": cond_pa,
                                            "cond_trade_imbalance": trade_imbalance_ok,
                                            "cond_buy_share": cond_buy_share,
                                            "cond_pct": cond_pct,
                                            "cond_score": cond_score,
                                            "breakout_score": breakout_score,
                                            "breakout_score_min": settings.breakout_score_min,
                                            "rule_score_base": rule_score_base,
                                            "segment_boost": segment_boost,
                                            "rule_score": rule_score,
                                            "rule_score_tier": rule_score_tier,
                                            "stale_confirm_relaxed": stale_confirm_relaxed,
                                            "relaxed_rvi_required": relaxed_rvi_required,
                                            "relaxed_obp_min": relaxed_obp_min,
                                            "relaxed_pct_min": relaxed_pct_min,
                                        },
                                    )
                                if stale_trade_soft and signal.zone.should_enter:
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "stale_trade_confirm_block",
                                            "last_price": last_price,
                                            "breakout_line": breakout_line,
                                            "chase_pct": chase_pct,
                                            "rvi": signal.rvi,
                                            "confirm_rvi_required": confirm_rvi_required,
                                            "trade_imbalance": signal.trade_imbalance,
                                            "last_trade_age": last_trade_age,
                                            "confirm_hold_ticks": breakout_confirm_streak.get(market, 0),
                                        },
                                    )
                                continue
                            streak = breakout_confirm_streak.get(market, 0) + 1
                            breakout_confirm_streak[market] = streak
                            if streak < max(1, settings.spike_confirm_hold_ticks):
                                if (signal.zone.should_enter and loop_counter % settings.debug_signal_every == 0) or trace_confirm:
                                    await log_event(
                                        decision_log_path,
                                        {
                                            "ts": time.time(),
                                            "market": market,
                                            "status": "skip",
                                            "reason": "spike_confirm_hold_wait",
                                            "confirm_hold_ticks": streak,
                                            "required_hold_ticks": settings.spike_confirm_hold_ticks,
                                            "rank": market_rank,
                                            "input_state": input_state,
                                        },
                                    )
                                continue
                    if not risk_service.allow_entry(btc_state):
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "btc_block_trend" if risk_service.is_trend_blocked(btc_state) else "btc_block",
                            },
                        )
                        continue
                    if position_manager.get(market):
                        armed_spikes.pop(market, None)
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "position_exists",
                            },
                        )
                        continue
                    if len(position_manager.all_positions()) >= settings.max_open_positions:
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "max_open_positions",
                            },
                        )
                        continue
                    if settings.loss_cooldown_enabled:
                        cooldown_until = market_loss_cooldown_until.get(market, 0.0)
                        if now_ts < cooldown_until:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "loss_cooldown",
                                    "entry_trigger": entry_trigger,
                                    "loss_streak": market_loss_streak.get(market, 0),
                                    "cooldown_left_sec": max(0.0, cooldown_until - now_ts),
                                },
                            )
                            continue
                    # [2026-04-24] TP cooldown: take_profit 청산 후 30분 재진입 차단.
                    _tp_cd_until = market_tp_cooldown_until.get(market, 0.0)
                    if now_ts < _tp_cd_until:
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "tp_cooldown",
                                "entry_trigger": entry_trigger,
                                "cooldown_left_sec": max(0.0, _tp_cd_until - now_ts),
                            },
                        )
                        continue
                    # [2026-04-29 v3] 재진입 쿨다운: 청산 후 N초간 동일 종목 재진입 금지
                    _reentry_until = market_reentry_cooldown_until.get(market, 0.0)
                    if now_ts < _reentry_until:
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "reentry_cooldown",
                                "entry_trigger": entry_trigger,
                                "cooldown_left_sec": max(0.0, _reentry_until - now_ts),
                            },
                        )
                        continue
                    segment_order_budget_mult = 1.0
                    if (
                        segment_model is not None
                        and entry_trigger in segment_model_allowed_triggers
                        and (signal.zone.should_enter or pullback_entry_ok or sector_pair_entry_ok)
                    ):
                        segment_model_score = segment_model.predict_proba(segment_model_features)
                        segment_model_threshold = float(
                            getattr(settings, "segment_model_threshold", 0.55)
                        )
                        mode = str(getattr(settings, "segment_model_gate_mode", "shadow")).lower()
                        if mode not in {"shadow", "soft", "hard"}:
                            mode = "shadow"
                        if segment_model_force_shadow:
                            mode = "shadow"
                        segment_model_soft_block_threshold = float(
                            getattr(settings, "segment_model_soft_block_threshold", 0.30)
                        )
                        segment_model_size_low_threshold = float(
                            getattr(settings, "segment_model_size_low_threshold", 0.42)
                        )
                        segment_model_size_mid_threshold = float(
                            getattr(settings, "segment_model_size_mid_threshold", 0.55)
                        )
                        segment_model_size_low_mult = float(
                            getattr(settings, "segment_model_size_low_mult", 0.45)
                        )
                        segment_model_size_mid_mult = float(
                            getattr(settings, "segment_model_size_mid_mult", 0.75)
                        )
                        segment_model_block = False
                        if mode == "hard":
                            segment_model_block = segment_model_score < segment_model_threshold
                        elif mode == "soft":
                            if segment_model_score < segment_model_soft_block_threshold:
                                segment_model_block = True
                            elif segment_model_score < segment_model_size_low_threshold:
                                segment_order_budget_mult = max(0.05, min(1.0, segment_model_size_low_mult))
                            elif segment_model_score < segment_model_size_mid_threshold:
                                segment_order_budget_mult = max(0.05, min(1.0, segment_model_size_mid_mult))

                        if mode == "shadow" and segment_model_score < segment_model_threshold:
                            await log_event(
                                error_log_path,
                                {
                                    "ts": time.time(),
                                    "context": "segment_model_gate_shadow_block",
                                    "market": market,
                                    "entry_trigger": entry_trigger,
                                    "segment_model_label_col": segment_model.label_col,
                                    "segment_model_mode": mode,
                                    "segment_model_force_shadow": segment_model_force_shadow,
                                    "segment_model_force_shadow_armed_ts": segment_model_rollback_armed_ts,
                                    "segment_model_score": segment_model_score,
                                    "segment_model_threshold": segment_model_threshold,
                                    "segment_model_features": segment_model_features,
                                },
                            )
                        elif segment_model_block:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "segment_model_gate_block",
                                    "entry_trigger": entry_trigger,
                                    "segment_model_label_col": segment_model.label_col,
                                    "segment_model_mode": mode,
                                    "segment_model_score": segment_model_score,
                                    "segment_model_threshold": segment_model_threshold,
                                },
                            )
                            continue
                    if (
                        ai_gate_model is not None
                        and entry_trigger in ai_allowed_triggers
                        and (signal.zone.should_enter or pullback_entry_ok or sector_pair_entry_ok)
                    ):
                        pb_state = pullback_states.get(market)
                        pullback_ratio_now = (
                            pb_state.pullback_ratio if pb_state is not None else None
                        )
                        scenario_id = compute_entry_scenario(
                            spread_pct=signal.spread_pct,
                            pct_change_60s=signal.pct_change_60s,
                            rvi=signal.rvi,
                            trade_imbalance=signal.trade_imbalance,
                            input_state=input_state,
                            pullback_ratio=pullback_ratio_now,
                        )
                        blocked_pullback_scenarios = {
                            s.strip()
                            for s in str(getattr(settings, "pullback_block_scenarios", "")).split(",")
                            if s.strip()
                        }
                        blocked_pullback_scenarios = blocked_pullback_scenarios | loss_block_scenarios
                        # [2026-05-04 v4.0] entry_trigger == "pullback" 단일 매칭은 신규 tier
                        #   (pullback_tiny/mini/shallow/mid/deep)를 차단하지 못하는 버그.
                        #   지난 24h 분석: S4_LOW_MOMO 40건 진입(89%) 0승 패배 → tier 포함 차단 필요.
                        _is_pullback_family = isinstance(entry_trigger, str) and entry_trigger.startswith("pullback")
                        if (
                            _is_pullback_family
                            and scenario_id in blocked_pullback_scenarios
                        ):
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "pullback_blocked_scenario",
                                    "entry_trigger": entry_trigger,
                                    "scenario_id": scenario_id,
                                },
                            )
                            continue
                        entry_hour_kst = datetime.datetime.now(KST).hour
                        if (
                            _is_pullback_family
                            and getattr(settings, "loss_regression_block_enabled", False)
                            and entry_hour_kst in loss_block_hours
                        ):
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "pullback_blocked_hour",
                                    "entry_trigger": entry_trigger,
                                    "entry_hour_kst": entry_hour_kst,
                                },
                            )
                            continue
                        ai_feature = {
                            "rvi": float(signal.rvi or 0.0),
                            "pa": float(signal.pa or 0.0),
                            "obp": float(signal.obp or 0.0),
                            "best_share": float(signal.best_share or 0.0),
                            "spread_pct": float(signal.spread_pct or 0.0),
                            "chase_pct": float(chase_pct or 0.0),
                            "confirm_rvi_required": float(confirm_rvi_required or 0.0),
                            "pct_change_60s": float(signal.pct_change_60s or 0.0),
                            "trade_imbalance": float(signal.trade_imbalance or 0.0),
                            "trade_imbalance_raw": float(signal.trade_imbalance_raw or 0.0),
                            "entry_hour_kst": float(datetime.datetime.now(KST).hour),
                            "confirm_cond_breakout": 1.0 if cond_breakout else 0.0,
                            "confirm_cond_rvi": 1.0 if cond_rvi else 0.0,
                            "confirm_cond_obp": 1.0 if cond_obp else 0.0,
                            "confirm_cond_pct": 1.0 if cond_pct else 0.0,
                            f"entry_trigger={entry_trigger}": 1.0,
                            f"scenario_id={scenario_id}": 1.0,
                            f"zone={signal.zone.zone}": 1.0,
                            f"input_state={input_state}": 1.0,
                        }
                        ai_score = ai_gate_model.predict_proba(ai_feature)
                        ai_threshold = float(getattr(settings, "ai_gate_threshold", 0.5))
                        if ai_threshold <= 0:
                            ai_threshold = ai_gate_model.recommended_threshold
                        ai_threshold_base = ai_threshold
                        ai_threshold_adj = 0.0
                        ai_ctx_flags: list[str] = []
                        if (
                            bool(getattr(settings, "ai_gate_context_adjust_enabled", False))
                            and entry_trigger == "pullback"
                        ):
                            spread_high_pct = float(
                                getattr(settings, "ai_gate_context_spread_high_pct", 0.0068)
                            )
                            pct_change_low = float(
                                getattr(settings, "ai_gate_context_pct_change_low", 0.0063)
                            )
                            add_step = float(
                                getattr(settings, "ai_gate_context_threshold_add", 0.02)
                            )
                            if signal.spread_pct is not None and signal.spread_pct >= spread_high_pct:
                                ai_threshold_adj += add_step
                                ai_ctx_flags.append("spread_high")
                            if signal.pct_change_60s is not None and signal.pct_change_60s <= pct_change_low:
                                ai_threshold_adj += add_step
                                ai_ctx_flags.append("pct_change_low")
                            ai_threshold = min(
                                float(getattr(settings, "ai_gate_context_threshold_max", 0.72)),
                                ai_threshold_base + ai_threshold_adj,
                            )
                        ai_block = ai_score < ai_threshold
                        if ai_block and bool(getattr(settings, "ai_gate_shadow_only", True)):
                            await log_event(
                                error_log_path,
                                {
                                    "ts": time.time(),
                                    "context": "ai_gate_shadow_block",
                                    "market": market,
                                    "entry_trigger": entry_trigger,
                                    "scenario_id": scenario_id,
                                    "ai_score": ai_score,
                                    "ai_threshold": ai_threshold,
                                    "ai_threshold_base": ai_threshold_base,
                                    "ai_threshold_adj": ai_threshold_adj,
                                    "ai_threshold_ctx": ",".join(ai_ctx_flags) if ai_ctx_flags else None,
                                    "input_state": input_state,
                                },
                            )
                        elif ai_block:
                            await log_event(
                                decision_log_path,
                                {
                                    "ts": time.time(),
                                    "market": market,
                                    "status": "skip",
                                    "reason": "ai_gate_block",
                                    "entry_trigger": entry_trigger,
                                    "scenario_id": scenario_id,
                                    "ai_score": ai_score,
                                    "ai_threshold": ai_threshold,
                                    "ai_threshold_base": ai_threshold_base,
                                    "ai_threshold_adj": ai_threshold_adj,
                                    "ai_threshold_ctx": ",".join(ai_ctx_flags) if ai_ctx_flags else None,
                                },
                            )
                            continue
                    if not execution_service.slippage_ok(last_price, state.orderbook):
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "skip",
                                "reason": "slippage_block",
                            },
                        )
                        continue
                    order, exec_reason = await execution_service.on_signal(
                        signal,
                        last_price,
                        btc_state,
                        state.orderbook,
                        force_entry=pullback_entry_ok and not ok,
                        entry_tag=entry_trigger,
                        order_budget_mult=segment_order_budget_mult,
                    )
                    if order:
                        pb = pullback_states.get(market)
                        pullback_ratio_at_entry = pb.pullback_ratio if pb is not None else None
                        scenario_id_at_entry = compute_entry_scenario(
                            spread_pct=signal.spread_pct,
                            pct_change_60s=signal.pct_change_60s,
                            rvi=signal.rvi,
                            trade_imbalance=signal.trade_imbalance,
                            input_state=input_state,
                            pullback_ratio=pullback_ratio_at_entry,
                        )
                        # [2026-04-17] 풀백 Depth Tier 재사용 (필터 단계에서 pb.depth_tier/depth_pct에 저장됨)
                        #   fallback: pb가 없거나 depth_tier 미설정 시 재계산
                        if pb is not None and getattr(pb, "depth_tier", ""):
                            pullback_depth_tier = pb.depth_tier
                            _depth_pct = pb.depth_pct
                        else:
                            # [2026-04-17] fallback depth 도 trough 기반으로 정정.
                            #   trough 미설정이면 last_price fallback.
                            _s_high = pb.spike_high_price if pb is not None else 0.0
                            _s_trough = (
                                pb.pullback_trough_price
                                if pb is not None and pb.pullback_trough_price > 0
                                else (last_price if last_price > 0 else 0.0)
                            )
                            _depth_pct = (_s_high - _s_trough) / _s_high if _s_high > 0 else 0.0
                            _shallow_max = float(getattr(settings, "pullback_depth_shallow_max", 0.12))
                            _mid_max = float(getattr(settings, "pullback_depth_mid_max", 0.20))
                            _tiny_max = float(getattr(settings, "pullback_depth_tiny_max", 0.0)) or None
                            _mini_max = float(getattr(settings, "pullback_depth_mini_max", 0.0)) or None
                            # [2026-05-11 v5] depth 경계 재매핑 (동일 로직, 2번째 위치)
                            if bool(getattr(settings, "golden_v5_enabled", False)):
                                _shallow_max = float(getattr(settings, "golden_v5_depth_shallow_max", 0.030))
                                _mid_max = float(getattr(settings, "golden_v5_depth_mid_max", 0.060))
                                _tiny_max = float(getattr(settings, "golden_v5_depth_tiny_max", 0.015)) or None
                                _mini_max = None
                            pullback_depth_tier = _pullback_depth_tier(
                                _depth_pct, _shallow_max, _mid_max,
                                tiny_max=_tiny_max, mini_max=_mini_max,
                            )
                        # entry_trigger 세분화 (pullback → pullback_shallow/mid/deep)
                        if entry_trigger == "pullback" and pullback_entry_ok:
                            entry_trigger = f"pullback_{pullback_depth_tier}"
                        # depth_tier별 order_budget_mult 보정 (segment 배수에 누적 적용)
                        # [2026-05-11 v5] 티어별 포지션 배수 — v5 enabled 시 v5 값 우선
                        if bool(getattr(settings, "golden_v5_enabled", False)):
                            _depth_mult_map = {
                                "tiny":    float(getattr(settings, "golden_v5_position_mult_tiny", 0.3)),
                                "mini":    float(getattr(settings, "golden_v5_position_mult_tiny", 0.3)),  # mini→tiny와 동일
                                "shallow": float(getattr(settings, "golden_v5_position_mult_shallow", 0.6)),
                                "mid":     float(getattr(settings, "golden_v5_position_mult_mid", 1.0)),
                                "deep":    float(getattr(settings, "golden_v5_position_mult_deep", 1.4)),
                            }
                        else:
                            _depth_mult_map = {
                                "tiny":    float(getattr(settings, "pullback_tier_tiny_position_mult", 0.3)),
                                "mini":    float(getattr(settings, "pullback_tier_mini_position_mult", 0.5)),
                                "shallow": float(getattr(settings, "pullback_depth_shallow_budget_mult", 0.6)),
                                "mid":     float(getattr(settings, "pullback_depth_mid_budget_mult", 1.0)),
                                "deep":    float(getattr(settings, "pullback_depth_deep_budget_mult", 1.0)),
                            }
                        _depth_mult = _depth_mult_map.get(pullback_depth_tier, 1.0)
                        if _depth_mult != 1.0 and entry_trigger.startswith("pullback"):
                            # min(1.0, ...) 제거: tiny/mini는 의도적으로 1.0 미만이어야 함.
                            # 기존엔 mid/deep 1.0이라 min cap이 무해했으나, 5단계 도입 후 cap 유지하면
                            # tiny/mini 작은 배수가 정상 적용. (실제로 배수가 1.0 초과되는 경우는 없음)
                            segment_order_budget_mult = max(0.0, segment_order_budget_mult * _depth_mult)
                        armed_spikes.pop(market, None)
                        breakout_confirm_streak[market] = 0
                        await log_event(
                            log_path,
                            {
                                "ts": time.time(),
                                "ts_iso": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                "ts_kst": datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
                                "market": market,
                                "price": last_price,
                                "zone": signal.zone.zone,
                                "rvi": signal.rvi,
                                "pa": signal.pa,
                                "obp": signal.obp,
                                "best_share": signal.best_share,
                                "spread_pct": signal.spread_pct,
                                "trade_imbalance": signal.trade_imbalance,
                                "trade_imbalance_raw": signal.trade_imbalance_raw,
                                "cvd_10s": signal.cvd_10s,
                                "cvd_slope_30s": signal.cvd_slope_30s,
                                "pct_change_60s": signal.pct_change_60s,
                                "entry_trigger": entry_trigger,
                                "is_swing_pullback": pullback_is_swing,
                                "price_bottom_ok": pullback_price_bottom_triggered,
                                "scenario_id": scenario_id_at_entry,
                                "pullback_ratio": pullback_ratio_at_entry,
                                "pullback_depth_tier": pullback_depth_tier,
                                "pullback_depth_pct": round(_depth_pct, 4),
                                "rule_score_base": rule_score_base,
                                "segment_boost": segment_boost,
                                "rule_score": rule_score,
                                "rule_score_tier": rule_score_tier,
                                "segment_model_score": segment_model_score,
                                "segment_model_threshold": segment_model_threshold,
                                "segment_order_budget_mult": segment_order_budget_mult,
                                "intra_rvi": signal.intra_rvi,
                                "intra_rvi_projected": signal.intra_rvi_projected,
                                "rvi_ladder_stage": signal.rvi_ladder_stage,
                                "rvi_ladder_prev_mult": signal.rvi_ladder_prev_mult,
                                "rvi_ladder_required_mult": signal.rvi_ladder_required_mult,
                                "rvi_ladder_pass": signal.rvi_ladder_pass,
                                "rvi_ladder_triggered": signal.rvi_ladder_triggered,
                                "golden_score": _gs,
                                "cvd_krw": round(_cvd_krw),
                                # [2026-04-30] Relative 지표 — 코인별 유동성 정규화 값 (None=히스토리 부족)
                                "rvi_percentile": round(_rvi_pct, 3) if _rvi_pct is not None else None,
                                "cvd_relative": round(_cvd_rel, 3) if _cvd_rel is not None else None,
                                "pa_relative": round(_pa_rel, 3) if _pa_rel is not None else None,
                                "slope_relative": round(_slope_rel, 3) if _slope_rel is not None else None,
                                # [2026-04-30] coin_profile 메타 — 코인 분류 로깅
                                "coin_profile": coin_profile_meta.get("coin_profile"),
                                "rank_band": coin_profile_meta.get("rank_band"),
                                # [2026-05-02] Golden v3 로깅 확장 — 100점 다차원 점수 추적
                                "gv3_total": _gv3_total,
                                "gv3_dim_a": _gv3_dim_a,
                                "gv3_dim_b": _gv3_dim_b,
                                "gv3_dim_c": _gv3_dim_c,
                                "gv3_dim_d": _gv3_dim_d,
                                "gv3_tier": _gv3_tier,
                                "gv3_threshold": round(_gv3_threshold, 2) if _gv3_threshold is not None else None,
                                "gv3_dim_a_min": round(_gv3_dim_a_min, 2) if _gv3_dim_a_min is not None else None,
                                "gv3_score_adjust": round(_gv3_score_adjust, 2),
                                "gv3_position_mult": round(_gv3_position_mult, 3),
                                "gv3_breakdown": _gv3_breakdown,
                                # [2026-05-02] Golden v3.5 — armed-window confirmation 메타
                                # [2026-05-04 fix] spike_armed/breakout 등 v3 미평가 경로에서
                                # _armed_* 변수가 미정의 → UnboundLocalError 방어. locals() fallback.
                                "armed_wait_sec": locals().get("_armed_wait_sec"),
                                "armed_to_entry_drop_pct": locals().get("_armed_to_entry_drop_pct"),
                                "armed_max_drop_pct": locals().get("_armed_max_drop_pct"),
                            },
                        )
                        _success_evt = {
                            "ts": time.time(),
                            "market": market,
                            "status": "success",
                            "reason": exec_reason,
                            "entry_trigger": entry_trigger,
                            "pullback_depth_tier": getattr(pb, "depth_tier", None) if pb else None,
                            "pullback_depth_pct": round(getattr(pb, "depth_pct", 0.0), 4) if pb else None,
                        }
                        if coin_profile_meta:
                            _success_evt.update({
                                "coin_profile": coin_profile_meta.get("coin_profile"),
                                "rank_band": coin_profile_meta.get("rank_band"),
                                "atr_band": coin_profile_meta.get("atr_band"),
                                "price_band": coin_profile_meta.get("price_band"),
                                "coin_rank": coin_profile_meta.get("rank"),
                                "atr_1h_pct": coin_profile_meta.get("atr_1h_pct"),
                            })
                        await log_event(decision_log_path, _success_evt)
                        # [2026-04-29 v3] 당일 진입 카운트 증가
                        market_daily_entry_count[market] = market_daily_entry_count.get(market, 0) + 1
                        # [2026-05-02] Golden v3 — 무거래 시간 추적 (마지막 진입 ts 갱신)
                        globals()["_GV3_LAST_ENTRY_TS"] = time.time()
                        # [2026-05-11 v5] 동일 마켓 쿨다운 등록 — 진입 직후부터 cooldown 시작.
                        #   monitor에서 청산 후 손실 확인까지 별도 IPC 없이도 같은 마켓 단기 재진입을 차단.
                        #   monitor가 손익 확정 후 cooldown 연장하는 별도 채널이 없으므로, 진입 시점부터
                        #   동일 마켓 골고루 분산되도록 강제 (5/11 KRW-SONIC 20분 내 3연속 진입 방지).
                        _v5_cd_sec = float(getattr(settings, "golden_v5_same_market_loss_cooldown_sec", 0.0))
                        if _v5_cd_sec > 0.0:
                            globals().setdefault("_GV5_LOSS_COOLDOWN", {})[market] = time.time() + _v5_cd_sec
                        if pullback_entry_ok and pb is not None:
                            pb.phase = "IDLE"
                            pb.ready_ts = 0.0
                            pb.pullback_ratio = 0.0
                            pb.depth_tier = "mid"
                            pb.depth_pct = 0.0
                            # [2026-04-17] trough/에스컬레이션 상태 리셋 (진입 성공 후 재시작)
                            pb.pullback_trough_price = 0.0
                            pb.last_new_low_ts = 0.0
                            pb.tier_escalating = False
                            pb.escalation_started_ts = 0.0
                    else:
                        await log_event(
                            decision_log_path,
                            {
                                "ts": time.time(),
                                "market": market,
                                "status": "fail",
                                "reason": exec_reason,
                                "entry_trigger": entry_trigger,
                                "zone": signal.zone.zone,
                                "rvi": signal.rvi,
                                "pa": signal.pa,
                                "obp": signal.obp,
                                "best_share": signal.best_share,
                                "spread_pct": signal.spread_pct,
                                "trade_imbalance": signal.trade_imbalance,
                                "trade_imbalance_raw": signal.trade_imbalance_raw,
                                "cvd_10s": signal.cvd_10s,
                                "cvd_slope_30s": signal.cvd_slope_30s,
                                "pct_change_60s": signal.pct_change_60s,
                                "rule_score_base": rule_score_base,
                                "segment_boost": segment_boost,
                                "rule_score": rule_score,
                                "rule_score_tier": rule_score_tier,
                                "segment_model_score": segment_model_score,
                                "segment_model_threshold": segment_model_threshold,
                                "segment_order_budget_mult": segment_order_budget_mult,
                                "intra_rvi": signal.intra_rvi,
                                "intra_rvi_projected": signal.intra_rvi_projected,
                                "rvi_ladder_stage": signal.rvi_ladder_stage,
                                "rvi_ladder_prev_mult": signal.rvi_ladder_prev_mult,
                                "rvi_ladder_required_mult": signal.rvi_ladder_required_mult,
                                "rvi_ladder_pass": signal.rvi_ladder_pass,
                                "rvi_ladder_triggered": signal.rvi_ladder_triggered,
                                # [2026-04-17] Coin Profile 관측 필드
                                "coin_profile": (coin_profile_meta or {}).get("coin_profile"),
                                "rank_band": (coin_profile_meta or {}).get("rank_band"),
                                "atr_band": (coin_profile_meta or {}).get("atr_band"),
                                "price_band": (coin_profile_meta or {}).get("price_band"),
                                "coin_rank": (coin_profile_meta or {}).get("rank"),
                                "atr_1h_pct": (coin_profile_meta or {}).get("atr_1h_pct"),
                            },
                        )
                market_count = max(1, len(markets))
                data_gap_all_ratio = data_gap_all_count / market_count
                partial_stale_ratio = partial_stale_count / market_count
                now_ts = time.time()
                if (
                    now_ts - last_data_recovery_ts >= settings.data_reconnect_cooldown_sec
                    and (
                        data_gap_all_ratio >= settings.data_gap_reconnect_ratio
                        or partial_stale_ratio >= settings.partial_stale_reconnect_ratio
                    )
                ):
                    await log_event(
                        error_log_path,
                        {
                            "ts": now_ts,
                            "context": "data_recovery_trigger",
                            "data_gap_all_count": data_gap_all_count,
                            "partial_stale_count": partial_stale_count,
                            "market_count": len(markets),
                            "data_gap_all_ratio": data_gap_all_ratio,
                            "partial_stale_ratio": partial_stale_ratio,
                        },
                    )
                    try:
                        await streamer.reconnect()
                        await asyncio.sleep(0.2)
                        await streamer.update_markets(markets)
                        last_data_recovery_ts = now_ts
                    except Exception as err:
                        await log_event(
                            error_log_path,
                            {
                                "ts": time.time(),
                                "context": "data_recovery_failed",
                                "error": str(err),
                            },
                        )
                elapsed = time.monotonic() - loop_start
                metrics.record_loop_latency(elapsed)
                if exporter:
                    exporter.observe_loop_latency(elapsed)
                if elapsed > settings.loop_warn_sec:
                    await log_event(
                        error_log_path,
                        {
                            "ts": time.time(),
                            "context": "loop_latency",
                            "elapsed_sec": elapsed,
                        },
                    )
                if metrics.should_flush(settings.metrics_flush_sec):
                    snapshot = metrics.flush()
                    await log_event(
                        error_log_path,
                        {
                            "ts": time.time(),
                            "context": "metrics",
                            "data": snapshot,
                        },
                    )
                    if exporter:
                        exporter.set_rates(snapshot["cancel_rate"], snapshot["fill_rate"])
                    if snapshot["cancel_rate"] >= settings.cancel_rate_warn:
                        await log_event(
                            error_log_path,
                            {
                                "ts": time.time(),
                                "context": "metrics_warn",
                                "reason": "cancel_rate_high",
                                "value": snapshot["cancel_rate"],
                            },
                        )
                    if snapshot["fill_rate"] <= settings.fill_rate_warn:
                        await log_event(
                            error_log_path,
                            {
                                "ts": time.time(),
                                "context": "metrics_warn",
                                "reason": "fill_rate_low",
                                "value": snapshot["fill_rate"],
                            },
                        )
                if time.time() - last_debug_ts >= settings.debug_log_sec:
                    await log_event(
                        error_log_path,
                        {
                            "ts": time.time(),
                            "context": "loop_debug",
                            "markets": len(markets),
                            "queue_ticker": ticker_queue.qsize(),
                            "queue_orderbook": orderbook_queue.qsize(),
                        },
                    )
                    last_debug_ts = time.time()
                if time.time() - last_console_ts >= settings.console_log_sec:
                    btc_price = (
                        btc_state.price_ticks[-1][1] if btc_state.price_ticks else None
                    )
                    ticker_count, orderbook_count, trade_count = data_service.counts()
                    now_ts = time.time()
                    summary_window_sec = 120.0
                    while recent_entry_reasons and now_ts - recent_entry_reasons[0][0] > summary_window_sec:
                        recent_entry_reasons.popleft()
                    reason_counter = Counter(reason for _, reason in recent_entry_reasons)
                    top_reasons = ", ".join(
                        f"{reason}:{count}" for reason, count in reason_counter.most_common(5)
                    )
                    pb_active = sum(1 for pb in pullback_states.values() if pb.phase != "IDLE")
                    pb_ready = sum(
                        1 for pb in pullback_states.values() if pb.phase == "READY_TO_ENTER"
                    )
                    scan_top_items = scan_market_counter.most_common(10)
                    scan_top = ", ".join(
                        f"{market}:{count}"
                        for market, count in scan_top_items[:5]
                    )
                    await log_event(
                        decision_log_path,
                        {
                            "ts": time.time(),
                            "status": "scan_summary",
                            "markets": len(markets),
                            "strategy_mode": settings.strategy_mode,
                            "pullback_active": pb_active,
                            "pullback_ready": pb_ready,
                            "loops": scan_loop_count,
                            "scanned": scan_market_count,
                            "unique_scanned": len(scan_market_counter),
                            "scan_top": [
                                {"market": market, "count": count}
                                for market, count in scan_top_items
                            ],
                            "queue_ticker": ticker_queue.qsize(),
                            "queue_orderbook": orderbook_queue.qsize(),
                            "queue_trade": trade_queue.qsize(),
                            "positions": len(position_manager.all_positions()),
                            "armed": len(armed_spikes),
                            "data_gap_all_count": data_gap_all_count,
                            "partial_stale_count": partial_stale_count,
                            "data_gap_all_ratio": data_gap_all_ratio,
                            "partial_stale_ratio": partial_stale_ratio,
                            "ticks": ticker_count,
                            "obs": orderbook_count,
                            "trd": trade_count,
                            "reasons_top5": [
                                {"reason": reason, "count": count}
                                for reason, count in reason_counter.most_common(5)
                            ],
                        },
                    )
                    try:
                        print(
                            "[UpbitAgent] markets={} mode={} loops={} scanned={} unique_scanned={} scan_top={} ticker_q={} orderbook_q={} trade_q={} btc={} positions={} armed={} pb_active={} pb_ready={} gap_all={}/{}({:.2f}) partial_stale={}/{}({:.2f}) ticks={} obs={} trd={} reasons[120s]={}".format(
                                len(markets),
                                settings.strategy_mode,
                                scan_loop_count,
                                scan_market_count,
                                len(scan_market_counter),
                                scan_top or "n/a",
                                ticker_queue.qsize(),
                                orderbook_queue.qsize(),
                                trade_queue.qsize(),
                                f"{btc_price:.0f}" if btc_price else "n/a",
                                len(position_manager.all_positions()),
                                len(armed_spikes),
                                pb_active,
                                pb_ready,
                                data_gap_all_count,
                                len(markets),
                                data_gap_all_ratio,
                                partial_stale_count,
                                len(markets),
                                partial_stale_ratio,
                                ticker_count,
                                orderbook_count,
                                trade_count,
                                top_reasons or "n/a",
                            ),
                            flush=True,
                        )
                    except OSError:
                        # 터미널(TTY) 장치 해제 시 print 자체가 Errno 6 을 던질 수 있음.
                        # 로그 출력 실패는 감수하고 메인 루프는 계속 실행한다.
                        pass
                    last_console_ts = time.time()
                    scan_loop_count = 0
                    scan_market_count = 0
                    scan_market_counter.clear()
                # [2026-05-02] Golden v3.5 — armed-window dangling 항목 cleanup
                #   max_wait_sec * 2 이상 경과한 항목은 같은 신호가 더 이상
                #   v3 게이트를 통과하지 않더라도 메모리에서 제거.
                try:
                    _armed_dict_cleanup = globals().get("_GV3_ARMED", {})
                    if _armed_dict_cleanup:
                        _now_cleanup = time.time()
                        _max_age = float(getattr(settings, "golden_v3_armed_max_wait_sec", 180.0)) * 2.0
                        _expired = [
                            _m for _m, _st in _armed_dict_cleanup.items()
                            if (_now_cleanup - float(_st.get("armed_ts", 0.0))) > _max_age
                        ]
                        for _m in _expired:
                            _armed_dict_cleanup.pop(_m, None)
                except Exception:
                    pass
                await asyncio.sleep(settings.monitor_interval_sec)


if __name__ == "__main__":
    asyncio.run(run_agent())

