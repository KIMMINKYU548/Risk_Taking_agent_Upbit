"""Coin Profile Adaptive Pullback — Hybrid 3축(Rank × ATR × Price) 프로필 엔진.

목적
----
KRW 시장은 보통 상위 2~3 종목이 +20~+50%로 급등하는 동안 나머지 대부분은
한 자릿수 변동에 머문다. 글로벌 임계값을 고변동 맞춤으로 잡으면 저변동 코인의
4~7% 눌림목은 전부 ``pullback_depth_too_shallow`` 로 차단된다.

이 모듈은 각 마켓을 아래 3축으로 분류한 뒤 4개의 프리셋 중 하나를 돌려준다:

- rank_band  : 24h signed_change_rate 순위 기반 (Hot/Active/Normal/Cold)
- atr_band   : 최근 1h 가격 범위(%) 기반 고유 변동성 (Low/Mid/High/Extreme)
- price_band : 가격대 (Low <300 / Mid <1000 / High >=1000)

그리고 3×4×3=36 조합 → 4개 프리셋으로 축약:

- P_COLD_CALM    : 저변동·저가·저순위. 얕은 눌림목도 기회로 살림.
- P_NORMAL       : 중간 변동성 (기본)
- P_HOT_VOLATILE : Hot 랭크 + 중/높은 변동성 (현행 수준)
- P_EXTREME      : Hot + 매우 높은 변동성 또는 가격대 높은 대형 급등

모든 프리셋은 기존 ``settings`` 값을 "디폴트"로 상속하고, 필요한 키만 override
한다. 프로필 적응 기능이 비활성화되면(``coin_profile_adaptive_enabled=False``)
기존 글로벌 임계값 그대로 동작하도록 하위호환 유지.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Iterable

__all__ = [
    "CoinProfile",
    "CoinProfileResolver",
    "rank_band",
    "atr_band",
    "price_band",
    "PROFILE_PRESETS",
]


# ──────────────────────────────────────────────────────────────────────────
# 3축 분류 헬퍼
# ──────────────────────────────────────────────────────────────────────────

def rank_band(rank: int | None) -> str:
    """24h signed_change_rate 순위 → 대역명.

    rank=1이 가장 큰 상승. None/0/음수는 Cold(최하)로 처리.
    """
    if rank is None or rank <= 0:
        return "Cold"
    if rank <= 3:
        return "Hot"
    if rank <= 10:
        return "Active"
    if rank <= 30:
        return "Normal"
    return "Cold"


def atr_band(atr_1h_pct: float | None) -> str:
    """최근 1h (고가-저가)/중간가 비율 → 변동성 대역.

    None 이거나 0 이면 측정 불가 → Mid 로 처리 (중립).
    """
    if atr_1h_pct is None or atr_1h_pct <= 0:
        return "Mid"
    if atr_1h_pct < 0.03:
        return "Low"
    if atr_1h_pct < 0.08:
        return "Mid"
    if atr_1h_pct < 0.15:
        return "High"
    return "Extreme"


def price_band(last_price: float | None) -> str:
    if last_price is None or last_price <= 0:
        return "Mid"
    if last_price < 300.0:
        return "Low"
    if last_price < 1000.0:
        return "Mid"
    return "High"


# ──────────────────────────────────────────────────────────────────────────
# CoinProfile 데이터 클래스
# ──────────────────────────────────────────────────────────────────────────


@dataclass
class CoinProfile:
    """프로필 하나 분량의 임계값 묶음.

    모든 필드는 Optional float. None 이면 상위(글로벌 settings) 값을 그대로 사용한다.
    """

    profile_id: str

    # Tier 경계 (낙폭 %)
    depth_min: float | None = None
    depth_shallow_max: float | None = None
    depth_mid_max: float | None = None

    # SWING ARM 관련
    swing_min_drop_low: float | None = None    # < 300 KRW
    swing_min_drop_mid: float | None = None    # < 1000 KRW
    swing_min_drop_default: float | None = None  # >= 1000 KRW
    swing_rvi_min: float | None = None
    swing_rvi_min_deep: float | None = None

    # Spike ARM / AH-HA 관련
    spike_min_pct: float | None = None
    spike_arm_rvi_min: float | None = None
    price_bottom_recovery_pct: float | None = None

    # Tier별 보조필터 배수 (imbalance / cvd10)
    tier_shallow_imb_mult: float | None = None
    tier_mid_imb_mult: float | None = None
    tier_deep_imb_mult: float | None = None
    tier_shallow_cvd10_mult: float | None = None
    tier_mid_cvd10_mult: float | None = None
    tier_deep_cvd10_mult: float | None = None

    # Tier별 ratio 하한
    tier_shallow_ratio_min: float | None = None
    tier_mid_ratio_min: float | None = None
    tier_deep_ratio_min: float | None = None

    # M-of-N 보조 필터 통과 기준
    #   후보 4지표 중 M개 이상 통과해야 OK.
    #   M_of_N_threshold: 2 (권장 완화), 3 (기존 수준), 4 (전부 AND)
    m_of_n_threshold: int = 3

    # fast-lane 활성 여부 (vol_exhaustion / price_bottom+cvd_reversal 조합 우회)
    fast_lane_enabled: bool = True

    # 티어 진화(터닝포인트) 감지 하드-홀드 최대 시간 (초).
    #   이 값 이상 escalation이 지속되면 강제로 release 한다 (timeout 안전장치).
    escalation_hold_max_sec: float = 180.0

    # [2026-04-17] CVD slope 필수 여부.
    #   True(기본): cvd_slope_30s=None 이면 pullback_cvd_slope_missing 으로 차단.
    #   False: cvd_slope_30s=None 시 cvd_10s > 0 이면 통과 허용.
    #          저유동 코인(P_COLD_CALM/P_NORMAL)에서 체결 부재로 CVD 미계산되는 경우를 허용.
    cvd_slope_required: bool = True

    # [2026-04-17] Deep 티어 전용 RVI 상한.
    #   None: 글로벌 pullback_entry_rvi_max 그대로 사용.
    #   값 설정 시: depth_tier=="deep" 인 케이스에 한해 이 값으로 override.
    #   근거: Deep 눌림목 후 반등 시작 시 RVI 급등은 긍정 신호 → 글로벌 상한보다 높게 허용.
    tier_deep_rvi_max: float | None = None

    # [2026-04-18] Mid 티어 전용 RVI 상한.
    #   None: 글로벌 pullback_entry_rvi_max 그대로 사용.
    #   값 설정 시: depth_tier=="mid" 인 케이스에 한해 이 값으로 override.
    #   근거: ONT 10.27% Mid 눌림목처럼 충분히 빠진 케이스에서 RVI > 6.26으로 차단되는 문제 해소.
    #         Deep보다는 낮게, Shallow보다는 높게 설정해 품질/진입 균형 유지.
    tier_mid_rvi_max: float | None = None

    # [2026-04-30] golden_score ★1 RVI 범위 — 프로필별 override (None = global 값 사용)
    #   고유동 코인(HOT): 기본 거래량이 높아 급등 시 RVI가 낮게 나옴 → 하한 완화+상한 강화
    #   저유동 코인(COLD): 노이즈 스파이크로 RVI 급등 → Relative CVD 등 다른 지표로 판별
    golden_rvi_min: float | None = None
    golden_rvi_max: float | None = None

    # [2026-05-02] Golden v3 depth 배수
    #   티어 분류 시 effective_depth = raw_depth / golden_v3_depth_mult 로 보정.
    #   <1.0 (Hot 코인): 작은 풀백도 의미 있는 신호로 간주 → 더 깊은 티어로 분류
    #   >1.0 (Cold 코인): 작은 풀백은 노이즈로 간주 → 더 얕은 티어로 분류
    golden_v3_depth_mult: float = 1.0

    # 진단/출력용 메타
    meta: dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, fallback: float | int | bool | None) -> Any:
        """프로필 값 조회. None 이면 fallback 반환."""
        v = getattr(self, key, None)
        if v is None:
            return fallback
        return v


# ──────────────────────────────────────────────────────────────────────────
# 프리셋 정의 (4개)
# ──────────────────────────────────────────────────────────────────────────
#
# 각 프리셋은 "기존 settings 대비 override" 관점으로 구성되어 있음.
# 설계 의도:
#   - COLD_CALM: 얕은 눌림목(3~6%)도 포착 → 거래 다양성 확보
#   - NORMAL  : 일반 종목 기본값. depth_min=5%로 완화
#   - HOT_VOLATILE: 기존 현행값과 동일 (Hot 코인들이 이 프리셋 받음)
#   - EXTREME : 초고변동 급등 후 더 강한 확인 신호 요구
# ──────────────────────────────────────────────────────────────────────────

PROFILE_PRESETS: dict[str, CoinProfile] = {
    "P_COLD_CALM": CoinProfile(
        profile_id="P_COLD_CALM",
        # [2026-04-17] Phase-A probe: 24h 0건 baseline 해소 목적 대폭 완화
        # [2026-04-21] depth_min 1.5%→3.5%, shallow_max 3.5%→5.0%
        # [2026-04-22] depth_min 3.5%→5.0%: 4.97% 이하 진입 완전 차단
        #   근거: PIEVERSE 4.97% mid 진입은 얕은 눌림목 → -2.16% 손실 케이스 재발 방지.
        #   거래 건수 영향: 추정 1건 차단 (3%), 해당 건이 손실이므로 순개선.
        depth_min=0.050,
        depth_shallow_max=0.050,
        depth_mid_max=0.09,  # 0.07→0.09: Deep 티어 발동 범위 확장 (9% 이상부터 Deep)
        swing_min_drop_low=0.008,
        swing_min_drop_mid=0.008,
        swing_min_drop_default=0.012,
        swing_rvi_min=0.40,
        swing_rvi_min_deep=0.20,
        spike_min_pct=0.004,
        spike_arm_rvi_min=1.00,
        price_bottom_recovery_pct=0.005,
        tier_shallow_ratio_min=0.30,
        tier_mid_ratio_min=0.25,
        tier_deep_ratio_min=0.20,
        tier_shallow_imb_mult=0.50,
        tier_mid_imb_mult=0.40,
        tier_deep_imb_mult=0.35,
        tier_shallow_cvd10_mult=0.50,
        tier_mid_cvd10_mult=0.40,
        tier_deep_cvd10_mult=0.30,
        # [2026-04-26] M-of-N threshold 1→2: 저유동 코인은 너무 엄격하면 기회 전무.
        #   P_NORMAL(3) 대비 완화 유지 (저활성 코인 특성 반영).
        m_of_n_threshold=2,
        fast_lane_enabled=True,
        escalation_hold_max_sec=120.0,
        # [2026-04-17] 저유동 코인 → CVD slope 계산 불가 케이스 허용 (cvd10 양수로 대체)
        cvd_slope_required=False,
        # [2026-04-17] Deep 눌림목 반등 시 RVI 급등 허용
        tier_deep_rvi_max=7.5,
        # [2026-04-18] Mid 눌림목도 RVI 상한 완화 (글로벌 6.26 → 7.5)
        tier_mid_rvi_max=7.5,
        # [2026-04-30] golden★1: 저유동 코인은 상한 제거, Relative CVD로 노이즈 판별
        golden_rvi_min=0.5,
        golden_rvi_max=None,
        # [2026-05-02] Cold 코인은 작은 풀백이 노이즈일 가능성 높음 → 1.3 (티어를 얕게 분류)
        golden_v3_depth_mult=1.3,
        meta={"description": "Phase-B: Low-ATR 얕은 눌림목 적극 수용 (M=2)"},
    ),
    "P_NORMAL": CoinProfile(
        profile_id="P_NORMAL",
        # [2026-04-17] Phase-A probe: depth_min 50%↓, M-of-N=1, mult/ratio 일괄 완화
        depth_min=0.025,
        depth_shallow_max=0.055,
        depth_mid_max=0.11,
        swing_min_drop_low=0.012,
        swing_min_drop_mid=0.012,
        swing_min_drop_default=0.016,
        swing_rvi_min=0.45,
        swing_rvi_min_deep=0.22,
        spike_min_pct=0.006,
        spike_arm_rvi_min=1.15,
        price_bottom_recovery_pct=0.008,
        tier_shallow_ratio_min=0.33,
        tier_mid_ratio_min=0.28,
        tier_deep_ratio_min=0.22,
        tier_shallow_imb_mult=0.60,
        tier_mid_imb_mult=0.45,
        tier_deep_imb_mult=0.37,
        tier_shallow_cvd10_mult=0.60,
        tier_mid_cvd10_mult=0.43,
        tier_deep_cvd10_mult=0.33,
        # [2026-04-26] M-of-N threshold 1→3: 신호 품질 강화
        #   PROVE(imb+slope=2/4), KAT(imb+cvd10=2/4), ORCA(imb+slope=2/4) 등
        #   M=1 설정이 사실상 필터 없는 상태를 만들어 전량 손실 발생.
        #   M=3 적용: cvd10/pct/slope/imbalance 중 3개 이상 통과해야 진입 허용.
        m_of_n_threshold=3,
        fast_lane_enabled=True,
        escalation_hold_max_sec=150.0,
        # [2026-04-26] cvd_slope_required=True로 변경:
        #   KAT 사례(slope=null, price_bottom_ok=True) → fast lane 차단 후 M-of-N 2/4로 통과 가능.
        #   slope 데이터 없으면 반등 방향 미확인 → P_NORMAL 표준 코인에서는 필수로 요구.
        cvd_slope_required=True,
        # [2026-04-17] Deep 눌림목 반등 시 RVI 상한 완화
        tier_deep_rvi_max=7.5,
        # [2026-04-18] Mid 눌림목도 RVI 상한 완화
        tier_mid_rvi_max=7.5,
        # [2026-04-30] golden★1: 표준 코인 RVI 범위
        golden_rvi_min=0.5,
        golden_rvi_max=2.5,
        golden_v3_depth_mult=1.0,
        meta={"description": "Phase-B: 표준 마켓 신호 품질 강화 (M=3, slope 필수)"},
    ),
    "P_HOT_VOLATILE": CoinProfile(
        profile_id="P_HOT_VOLATILE",
        # [2026-04-17] Phase-A probe: 중간 수준 완화, M-of-N=2 유지
        depth_min=0.04,
        depth_shallow_max=0.07,
        depth_mid_max=0.12,
        swing_min_drop_low=0.015,
        swing_min_drop_mid=0.015,
        swing_min_drop_default=0.020,
        swing_rvi_min=0.55,
        swing_rvi_min_deep=0.25,
        spike_min_pct=0.007,
        spike_arm_rvi_min=1.25,
        price_bottom_recovery_pct=0.008,
        tier_shallow_ratio_min=0.38,
        tier_mid_ratio_min=0.33,
        tier_deep_ratio_min=0.25,
        tier_shallow_imb_mult=0.70,
        tier_mid_imb_mult=0.55,
        tier_deep_imb_mult=0.45,
        tier_shallow_cvd10_mult=0.70,
        tier_mid_cvd10_mult=0.50,
        tier_deep_cvd10_mult=0.37,
        m_of_n_threshold=2,
        fast_lane_enabled=True,
        escalation_hold_max_sec=180.0,
        # [2026-04-17] Hot 코인 Deep 눌림목 반등: RVI 상한 글로벌(6.26)→8.5로 완화
        tier_deep_rvi_max=8.5,
        # [2026-04-27] mid 눌림목 RVI 상한 7.5→6.0: RAY(6.27)/SOMI(6.88) mid 과열 진입 차단
        #   RAY 14:38(RVI=6.27,LOSS), SOMI 15:50(RVI=6.88,LOSS): RVI 6 이상 mid 진입은 반등 피크 이후
        #   deep 티어는 8.5 유지 (SONIC 17:21/MASK 23:13 deep 진입 보호)
        tier_mid_rvi_max=6.0,
        # [2026-04-30] golden★1: 고유동 코인은 기본 거래량 높아 RVI 낮게 나옴 → 하한 완화, 상한 2.0 강화
        golden_rvi_min=0.3,
        golden_rvi_max=2.0,
        # [2026-05-02] Hot 코인은 작은 풀백도 의미 있는 신호 → 0.7 (티어를 깊게 분류)
        golden_v3_depth_mult=0.7,
        meta={"description": "Phase-A probe: Hot 코인 중간 완화 (M=2)"},
    ),
    "P_EXTREME": CoinProfile(
        profile_id="P_EXTREME",
        # [2026-04-17] Phase-A probe: depth_min 절반 하향, M-of-N=2로만 완화
        depth_min=0.06,
        depth_shallow_max=0.10,
        depth_mid_max=0.16,
        swing_min_drop_low=0.022,
        swing_min_drop_mid=0.022,
        swing_min_drop_default=0.028,
        swing_rvi_min=0.65,
        swing_rvi_min_deep=0.30,
        spike_min_pct=0.012,
        spike_arm_rvi_min=1.60,
        price_bottom_recovery_pct=0.014,
        tier_shallow_ratio_min=0.45,
        tier_mid_ratio_min=0.40,
        tier_deep_ratio_min=0.32,
        tier_shallow_imb_mult=0.95,
        tier_mid_imb_mult=0.70,
        tier_deep_imb_mult=0.55,
        tier_shallow_cvd10_mult=0.95,
        tier_mid_cvd10_mult=0.65,
        tier_deep_cvd10_mult=0.45,
        m_of_n_threshold=2,
        fast_lane_enabled=True,
        escalation_hold_max_sec=240.0,
        # [2026-04-17] Extreme 코인 Deep 눌림목: 더 큰 RVI 급등 허용
        tier_deep_rvi_max=10.0,
        # [2026-04-18] Mid 눌림목 RVI 완화 (ONT 10.27% Mid 케이스 해소)
        tier_mid_rvi_max=8.5,
        # [2026-04-30] golden★1: 급등 코인은 반등 시 RVI 높을 수 있음 → 상한 3.5로 완화
        golden_rvi_min=0.3,
        golden_rvi_max=3.5,
        # [2026-05-02] Extreme 코인 — Hot과 동일하게 depth 의미 보강
        golden_v3_depth_mult=0.7,
        meta={"description": "Phase-A probe: Extreme도 depth/M-of-N 일부 완화 (M=2)"},
    ),
}


# 3축 조합을 어느 프리셋에 매핑할지 결정
# (인덱스 순서: rank_band × atr_band × price_band 전부 고려)
def _map_to_preset(rb: str, ab: str, pb: str) -> str:
    """3축 값을 4개 프리셋 ID 중 하나로 매핑."""
    # Extreme 변동성 단독 → 항상 EXTREME
    if ab == "Extreme":
        return "P_EXTREME"
    # Hot + High 변동성 조합 → EXTREME
    if rb == "Hot" and ab == "High":
        return "P_EXTREME"
    # Hot + Mid 또는 Active + High → HOT_VOLATILE
    if rb == "Hot" or (rb == "Active" and ab == "High"):
        return "P_HOT_VOLATILE"
    # Low ATR + (Normal or Cold) → COLD_CALM (얕은 눌림목 허용)
    if ab == "Low" and rb in ("Normal", "Cold"):
        return "P_COLD_CALM"
    # Cold rank는 거래량 낮을 가능성 → ATR 중간이라도 COLD_CALM로
    if rb == "Cold" and ab in ("Low", "Mid"):
        return "P_COLD_CALM"
    # 나머지는 NORMAL (Active+Mid, Normal+Mid, Normal+High 등)
    return "P_NORMAL"


# ──────────────────────────────────────────────────────────────────────────
# Resolver
# ──────────────────────────────────────────────────────────────────────────


def _compute_atr_1h_pct(price_ticks: Iterable[tuple[float, float]]) -> float | None:
    """price_ticks deque(또는 리스트)에서 최근 1시간 (high-low)/mid 비율 반환.

    데이터가 너무 적으면 (<10 포인트) None.
    """
    lst = list(price_ticks)
    if not lst:
        return None
    last_ts = lst[-1][0]
    threshold = last_ts - 3600.0
    prices = [p for ts, p in lst if ts >= threshold and p > 0]
    if len(prices) < 10:
        return None
    hi = max(prices)
    lo = min(prices)
    mid = (hi + lo) / 2.0
    if mid <= 0:
        return None
    return (hi - lo) / mid


@dataclass
class _CacheEntry:
    profile: CoinProfile
    rb: str
    ab: str
    pb: str
    rank: int | None
    atr_1h_pct: float | None
    last_price: float | None
    ts: float


class CoinProfileResolver:
    """마켓별 프로필 캐시. 기본 60초 TTL.

    사용법::
        resolver = CoinProfileResolver(ttl_sec=60.0)
        profile = resolver.resolve(
            market="KRW-BIO",
            rank=5,
            price_ticks=state.price_ticks,
            last_price=last_price,
        )
    """

    def __init__(self, ttl_sec: float = 60.0) -> None:
        self._ttl = max(5.0, float(ttl_sec))
        self._cache: dict[str, _CacheEntry] = {}

    # ── 내부 헬퍼 ────────────────────────────────────────────────────────
    def _build(
        self,
        rank: int | None,
        price_ticks: Iterable[tuple[float, float]],
        last_price: float | None,
    ) -> tuple[CoinProfile, str, str, str, float | None]:
        atr_pct = _compute_atr_1h_pct(price_ticks)
        rb = rank_band(rank)
        ab = atr_band(atr_pct)
        pb = price_band(last_price)
        preset_id = _map_to_preset(rb, ab, pb)
        return PROFILE_PRESETS[preset_id], rb, ab, pb, atr_pct

    # ── 공개 API ────────────────────────────────────────────────────────
    def resolve(
        self,
        market: str,
        rank: int | None,
        price_ticks: Iterable[tuple[float, float]],
        last_price: float | None,
        force_refresh: bool = False,
    ) -> CoinProfile:
        now = time.time()
        cached = self._cache.get(market)
        if (
            not force_refresh
            and cached is not None
            and (now - cached.ts) < self._ttl
        ):
            return cached.profile
        profile, rb, ab, pb, atr_pct = self._build(rank, price_ticks, last_price)
        self._cache[market] = _CacheEntry(
            profile=profile,
            rb=rb,
            ab=ab,
            pb=pb,
            rank=rank,
            atr_1h_pct=atr_pct,
            last_price=last_price,
            ts=now,
        )
        return profile

    def describe(self, market: str) -> dict[str, Any]:
        """관측용 메타데이터 반환. 진입 로그에 삽입해 집계·디버깅에 사용."""
        cached = self._cache.get(market)
        if cached is None:
            return {
                "coin_profile": "unknown",
                "rank_band": "unknown",
                "atr_band": "unknown",
                "price_band": "unknown",
                "rank": None,
                "atr_1h_pct": None,
            }
        return {
            "coin_profile": cached.profile.profile_id,
            "rank_band": cached.rb,
            "atr_band": cached.ab,
            "price_band": cached.pb,
            "rank": cached.rank,
            "atr_1h_pct": (
                None if cached.atr_1h_pct is None else round(cached.atr_1h_pct, 4)
            ),
        }

    def clear(self) -> None:
        self._cache.clear()

    def size(self) -> int:
        return len(self._cache)
