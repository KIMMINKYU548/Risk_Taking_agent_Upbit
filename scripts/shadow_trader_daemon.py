"""
Shadow Trader Daemon - 실시간 가상매매 데이터 수집기
=====================================================

목적:
  WebSocket으로 구독하는 모든 종목(50+)에 대해
  에이전트의 풀백 진입 조건을 그대로 적용하여 가상 진입 시뮬레이션을 수행.
  실제 자본 없이 수백 개의 라벨링된 고품질 학습 데이터를 매일 수집.

현재 weak dataset과의 차이:
  - weak dataset: 과거 REST API로 재구성 (不정확, 시장 미세구조 손실)
  - shadow trader: 실시간 WebSocket 피처 계산 (정확, 에이전트와 동일 로직)
  - 데이터량: weak ~7000개/회 → shadow ~300~1000개/일 (고품질)

실행:
  python scripts/shadow_trader_daemon.py
  또는: bash scripts/setup_shadow_trader.sh install

출력:
  upbit_agent_v6/logs/shadow_entry_dataset.jsonl  (실시간 append)
  upbit_agent_v6/logs/shadow_entry_dataset.csv    (주기적 flush)
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import math
import os
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Optional
from zoneinfo import ZoneInfo

# 프로젝트 루트를 sys.path에 추가
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

try:
    import websockets
    import aiohttp
except ImportError:
    raise SystemExit("pip install websockets aiohttp")

from upbit_agent_v6.core.calculator import (
    compute_best_share,
    compute_intra_minute_rvi,
    compute_obp,
    compute_pa,
    compute_rvi,
    compute_spread_pct,
    compute_trade_imbalance,
    compute_recent_trade_volume,
)
from upbit_agent_v6.ml.scenario import compute_entry_scenario
from upbit_agent_v6.models import MarketState, Orderbook, OrderbookUnit

KST = ZoneInfo("Asia/Seoul")
log = logging.getLogger("shadow_trader")

# ── 상수 ─────────────────────────────────────────────────────────────

UPBIT_WS_URL = "wss://api.upbit.com/websocket/v1"
UPBIT_REST_BASE = "https://api.upbit.com"

# Shadow CSV 스키마는 고정한다.
# 실행 중 feature 키가 추가/삭제되어도 헤더가 바뀌지 않도록 하여
# 컬럼 밀림(label_win 오염) 문제를 방지한다.
SHADOW_CSV_FIELDS = [
    "market",
    "entry_ts",
    "entry_trigger",
    "entry_hour_kst",
    "scenario_id",
    "zone",
    "input_state",
    "rvi",
    "pa",
    "obp",
    "best_share",
    "spread_pct",
    "pct_change_60s",
    "trade_imbalance",
    "trade_imbalance_raw",
    "pullback_ratio",
    "near_spike_age_sec",
    "pre_skip_120s",
    "pre_skip_rvi_low_120s",
    "pre_skip_spread_high_120s",
    "pre_skip_trade_imbalance_low_120s",
    "pre_skip_pullback_imbalance_low_120s",
    "confirm_rvi_required",
    "minutes_since_last_entry_market",
    "confirm_cond_breakout",
    "confirm_cond_rvi",
    "confirm_cond_obp",
    "confirm_cond_pct",
    "spike_high_price",
    "spike_base_price",
    "entry_price",
    "hour_sin",
    "hour_cos",
    "rvi_ladder_stage",
    "rvi_ladder_prev_mult",
    "rvi_ladder_required_mult",
    "rvi_ladder_pass",
    "rvi_ladder_triggered",
    "pct_change_1h",
    "pct_change_4h",
    "pct_change_24h",
    "vol_ratio_1h",
    "vol_ratio_4h",
    "is_higher_high_5h",
    "trend_slope_5h",
    "n_green_candles_5h",
    "mtf_cache_age_sec",
    "has_mtf_data",
    "intra_rvi",
    "intra_rvi_projected",
    # ── 시장 국면 피처 (신규) ──────────────────────────────────────────
    "btc_pct_1h",       # BTC 1시간 변동률 (알트 방향성 프록시)
    "market_up_ratio",  # 전체 마켓 중 최근 상승 비율 (시장 국면 프록시)
    # ── Pre-Spike 특화 피처 (SC14) ────────────────────────────────────
    "vol_accel_30s",    # 30초 거래량 가속도 (스파이크 직전 거래량 증가율)
    "rvi_tick_trend",   # 최근 3틱 RVI 변화 기울기 (상승 추세 강도)
    "label_win",
    "label_net_pnl_krw",
    "label_sum_exit_pnl_pct",
    "exit_reason",
    "exit_price",
    "hold_sec",
    "peak_price",
    "data_source",
]

# ── 멀티 시나리오 가설 정의 ─────────────────────────────────────────────────

@dataclass
class ScenarioDef:
    """
    가상 트레이딩 시나리오 가설 정의.

    ── 자동 튜닝 시스템 ──────────────────────────────────────────
    • entry_fn_id : 어떤 진입 로직을 사용할지 (기본값: id와 동일)
    • params      : 진입 임계값 dict → ScenarioAutoTuner가 자동으로 변경
    • parent_id   : 파생된 원본 시나리오 ID ("" = 원본)
    • generation  : 진화 세대 (0=원본, 1=1세대 파생, ...)
    • is_auto     : True = 자동 생성된 시나리오
    • status      : "active" | "archived"
    """
    id: str
    desc: str
    tp_pct: float           # 익절 비율
    sl_pct: float           # 손절 비율
    max_hold_sec: float     # 최대 보유 시간(초)
    min_cooldown_sec: float = 120.0   # 같은 종목 재진입 대기
    # ── 자동 튜닝 필드 ──────────────────────────────────────────
    entry_fn_id: str = ""           # 진입 로직 ID (미설정 시 sc.id 사용)
    params: dict = field(default_factory=dict)  # 튜닝 가능 임계값
    parent_id: str = ""             # 원본 시나리오 ID
    generation: int = 0             # 진화 세대
    is_auto: bool = False           # 자동 생성 여부
    status: str = "active"          # active | archived
    created_ts: float = 0.0         # 생성 시각 (Unix)


@dataclass
class ScenarioPos:
    """멀티 시나리오 가상 포지션"""
    scenario_id: str
    market: str
    entry_ts: float
    entry_price: float
    tp_price: float
    sl_price: float
    timeout_ts: float
    features: dict
    peak_price: float = 0.0


def _make_scenario_defs() -> list[ScenarioDef]:
    """
    12개 기본 시나리오 가설 정의.
    각 시나리오는 독립적으로 모든 구독 종목에 대해 가상 트레이딩을 수행해
    승률·손익을 집계하여 최적 진입 조건을 도출한다.

    SC02~SC13: SC01(스파이크+풀백)과 병렬로 실행.
    params dict = ScenarioAutoTuner가 자동 튜닝하는 임계값.
    entry_fn_id = _check_scenario_entry()에서 사용할 로직 키.
    """
    return [
        ScenarioDef(
            id="SC02_RVI_IMMEDIATE",
            desc="RVI≥2.0 즉시 진입 (강한 모멘텀, 풀백 불필요)",
            tp_pct=0.010, sl_pct=0.012, max_hold_sec=600, min_cooldown_sec=120,
            entry_fn_id="SC02",
            params={"rvi_min": 2.0, "imbalance_min": 5.0},
        ),
        ScenarioDef(
            id="SC03_STRONG_IMBALANCE",
            desc="매수 체결 불균형 ≥15 (강한 매수 압력)",
            tp_pct=0.009, sl_pct=0.010, max_hold_sec=480, min_cooldown_sec=90,
            entry_fn_id="SC03",
            params={"imbalance_min": 15.0, "rvi_min": 0.8},
        ),
        ScenarioDef(
            id="SC04_OBP_PRESSURE",
            desc="호가창 매수 압력 ≥0.72 + 체결 불균형 ≥8",
            tp_pct=0.008, sl_pct=0.010, max_hold_sec=480, min_cooldown_sec=90,
            entry_fn_id="SC04",
            params={"obp_min": 0.72, "imbalance_min": 8.0},
        ),
        ScenarioDef(
            id="SC05_BREAKOUT_PCT",
            desc="60초 가격변화 ≥1.5% + 불균형 ≥5 (돌파 즉시 진입)",
            tp_pct=0.012, sl_pct=0.014, max_hold_sec=720, min_cooldown_sec=120,
            entry_fn_id="SC05",
            params={"pct_min": 0.015, "imbalance_min": 5.0},
        ),
        ScenarioDef(
            id="SC06_COMBINED_MEDIUM",
            desc="중간 강도 복합 (RVI≥1.0 + 불균형≥5 + pct≥0.4%)",
            tp_pct=0.009, sl_pct=0.010, max_hold_sec=600, min_cooldown_sec=90,
            entry_fn_id="SC06",
            params={"rvi_min": 1.0, "imbalance_min": 5.0, "pct_min": 0.004},
        ),
        ScenarioDef(
            id="SC07_COMBINED_STRONG",
            desc="강한 복합 신호 (RVI≥3.0 + 불균형≥10 + pct≥0.8%)",
            tp_pct=0.015, sl_pct=0.015, max_hold_sec=900, min_cooldown_sec=180,
            entry_fn_id="SC07",
            params={"rvi_min": 3.0, "imbalance_min": 10.0, "pct_min": 0.008},
        ),
        ScenarioDef(
            id="SC08_INTRA_RVI_SURGE",
            desc="분봉 내 RVI 예측치 ≥3.0 (초기 스파이크 조기 감지)",
            tp_pct=0.012, sl_pct=0.012, max_hold_sec=600, min_cooldown_sec=120,
            entry_fn_id="SC08",
            params={"intra_rvi_min": 3.0, "imbalance_min": 3.0},
        ),
        ScenarioDef(
            id="SC09_PA_IMBALANCE",
            desc="가격 공격성(PA) ≥0.0003 + 불균형 ≥10",
            tp_pct=0.009, sl_pct=0.010, max_hold_sec=480, min_cooldown_sec=90,
            entry_fn_id="SC09",
            params={"pa_min": 0.0003, "imbalance_min": 10.0},
        ),
        ScenarioDef(
            id="SC10_MTF_TREND_ENTRY",
            desc="상위 타임프레임 상승 추세 + 모멘텀 (1h 우상향 + RVI≥0.8)",
            tp_pct=0.012, sl_pct=0.012, max_hold_sec=900, min_cooldown_sec=300,
            entry_fn_id="SC10",
            params={"pct_1h_min": 0.005, "rvi_min": 0.8},
        ),
        ScenarioDef(
            id="SC11_LOW_SPREAD_MOMO",
            desc="좁은 스프레드 ≤0.3% + 강한 모멘텀 (RVI≥1.5 + 불균형≥8)",
            tp_pct=0.009, sl_pct=0.010, max_hold_sec=540, min_cooldown_sec=120,
            entry_fn_id="SC11",
            params={"spread_max": 0.003, "rvi_min": 1.5, "imbalance_min": 8.0},
        ),
        ScenarioDef(
            id="SC12_STEADY_UPTREND",
            desc="꾸준한 상승 (녹색봉 ≥3 + 24h 변화 ≥2% + RVI≥0.5)",
            tp_pct=0.012, sl_pct=0.012, max_hold_sec=900, min_cooldown_sec=300,
            entry_fn_id="SC12",
            params={"n_green_min": 3, "pct_24h_min": 0.02, "rvi_min": 0.5},
        ),
        ScenarioDef(
            id="SC13_RVI_MED_PA",
            desc="중간 강도 진입 (RVI≥1.5 + PA≥0.0001 + 불균형≥3)",
            tp_pct=0.008, sl_pct=0.010, max_hold_sec=480, min_cooldown_sec=90,
            entry_fn_id="SC13",
            params={"rvi_min": 1.5, "pa_min": 0.0001, "imbalance_min": 3.0},
        ),
        # ── SC14: Pre-Spike 조기 예측 진입 ──────────────────────────────
        # 스파이크 직전/초기 단계에 진입하여 급등 수익 선취
        # 조건: 조용한 거래량 축적(RVI 1~4) + CVD 양전환 + 호가 매수압 + 분봉 내 RVI 급등 징조
        # [2026-04-01] TP 1.5%→0.5%, max_hold 480→300초: 실거래 파라미터 통일
        # 이유: TP 1.5% 기준 TP 히트율 7.9% → TP 0.5% 기준 34.1%로 상승
        #       모델이 실거래(TP 0.5%)와 동일한 조건으로 학습해야 실거래 적용 가능
        ScenarioDef(
            id="SC14_PRE_SPIKE_ENTRY",
            desc="조기 예측 진입: 스파이크 직전 신호 포착 (CVD↑ + intra_rvi 급등 징조 + 시장 우호)",
            tp_pct=0.005, sl_pct=0.008, max_hold_sec=300, min_cooldown_sec=120,
            entry_fn_id="SC14",
            params={
                "rvi_min": 1.0,          # 조용한 축적 단계 (낮은 RVI)
                "rvi_max": 5.0,          # 이미 과열 상태면 진입 안 함 (늦음)
                "cvd_slope_min": 0.0,    # CVD 기울기 양수 (매수 압력 축적 중)
                "intra_rvi_min": 3.0,    # 분봉 내 RVI 급등 예측 (점화 신호)
                "pct_min": 0.003,        # 완만한 상승 중 (워밍업)
                "pct_max": 0.009,        # 이미 급등 중이면 진입 안 함
                "imbalance_min": 3.0,    # 매수 체결 우세
                "imbalance_max": 18.0,   # 극도로 높으면 이미 늦음
                "obp_min": 0.58,         # 호가창 매수 우세
                "pa_min": 0.00005,       # 가격 가속도 양수
                "market_up_ratio_min": 0.38,  # 전체 시장 38% 이상 상승 중
                "btc_pct_1h_min": -0.015,     # BTC 1.5% 이상 하락 중이면 거부
            },
        ),
        # SC14 타이트 변형: SL 더 타이트하게 + 보유시간 단축
        # [2026-04-01] TP 1.5%→0.5%, SL 0.6%→0.5%, max_hold 360→180초
        ScenarioDef(
            id="SC14_PRE_SPIKE_ENTRY_T1",
            desc="조기 예측 진입 타이트: TP 0.5% / SL 0.5% / 보유 3분 (빠른 청산)",
            tp_pct=0.005, sl_pct=0.005, max_hold_sec=180, min_cooldown_sec=120,
            entry_fn_id="SC14",
            params={
                "rvi_min": 1.2,
                "rvi_max": 4.0,
                "cvd_slope_min": 0.0,
                "intra_rvi_min": 4.0,    # 더 강한 초기 점화 신호 요구
                "pct_min": 0.003,
                "pct_max": 0.008,
                "imbalance_min": 4.0,
                "imbalance_max": 15.0,
                "obp_min": 0.62,
                "pa_min": 0.00008,
                "market_up_ratio_min": 0.40,
                "btc_pct_1h_min": -0.010,
            },
        ),
        # SC14 미드 변형: TP 0.8% (실거래 중간값 탐색)
        # [2026-04-01] W1(TP 2.0%) → 0.8%로 하향, max_hold 480초
        ScenarioDef(
            id="SC14_PRE_SPIKE_ENTRY_W1",
            desc="조기 예측 진입 미드: TP 0.8% / SL 0.8% / 보유 8분 (중간 목표)",
            tp_pct=0.008, sl_pct=0.008, max_hold_sec=480, min_cooldown_sec=120,
            entry_fn_id="SC14",
            params={
                "rvi_min": 1.0,
                "rvi_max": 5.0,
                "cvd_slope_min": 0.0,
                "intra_rvi_min": 3.0,
                "pct_min": 0.002,
                "pct_max": 0.010,
                "imbalance_min": 3.0,
                "imbalance_max": 20.0,
                "obp_min": 0.55,
                "pa_min": 0.00004,
                "market_up_ratio_min": 0.35,
                "btc_pct_1h_min": -0.020,
            },
        ),
    ]


def _check_scenario_entry(sc: ScenarioDef, qf: dict) -> bool:
    """
    시나리오별 진입 조건 체크.

    sc.entry_fn_id (또는 sc.id 접두사 2자리)로 어떤 로직을 쓸지 결정하고,
    sc.params dict에서 임계값을 읽어 적용한다.
    → ScenarioAutoTuner가 params를 조정하면 자동으로 반영됨.
    """
    rvi        = qf.get("rvi", 0.0) or 0.0
    trade_imb  = qf.get("trade_imbalance", 0.0) or 0.0
    pct        = qf.get("pct_change_60s", 0.0) or 0.0
    obp        = qf.get("obp", 0.0) or 0.0
    pa         = qf.get("pa", 0.0) or 0.0
    spread     = qf.get("spread_pct", 1.0) or 1.0
    intra_proj = qf.get("intra_rvi_projected", 0.0) or 0.0
    is_hh5h    = qf.get("is_higher_high_5h", 0) or 0
    pct_1h     = qf.get("pct_change_1h", 0.0) or 0.0
    n_green    = qf.get("n_green_candles_5h", 0) or 0
    pct_24h    = qf.get("pct_change_24h", 0.0) or 0.0

    # entry_fn_id 결정 (미설정이면 sc.id 4자리 접두사 사용)
    fn_id = sc.entry_fn_id or sc.id[:4]
    p = sc.params  # 자동 튜닝된 임계값

    # ── SC02: RVI 즉시 진입 ──────────────────────────────────────
    if fn_id in ("SC02", "SC02_RVI_IMMEDIATE"):
        return rvi >= p.get("rvi_min", 2.0) and trade_imb >= p.get("imbalance_min", 5.0)
    # ── SC03: 강한 체결 불균형 ──────────────────────────────────
    elif fn_id in ("SC03", "SC03_STRONG_IMBALANCE"):
        return trade_imb >= p.get("imbalance_min", 15.0) and rvi >= p.get("rvi_min", 0.8)
    # ── SC04: 호가창 압력 ────────────────────────────────────────
    elif fn_id in ("SC04", "SC04_OBP_PRESSURE"):
        return obp >= p.get("obp_min", 0.72) and trade_imb >= p.get("imbalance_min", 8.0)
    # ── SC05: 돌파 가격변화 ──────────────────────────────────────
    elif fn_id in ("SC05", "SC05_BREAKOUT_PCT"):
        return pct >= p.get("pct_min", 0.015) and trade_imb >= p.get("imbalance_min", 5.0)
    # ── SC06: 중간 강도 복합 ─────────────────────────────────────
    elif fn_id in ("SC06", "SC06_COMBINED_MEDIUM"):
        return (rvi >= p.get("rvi_min", 1.0)
                and trade_imb >= p.get("imbalance_min", 5.0)
                and pct >= p.get("pct_min", 0.004))
    # ── SC07: 강한 복합 신호 ─────────────────────────────────────
    elif fn_id in ("SC07", "SC07_COMBINED_STRONG"):
        return (rvi >= p.get("rvi_min", 3.0)
                and trade_imb >= p.get("imbalance_min", 10.0)
                and pct >= p.get("pct_min", 0.008))
    # ── SC08: 분봉 내 RVI 급등 ───────────────────────────────────
    elif fn_id in ("SC08", "SC08_INTRA_RVI_SURGE"):
        return intra_proj >= p.get("intra_rvi_min", 3.0) and trade_imb >= p.get("imbalance_min", 3.0)
    # ── SC09: PA + 불균형 ────────────────────────────────────────
    elif fn_id in ("SC09", "SC09_PA_IMBALANCE"):
        return pa >= p.get("pa_min", 0.0003) and trade_imb >= p.get("imbalance_min", 10.0)
    # ── SC10: MTF 추세 진입 ──────────────────────────────────────
    elif fn_id in ("SC10", "SC10_MTF_TREND_ENTRY"):
        return is_hh5h == 1 and pct_1h >= p.get("pct_1h_min", 0.005) and rvi >= p.get("rvi_min", 0.8)
    # ── SC11: 좁은 스프레드 + 모멘텀 ────────────────────────────
    elif fn_id in ("SC11", "SC11_LOW_SPREAD_MOMO"):
        return (spread <= p.get("spread_max", 0.003)
                and rvi >= p.get("rvi_min", 1.5)
                and trade_imb >= p.get("imbalance_min", 8.0))
    # ── SC12: 꾸준한 상승 추세 ──────────────────────────────────
    elif fn_id in ("SC12", "SC12_STEADY_UPTREND"):
        return (n_green >= p.get("n_green_min", 3)
                and pct_24h >= p.get("pct_24h_min", 0.02)
                and rvi >= p.get("rvi_min", 0.5))
    # ── SC13: 중간 강도 RVI + PA ─────────────────────────────────
    elif fn_id in ("SC13", "SC13_RVI_MED_PA"):
        return (rvi >= p.get("rvi_min", 1.5)
                and pa >= p.get("pa_min", 0.0001)
                and trade_imb >= p.get("imbalance_min", 3.0))
    # ── SC14: Pre-Spike 조기 예측 진입 ──────────────────────────
    # 스파이크 직전 조용한 축적 + 초기 점화 신호 포착 → 선진입
    elif fn_id in ("SC14", "SC14_PRE_SPIKE_ENTRY"):
        cvd_slope = qf.get("cvd_slope_30s", 0.0) or 0.0
        market_up = qf.get("market_up_ratio", 0.5) or 0.5
        btc_pct1h = qf.get("btc_pct_1h", 0.0) or 0.0
        return (
            # [1] 조용한 축적 단계: RVI 낮지만 상승 중
            p.get("rvi_min", 1.0) <= rvi <= p.get("rvi_max", 5.0)
            # [2] CVD 기울기 양수: 매수 압력 축적 중
            and cvd_slope >= p.get("cvd_slope_min", 0.0)
            # [3] 초기 점화 신호: 분봉 내 RVI 급등 예측
            and intra_proj >= p.get("intra_rvi_min", 3.0)
            # [4] 완만한 상승 중 (급등 전 워밍업, 이미 급등 중이면 제외)
            and p.get("pct_min", 0.003) <= pct <= p.get("pct_max", 0.009)
            # [5] 매수 체결 우세 (적당한 범위)
            and p.get("imbalance_min", 3.0) <= trade_imb <= p.get("imbalance_max", 18.0)
            # [6] 호가 매수 압력
            and obp >= p.get("obp_min", 0.58)
            # [7] 가격 가속도 양수
            and pa >= p.get("pa_min", 0.00005)
            # [8] 시장 맥락: 전체 시장 우호적
            and market_up >= p.get("market_up_ratio_min", 0.38)
            # [9] BTC 폭락 중이면 진입 금지
            and btc_pct1h >= p.get("btc_pct_1h_min", -0.015)
        )
    return False


# ── ScenarioRegistry: 자동 생성 시나리오 JSON 영속성 ─────────────────────────

class ScenarioRegistry:
    """
    ScenarioAutoTuner가 생성한 시나리오를 JSON으로 저장·복원.
    재시작 시 이전 진화 결과를 이어받아 학습 연속성을 유지한다.

    파일: upbit_agent_v6/logs/scenario_registry.json
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._auto_scenarios: list[ScenarioDef] = []
        self._archived_ids: set[str] = set()
        self._load()

    # ── 영속화 ──────────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._archived_ids = set(data.get("archived_ids", []))
            for raw in data.get("auto_scenarios", []):
                sc = ScenarioDef(
                    id=raw["id"],
                    desc=raw.get("desc", ""),
                    tp_pct=float(raw.get("tp_pct", 0.010)),
                    sl_pct=float(raw.get("sl_pct", 0.012)),
                    max_hold_sec=float(raw.get("max_hold_sec", 600)),
                    min_cooldown_sec=float(raw.get("min_cooldown_sec", 120)),
                    entry_fn_id=raw.get("entry_fn_id", ""),
                    params=raw.get("params", {}),
                    parent_id=raw.get("parent_id", ""),
                    generation=int(raw.get("generation", 1)),
                    is_auto=True,
                    status=raw.get("status", "active"),
                    created_ts=float(raw.get("created_ts", 0.0)),
                )
                self._auto_scenarios.append(sc)
            log.info(
                f"[Registry] 로드 완료: 자동시나리오={len(self._auto_scenarios)}개 "
                f"아카이브={len(self._archived_ids)}개"
            )
        except Exception as e:
            log.warning(f"[Registry] 로드 실패 (신규 시작): {e}")

    def save(self, engine: "ScenarioEngine") -> None:
        """현재 엔진 상태를 JSON으로 저장"""
        auto_list = []
        archived = set(self._archived_ids)
        for sc in engine.scenarios:
            if sc.status == "archived":
                archived.add(sc.id)
            if sc.is_auto:
                auto_list.append({
                    "id": sc.id,
                    "desc": sc.desc,
                    "tp_pct": sc.tp_pct,
                    "sl_pct": sc.sl_pct,
                    "max_hold_sec": sc.max_hold_sec,
                    "min_cooldown_sec": sc.min_cooldown_sec,
                    "entry_fn_id": sc.entry_fn_id,
                    "params": sc.params,
                    "parent_id": sc.parent_id,
                    "generation": sc.generation,
                    "status": sc.status,
                    "created_ts": sc.created_ts,
                })
        self.path.write_text(
            json.dumps(
                {
                    "auto_scenarios": auto_list,
                    "archived_ids": sorted(archived),
                    "updated_at": time.time(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    @property
    def auto_scenarios(self) -> list[ScenarioDef]:
        return self._auto_scenarios

    @property
    def archived_ids(self) -> set[str]:
        return set(self._archived_ids)


# ── ScenarioAutoTuner: 성능 분석 → 자동 파라미터 튜닝 + 시나리오 진화 ──────────

class ScenarioAutoTuner:
    """
    시나리오별 누적 성과(승률·손익)를 분석하여 자동으로 파라미터를 조정하고
    새로운 시나리오 가설을 생성한다.

    ── 동작 원리 ────────────────────────────────────────────────────────────
    1. 분석 주기마다 각 시나리오의 누적 통계 조회
    2. 충분한 샘플(MIN_SAMPLES) 확보 시 성과 평가
    3. 우수 시나리오 → 강화 변형(T) + 넓은TP 변형(W) 자동 생성
    4. 부진 시나리오(BAD_WIN_RATE 이하 + ARCHIVE_SAMPLES 이상) → 아카이브
    5. 생성된 시나리오를 ScenarioEngine에 동적 추가 + JSON에 영속 저장

    ── 변형 종류 ────────────────────────────────────────────────────────────
    T (Tighter)  : 진입 조건을 TIGHT_FACTOR(20%) 강화 → 선택성↑ 승률↑ 가설
    W (Wider TP) : TP를 TP_FACTOR(30%) 확대, 보유시간 TP_HOLD_FACTOR(20%)↑
                   → 추세 지속 수익 포착 가설
    """

    MIN_SAMPLES: int = 30       # 분석 최소 샘플 수
    ARCHIVE_SAMPLES: int = 60   # 아카이브 결정 최소 샘플 수
    GOOD_WIN_RATE: float = 0.42 # 우수 시나리오 승률 임계값
    BAD_WIN_RATE: float = 0.20  # 부진 시나리오 승률 임계값
    MAX_AUTO: int = 30          # 자동 생성 최대 시나리오 수
    TIGHT_FACTOR: float = 1.20  # 진입 조건 강화 배율 (_min 파라미터)
    SPREAD_TIGHT: float = 0.85  # spread_max 강화 배율 (_max 파라미터)
    TP_FACTOR: float = 1.30     # TP 확대 배율
    TP_HOLD_FACTOR: float = 1.20  # 최대 보유시간 확대 배율 (넓은TP 변형)

    def __init__(self, registry: ScenarioRegistry) -> None:
        self.registry = registry
        self._generated_ids: set[str] = {
            sc.id for sc in registry.auto_scenarios
        }

    # ── 메인 분석 진입점 ─────────────────────────────────────────────────────

    def run(self, engine: "ScenarioEngine") -> None:
        """성과 분석 → 인사이트 로그 → 파생 시나리오 생성 → 저장"""
        log.info("=" * 60)
        log.info("[TUNER] 시나리오 자동 튜닝 분석 시작")

        new_scenarios: list[ScenarioDef] = []
        auto_active = sum(
            1 for sc in engine.scenarios
            if sc.is_auto and sc.status == "active"
        )

        for sc in list(engine.scenarios):  # 순회 중 추가되므로 복사
            if sc.status != "active":
                continue
            st = engine._stats.get(sc.id, {})
            n = st.get("entries", 0)

            # 샘플 부족 → 스킵
            if n < self.MIN_SAMPLES:
                log.info(
                    f"[TUNER] {sc.id:<30} n={n:3d} (<{self.MIN_SAMPLES}, 스킵)"
                )
                continue

            wins = st.get("wins", 0)
            win_rate = wins / n
            total_pnl = st.get("pnl", 0.0)
            avg_pnl = total_pnl / n
            ev = win_rate * avg_pnl  # 기대값

            log.info(
                f"[TUNER] {sc.id:<30} n={n:3d} "
                f"win={win_rate:.1%} avg={avg_pnl:+.0f}원 ev={ev:+.1f}"
            )

            # ① 부진 시나리오 아카이브
            if win_rate < self.BAD_WIN_RATE and n >= self.ARCHIVE_SAMPLES:
                sc.status = "archived"
                log.info(
                    f"[TUNER] ⛔ {sc.id} 아카이브 "
                    f"(win={win_rate:.1%} n={n} < {self.BAD_WIN_RATE:.0%})"
                )
                continue

            # ② 우수 시나리오 → 파생 시나리오 생성
            if win_rate >= self.GOOD_WIN_RATE and avg_pnl > 0:
                if auto_active >= self.MAX_AUTO:
                    log.info(
                        f"[TUNER] ℹ️  최대 자동 시나리오 수({self.MAX_AUTO}) 도달, 생성 스킵"
                    )
                    continue

                # T 변형: 진입 조건 강화
                tight_id = f"{sc.id}_T{sc.generation + 1}"
                if tight_id not in self._generated_ids:
                    tight = self._create_tight(sc)
                    new_scenarios.append(tight)
                    self._generated_ids.add(tight_id)
                    auto_active += 1
                    log.info(
                        f"[TUNER] ✅ T변형 생성: {tight_id} "
                        f"(params={tight.params})"
                    )

                # W 변형: TP 확대
                wide_id = f"{sc.id}_W{sc.generation + 1}"
                if wide_id not in self._generated_ids and auto_active < self.MAX_AUTO:
                    wide = self._create_wide_tp(sc)
                    new_scenarios.append(wide)
                    self._generated_ids.add(wide_id)
                    auto_active += 1
                    log.info(
                        f"[TUNER] ✅ W변형 생성: {wide_id} "
                        f"(tp={wide.tp_pct:.3f} hold={wide.max_hold_sec:.0f}s)"
                    )

        # ③ 신규 시나리오 엔진에 동적 추가
        if new_scenarios:
            for sc in new_scenarios:
                engine.add_scenario(sc)
            log.info(f"[TUNER] 신규 시나리오 {len(new_scenarios)}개 추가")

        # ④ JSON 저장
        self.registry.save(engine)

        active_cnt = sum(1 for sc in engine.scenarios if sc.status == "active")
        archived_cnt = sum(1 for sc in engine.scenarios if sc.status == "archived")
        log.info(
            f"[TUNER] 완료 — 활성={active_cnt}개 아카이브={archived_cnt}개 "
            f"신규={len(new_scenarios)}개"
        )
        log.info("=" * 60)

    # ── 파생 시나리오 생성 ──────────────────────────────────────────────────

    def _create_tight(self, sc: ScenarioDef) -> ScenarioDef:
        """
        진입 조건을 TIGHT_FACTOR(20%) 강화한 T 변형.
        _min 파라미터 ×1.2, _max 파라미터 ×0.85, 정수(_min 접미사 없음) 그대로.
        가설: 조건을 엄격히 해서 선택성을 높이면 승률이 개선된다.
        """
        new_params: dict = {}
        for k, v in sc.params.items():
            if k.endswith("_min"):
                new_params[k] = round(float(v) * self.TIGHT_FACTOR, 6)
            elif k.endswith("_max"):
                new_params[k] = round(float(v) * self.SPREAD_TIGHT, 6)
            else:
                new_params[k] = v
        return ScenarioDef(
            id=f"{sc.id}_T{sc.generation + 1}",
            desc=f"{sc.desc} [조건강화+{int((self.TIGHT_FACTOR-1)*100)}%]",
            tp_pct=sc.tp_pct,
            sl_pct=sc.sl_pct,
            max_hold_sec=sc.max_hold_sec,
            min_cooldown_sec=sc.min_cooldown_sec,
            entry_fn_id=sc.entry_fn_id or sc.id,
            params=new_params,
            parent_id=sc.id,
            generation=sc.generation + 1,
            is_auto=True,
            status="active",
            created_ts=time.time(),
        )

    def _create_wide_tp(self, sc: ScenarioDef) -> ScenarioDef:
        """
        TP를 TP_FACTOR(30%) 확대하고 보유시간도 TP_HOLD_FACTOR(20%) 늘린 W 변형.
        진입 조건은 원본과 동일.
        가설: 추세가 지속될 때 더 넓은 TP로 더 큰 수익을 얻는다.
        """
        return ScenarioDef(
            id=f"{sc.id}_W{sc.generation + 1}",
            desc=f"{sc.desc} [TP+{int((self.TP_FACTOR-1)*100)}%]",
            tp_pct=round(sc.tp_pct * self.TP_FACTOR, 4),
            sl_pct=sc.sl_pct,
            max_hold_sec=round(sc.max_hold_sec * self.TP_HOLD_FACTOR),
            min_cooldown_sec=sc.min_cooldown_sec,
            entry_fn_id=sc.entry_fn_id or sc.id,
            params=sc.params.copy(),
            parent_id=sc.id,
            generation=sc.generation + 1,
            is_auto=True,
            status="active",
            created_ts=time.time(),
        )


class ScenarioEngine:
    """
    멀티 시나리오 병렬 가상 트레이딩 엔진.

    ShadowTrader(SC01_SPIKE_PULLBACK)와 별개로 SC02~SC13 시나리오를
    모든 구독 종목에 대해 독립적으로 병렬 실행하여 각 가설의 승률/손익을
    실시간으로 집계한다.

    설계 원칙:
      - ShadowTrader._states (MarketState) 참조 공유 (데이터 중복 없음)
      - ShadowTrader._completed (flush 버퍼) 참조 공유 (CSV에 자동 포함)
      - ShadowTrader._out_f (JSONL 출력) 참조 공유 (실시간 append)
      - 시나리오별, 종목별 쿨다운으로 중복 진입 방지
      - 1 (market × scenario_id) = 최대 1개 활성 포지션
    """

    def __init__(
        self,
        scenarios: list[ScenarioDef],
        states: dict,           # ShadowTrader._states 참조
        completed: list,        # ShadowTrader._completed 참조 (공유 버퍼)
        out_f,                  # ShadowTrader._out_f 참조
        virtual_position_krw: float,
        max_positions_per_market: int = 3,
        registry_path: Optional[Path] = None,
    ) -> None:
        self.scenarios = scenarios
        self._states = states
        self._completed = completed
        self._out_f = out_f
        self.vp_krw = virtual_position_krw
        self.max_per_market = max_positions_per_market

        # ── 자동 튜닝 시스템 ─────────────────────────────────────────────
        _reg_path = registry_path or (
            Path(__file__).parent.parent
            / "upbit_agent_v6" / "logs" / "scenario_registry.json"
        )
        self._registry = ScenarioRegistry(_reg_path)
        self._tuner = ScenarioAutoTuner(self._registry)

        # 레지스트리에서 이전 자동 생성 시나리오 복원
        for sc in self._registry.auto_scenarios:
            if sc.id not in {s.id for s in self.scenarios}:
                self.scenarios.append(sc)
                log.info(f"[SC_ENGINE] 이전 세션 시나리오 복원: {sc.id}")

        # archived_ids 상태 반영
        for sc in self.scenarios:
            if sc.id in self._registry.archived_ids:
                sc.status = "archived"

        # (market, scenario_id) → 마지막 진입 시각
        self._last_entry: dict[tuple[str, str], float] = {}
        # 활성 포지션
        self._positions: list[ScenarioPos] = []
        # 시나리오별 통계
        self._stats: dict[str, dict] = {
            sc.id: {"entries": 0, "wins": 0, "losses": 0, "pnl": 0.0}
            for sc in scenarios
        }
        self._total_entries = 0
        self._total_completed = 0
        self._last_tune_ts: float = time.time()

    # ── 동적 시나리오 추가 ──────────────────────────────────────────────────

    def add_scenario(self, sc: ScenarioDef) -> None:
        """새 시나리오를 실행 중에 동적으로 추가 (AutoTuner 호출 시 사용)"""
        if sc.id in {s.id for s in self.scenarios}:
            log.debug(f"[SC_ENGINE] 시나리오 중복, 스킵: {sc.id}")
            return
        self.scenarios.append(sc)
        self._stats[sc.id] = {"entries": 0, "wins": 0, "losses": 0, "pnl": 0.0}
        log.info(
            f"[SC_ENGINE] 🆕 시나리오 추가: {sc.id} "
            f"(세대={sc.generation} tp={sc.tp_pct:.3f} "
            f"params={sc.params})"
        )

    # ── 자동 튜닝 트리거 ────────────────────────────────────────────────────

    def run_autotuner(self) -> None:
        """ScenarioAutoTuner 실행 (30분 간격으로 _ws_loop에서 호출)"""
        self._last_tune_ts = time.time()
        self._tuner.run(self)

    def tick(self, market: str, qf: dict, now: float) -> None:
        """매 틱 — 전체 시나리오 진입 조건을 병렬로 체크 (archived 제외)"""
        ep = qf.get("entry_price", 0.0) or 0.0
        if ep <= 0:
            return

        # 이 market에서 현재 열려 있는 ScenarioPos 수
        market_active = sum(1 for p in self._positions if p.market == market)

        for sc in self.scenarios:
            # ── archived 시나리오 건너뜀 ───────────────────────────────
            if sc.status != "active":
                continue
            # ① 쿨다운 체크
            key = (market, sc.id)
            if now - self._last_entry.get(key, 0.0) < sc.min_cooldown_sec:
                continue
            # ② 동일 (market, scenario) 포지션 이미 존재
            if any(p.market == market and p.scenario_id == sc.id
                   for p in self._positions):
                continue
            # ③ 이 market 최대 동시 포지션 제한
            if market_active >= self.max_per_market:
                break
            # ④ 진입 조건 체크
            if not _check_scenario_entry(sc, qf):
                continue

            # ── 가상 진입 ──
            feat = {**qf, "scenario_id": sc.id, "entry_trigger": sc.id}
            pos = ScenarioPos(
                scenario_id=sc.id,
                market=market,
                entry_ts=now,
                entry_price=ep,
                tp_price=ep * (1 + sc.tp_pct),
                sl_price=ep * (1 - sc.sl_pct),
                timeout_ts=now + sc.max_hold_sec,
                features=feat,
                peak_price=ep,
            )
            self._positions.append(pos)
            self._last_entry[key] = now
            self._stats[sc.id]["entries"] += 1
            self._total_entries += 1
            market_active += 1
            log.info(
                f"[SC_ENTRY] {sc.id} {market} price={ep:.0f} "
                f"rvi={qf.get('rvi', 0):.2f} imb={qf.get('trade_imbalance', 0):.1f} "
                f"pct={qf.get('pct_change_60s', 0) * 100:.2f}%"
            )

    def check_positions(self, now: float) -> None:
        """열린 시나리오 포지션 TP/SL/timeout 체크"""
        remaining = []
        for pos in self._positions:
            st = self._states.get(pos.market)
            if not st or not st.price_ticks:
                remaining.append(pos)
                continue
            cur = st.price_ticks[-1][1]
            if cur > pos.peak_price:
                pos.peak_price = cur

            if cur >= pos.tp_price:
                self._close(pos, pos.tp_price, "tp", now)
            elif cur <= pos.sl_price:
                self._close(pos, pos.sl_price, "sl", now)
            elif now >= pos.timeout_ts:
                self._close(pos, cur, "timeout", now)
            else:
                remaining.append(pos)
        self._positions = remaining

    def _close(
        self, pos: ScenarioPos, exit_price: float, exit_reason: str, now: float
    ) -> None:
        net_pct = (exit_price - pos.entry_price) / pos.entry_price
        # TP hit 여부가 아닌 실제 수익(net_pct > 0) 기준으로 label_win 산정
        # → TP 미달 타임아웃이어도 수익이면 win=1, 손실이면 win=0
        label_win = 1 if net_pct > 0 else 0
        hold_sec = now - pos.entry_ts

        sample = {
            **pos.features,
            "label_win": label_win,
            "label_net_pnl_krw": round(net_pct * self.vp_krw, 4),
            "label_sum_exit_pnl_pct": net_pct * 100,
            "exit_reason": exit_reason,
            "exit_price": exit_price,
            "hold_sec": hold_sec,
            "peak_price": pos.peak_price,
            "data_source": "shadow_multi",
        }
        self._completed.append(sample)
        self._out_f.write(json.dumps(sample, ensure_ascii=False) + "\n")
        self._out_f.flush()
        self._total_completed += 1

        st = self._stats.get(pos.scenario_id, {})
        st["wins" if label_win else "losses"] = (
            st.get("wins" if label_win else "losses", 0) + 1
        )
        st["pnl"] = st.get("pnl", 0.0) + net_pct * self.vp_krw
        log.info(
            f"[SC_EXIT] {pos.scenario_id} {pos.market} {exit_reason} "
            f"pnl={net_pct * 100:.2f}% hold={hold_sec:.0f}s win={label_win}"
        )

    def log_stats(self) -> None:
        """시나리오별 통계 로그 출력 (archived 제외)"""
        active_pos = len(self._positions)
        active_sc = sum(1 for sc in self.scenarios if sc.status == "active")
        archived_sc = sum(1 for sc in self.scenarios if sc.status == "archived")
        log.info(
            f"[SC_STATS] 총진입={self._total_entries} 완료={self._total_completed} "
            f"활성포지션={active_pos} | 시나리오: 활성={active_sc} 아카이브={archived_sc}"
        )
        for sc in sorted(self.scenarios, key=lambda s: s.generation):
            if sc.status == "archived":
                continue
            st = self._stats.get(sc.id, {})
            e = st.get("entries", 0)
            if e == 0:
                continue
            w = st.get("wins", 0)
            wr = 100.0 * w / e
            tag = "🤖" if sc.is_auto else "  "
            log.info(
                f"  {tag}{sc.id:<30} n={e:3d} win={wr:4.0f}% "
                f"pnl={st['pnl']:+8.0f}원  gen={sc.generation}"
            )

    @property
    def active_positions(self) -> int:
        return len(self._positions)


# ── 데이터 클래스 ─────────────────────────────────────────────────────

@dataclass
class MultiTFCache:
    """멀티타임프레임 캐시 (종목별, REST API로 주기적 갱신)"""
    # 가격 변화율
    pct_change_1h: float = 0.0      # 1시간봉 기준 변화율
    pct_change_4h: float = 0.0      # 4시간봉 기준 변화율
    pct_change_24h: float = 0.0     # 일봉 기준 변화율 (전일 종가 대비)
    # 거래량 비율 (현재 봉 vs 최근 5봉 평균)
    vol_ratio_1h: float = 1.0       # 1시간봉 거래량 비율
    vol_ratio_4h: float = 1.0       # 4시간봉 거래량 비율
    # 추세 구조
    is_higher_high_5h: int = 0      # 최근 5개 1h봉 고점이 우상향 (0/1)
    trend_slope_5h: float = 0.0     # 최근 5개 1h봉 종가 선형회귀 기울기 (정규화)
    n_green_candles_5h: int = 0     # 최근 5개 1h봉 중 양봉 수 (0~5)
    # 메타
    last_updated_ts: float = 0.0    # 마지막 갱신 Unix 타임스탬프
    has_data: int = 0               # 유효 데이터 존재 여부 (0/1)


@dataclass
class PullbackPhase:
    """풀백 상태 머신 (에이전트 PullbackShadowState와 동일)"""
    phase: str = "IDLE"           # IDLE → ARMED → WATCHING → READY_TO_ENTER
    started_ts: float = 0.0
    ready_ts: float = 0.0
    spike_base_price: float = 0.0
    spike_high_price: float = 0.0
    pullback_ratio: float = 0.0


@dataclass
class SpikeArmedState:
    """스파이크 감지 후 풀백 대기 상태"""
    armed_ts: float = 0.0
    arm_price: float = 0.0


@dataclass
class ShadowPosition:
    """가상 진입 포지션 (결과 추적 중)"""
    market: str
    entry_ts: float
    entry_price: float
    tp_price: float           # take-profit 가격
    sl_price: float           # stop-loss 가격
    timeout_ts: float         # 최대 보유 시간
    features: dict[str, Any]  # 진입 시점 피처
    peak_price: float = 0.0
    trailing_sl_price: float = 0.0


# ── Shadow Trader 핵심 로직 ────────────────────────────────────────────

class ShadowTrader:
    def __init__(self, cfg: "ShadowConfig") -> None:
        self.cfg = cfg
        # 종목별 MarketState
        self._states: dict[str, MarketState] = {}
        # 종목별 풀백 상태 머신
        self._pullback: dict[str, PullbackPhase] = {}
        # 종목별 RVI ladder 상태
        self._rvi_ladder_state: dict[str, dict[str, float]] = {}
        # 종목별 스파이크 감지 상태
        self._armed: dict[str, SpikeArmedState | None] = {}
        # 가상 포지션 목록 (결과 추적 중)
        self._positions: list[ShadowPosition] = []
        # 시장별 마지막 가상 진입 시각 (쿨다운용)
        self._last_entry_ts: dict[str, float] = {}
        # 완료된 샘플 버퍼
        self._completed: list[dict[str, Any]] = []
        # ── 멀티타임프레임 캐시 (종목별, REST로 주기 갱신) ──
        self._mtf_cache: dict[str, MultiTFCache] = {}
        # 출력 파일
        self.cfg.output_jsonl.parent.mkdir(parents=True, exist_ok=True)
        self._out_f = open(self.cfg.output_jsonl, "a", encoding="utf-8")
        self._total_entries = 0
        self._total_completed = 0

        # ── 멀티 시나리오 엔진 (SC02~SC13 병렬 실행) ──────────────────
        # _states, _completed, _out_f 참조를 공유하므로 별도 초기화 불필요
        _sc_registry_path = (
            Path(__file__).parent.parent
            / "upbit_agent_v6" / "logs" / "scenario_registry.json"
        )
        self._scenario_engine = ScenarioEngine(
            scenarios=_make_scenario_defs(),
            states=self._states,
            completed=self._completed,
            out_f=self._out_f,
            virtual_position_krw=cfg.virtual_position_krw,
            registry_path=_sc_registry_path,
        )

    # ── WebSocket 메시지 처리 ──────────────────────────────────────────

    def on_ticker(self, market: str, data: dict) -> None:
        """Ticker 수신: 가격 틱 업데이트
        
        ※ acc_trade_volume = 당일 00:00 이후 누적 거래량 → 분봉 거래량이 아님.
           minute_volumes는 refresh_minute_volumes()에서 REST API를 통해 별도로 채움.
        """
        st = self._get_state(market)
        price = float(data.get("trade_price", 0) or 0)
        ts = float(data.get("timestamp", time.time() * 1000)) / 1000.0
        if price > 0:
            st.price_ticks.append((ts, price))
            st.last_ticker_ts = ts

    def on_trade(self, market: str, data: dict) -> None:
        """Trade 수신: 체결 업데이트
        
        ※ calculator.py의 _trade_window_buy_sell()은 "BID"/"ASK" 대문자를 기대함.
           market_data_service.py도 trade.ask_bid (대문자) 그대로 저장함.
           따라서 소문자 변환 없이 원본 대문자 그대로 저장해야 함.
        """
        st = self._get_state(market)
        ts = float(data.get("timestamp", time.time() * 1000)) / 1000.0
        # 업비트 WS: ask_bid = "ASK"(매도체결) or "BID"(매수체결) — 대문자 그대로 유지
        side = data.get("ask_bid", "ASK").upper()  # "BID" 또는 "ASK"
        vol = float(data.get("trade_volume", 0) or 0)
        if vol > 0:
            st.recent_trades.append((ts, side, vol))
            st.last_trade_ts = ts

            # 현재 분봉(60초 경계) 내 누적 거래량 실시간 추적
            now_ts = ts
            current_minute_start = float(int(now_ts // 60) * 60)
            if st.intra_minute_start_ts != current_minute_start:
                st.intra_minute_start_ts = current_minute_start
                st.intra_minute_vol = vol
            else:
                st.intra_minute_vol += vol

    def on_orderbook(self, market: str, data: dict) -> None:
        """Orderbook 수신: 호가 업데이트
        
        ※ Orderbook 모델은 timestamp: int (ms 단위)를 기대함.
           업비트 WS orderbook의 timestamp 필드도 ms 정수로 옴.
           /1000 변환하면 소수점이 생겨 Pydantic v2 int 검증 실패.
        """
        st = self._get_state(market)
        units_raw = data.get("orderbook_units", [])
        units = []
        for u in units_raw:
            try:
                units.append(OrderbookUnit(
                    ask_price=float(u["ask_price"]),
                    bid_price=float(u["bid_price"]),
                    ask_size=float(u["ask_size"]),
                    bid_size=float(u["bid_size"]),
                ))
            except (KeyError, ValueError, TypeError):
                continue
        if units:
            # timestamp는 ms 정수 그대로 Orderbook 모델에 전달 (int 타입 요구)
            ts_ms = int(data.get("timestamp", int(time.time() * 1000)))
            ts_sec = ts_ms / 1000.0  # 내부 비교용
            total_ask = float(data.get("total_ask_size", sum(u.ask_size for u in units)))
            total_bid = float(data.get("total_bid_size", sum(u.bid_size for u in units)))
            st.orderbook = Orderbook(
                market=market,
                timestamp=ts_ms,       # ms 정수 — Orderbook 모델 타입과 일치
                orderbook_units=units,
                total_ask_size=total_ask,
                total_bid_size=total_bid,
            )
            st.last_orderbook_ts = ts_sec

    @staticmethod
    def _sum_trade_volume_between(
        trades: Deque[tuple[float, str, float]],
        start_ts: float,
        end_ts: float,
    ) -> float:
        total = 0.0
        for ts, _, vol in trades:
            if start_ts <= ts < end_ts:
                total += vol
        return total

    def _compute_rvi_ladder(
        self, market: str, st: MarketState, now: float
    ) -> tuple[int, Optional[float], Optional[float], bool, bool]:
        if not self.cfg.rvi_ladder_enabled:
            return 0, None, None, True, False
        current_minute_start = (
            st.intra_minute_start_ts if st.intra_minute_start_ts > 0 else float(int(now // 60) * 60)
        )
        prev_start = current_minute_start - 60.0
        prev_vol = self._sum_trade_volume_between(st.recent_trades, prev_start, current_minute_start)
        elapsed = max(0.0, now - current_minute_start)
        projected_current = None
        if elapsed >= self.cfg.rvi_ladder_min_elapsed_sec and elapsed > 0:
            projected_current = st.intra_minute_vol / max(elapsed / 60.0, 1e-6)
        prev_mult = None
        if projected_current is not None and prev_vol > 0:
            prev_mult = projected_current / prev_vol
        rs = self._rvi_ladder_state.get(market)
        if rs is None:
            if prev_mult is not None and prev_mult >= self.cfg.rvi_ladder_trigger_mult:
                self._rvi_ladder_state[market] = {
                    "anchor_prev_vol": prev_vol,
                    "trigger_minute_start": current_minute_start,
                }
                return 0, prev_mult, self.cfg.rvi_ladder_trigger_mult, True, True
            return -1, prev_mult, self.cfg.rvi_ladder_trigger_mult, False, False
        anchor = float(rs.get("anchor_prev_vol", 0.0))
        trigger_minute_start = float(rs.get("trigger_minute_start", current_minute_start))
        minute_idx = int((current_minute_start - trigger_minute_start) // 60.0)
        if minute_idx < 0:
            self._rvi_ladder_state.pop(market, None)
            return -1, prev_mult, self.cfg.rvi_ladder_trigger_mult, False, False
        if minute_idx == 0:
            req = self.cfg.rvi_ladder_trigger_mult
            ok = prev_mult is not None and prev_mult >= req
            if elapsed >= 58.0 and not ok:
                self._rvi_ladder_state.pop(market, None)
            return 0, prev_mult, req, ok, True
        steps = self.cfg.rvi_ladder_steps()
        if 1 <= minute_idx <= 5:
            req = steps[minute_idx - 1]
            minute_start = trigger_minute_start + (minute_idx * 60.0)
            if abs(current_minute_start - minute_start) < 1e-6:
                if elapsed < self.cfg.rvi_ladder_min_elapsed_sec or elapsed <= 0:
                    return minute_idx, None, req, False, True
                minute_vol = st.intra_minute_vol / max(elapsed / 60.0, 1e-6)
            else:
                minute_vol = self._sum_trade_volume_between(st.recent_trades, minute_start, minute_start + 60.0)
            stage_mult = (minute_vol / anchor) if anchor > 0 else None
            ok = stage_mult is not None and stage_mult >= req
            if elapsed >= 58.0 and not ok:
                self._rvi_ladder_state.pop(market, None)
            return minute_idx, stage_mult, req, ok, True
        self._rvi_ladder_state.pop(market, None)
        return 6, None, None, True, True

    # ── 풀백 감지 + 가상 진입 ─────────────────────────────────────────

    def tick(self, market: str) -> None:
        """
        Ticker 수신 시마다 호출.
        스파이크 감지 → 풀백 추적 → 가상 진입 판단
        """
        cfg = self.cfg
        st = self._get_state(market)
        now = time.time()

        # 최소 데이터 체크
        if len(st.price_ticks) < 5 or len(st.minute_volumes) < cfg.rvi_window + 1:
            return

        last_price = st.price_ticks[-1][1]
        if last_price <= 0:
            return

        # ── 피처 계산 ──
        current_vol = compute_recent_trade_volume(st.recent_trades, window_sec=60)
        if current_vol <= 0:
            current_vol = st.minute_volumes[-1] if st.minute_volumes else 0.0
        rvi = compute_rvi(current_vol, st.minute_volumes, cfg.rvi_window)
        pa = compute_pa(st.price_ticks, cfg.pa_window_sec)
        obp = compute_obp(st.orderbook, cfg.obp_best_depth, cfg.obp_best_weight) if st.orderbook else None
        best_share = compute_best_share(st.orderbook, cfg.obp_best_depth) if st.orderbook else None
        spread_pct = compute_spread_pct(st.orderbook) if st.orderbook else None
        trade_imb = compute_trade_imbalance(st.recent_trades, cfg.trade_window_sec)
        pct_change_60s = self._pct_change_60s(st)
        (
            rvi_ladder_stage,
            rvi_ladder_prev_mult,
            rvi_ladder_required_mult,
            rvi_ladder_pass,
            rvi_ladder_triggered,
        ) = self._compute_rvi_ladder(market, st, now)

        # ── 스파이크 감지 (spike_arm) ──
        armed = self._armed.get(market)
        if armed and now - armed.armed_ts > cfg.spike_arm_expire_sec:
            self._armed[market] = None
            armed = None

        if not armed:
            # 새로운 스파이크 감지 조건
            if (
                rvi is not None and rvi >= cfg.spike_arm_rvi_min
                and pct_change_60s is not None and pct_change_60s >= cfg.spike_arm_change_min_pct
                and trade_imb is not None and trade_imb >= cfg.spike_arm_trade_imbalance_min
            ):
                self._armed[market] = SpikeArmedState(armed_ts=now, arm_price=last_price)
                log.debug(f"[{market}] SPIKE ARMED rvi={rvi:.2f} pct={pct_change_60s*100:.2f}%")

        # ── 풀백 상태 머신 업데이트 ──
        pb = self._pullback.setdefault(market, PullbackPhase())
        self._update_pullback_phase(market, pb, st, last_price, rvi, now, armed)

        # ── 가상 진입 판단 ──
        if pb.phase == "READY_TO_ENTER":
            # 쿨다운 체크
            last_entry = self._last_entry_ts.get(market, 0)
            if now - last_entry < cfg.entry_cooldown_sec:
                return
            # 동시 포지션 수 제한
            active = sum(1 for p in self._positions if p.market == market)
            if active >= cfg.max_positions_per_market:
                return
            if len(self._positions) >= cfg.max_total_positions:
                return

            # 최소 진입 조건 체크 (EV 필터)
            if rvi is None or pa is None or trade_imb is None or pct_change_60s is None:
                return
            if rvi < cfg.entry_rvi_min:
                return
            if pct_change_60s < cfg.entry_pct_change_min:
                return
            if trade_imb < cfg.entry_imbalance_min or trade_imb > cfg.entry_imbalance_max:
                return
            if cfg.rvi_ladder_enabled and not rvi_ladder_triggered:
                return
            if cfg.rvi_ladder_enabled and not rvi_ladder_pass:
                return
            entry_min = cfg.pullback_entry_min_ratio
            entry_max = cfg.pullback_entry_max_ratio
            if not (entry_min <= pb.pullback_ratio <= entry_max):
                return

            # 가상 진입!
            entry_price = last_price
            tp = entry_price * (1 + cfg.tp_pct)
            sl = entry_price * (1 - cfg.sl_pct)
            timeout = now + cfg.max_hold_sec

            feat = self._build_features(
                market=market, st=st, pb=pb,
                rvi=rvi, pa=pa, obp=obp, best_share=best_share,
                spread_pct=spread_pct, trade_imb=trade_imb,
                pct_change_60s=pct_change_60s, entry_price=entry_price, now=now,
                rvi_ladder_stage=rvi_ladder_stage,
                rvi_ladder_prev_mult=rvi_ladder_prev_mult,
                rvi_ladder_required_mult=rvi_ladder_required_mult,
                rvi_ladder_pass=rvi_ladder_pass,
                rvi_ladder_triggered=rvi_ladder_triggered,
            )

            pos = ShadowPosition(
                market=market,
                entry_ts=now,
                entry_price=entry_price,
                tp_price=tp,
                sl_price=sl,
                timeout_ts=timeout,
                features=feat,
                peak_price=entry_price,
                trailing_sl_price=sl,
            )
            self._positions.append(pos)
            self._last_entry_ts[market] = now
            self._total_entries += 1
            log.info(
                f"[SHADOW_ENTRY] {market} price={entry_price:.0f} "
                f"tp={tp:.0f} sl={sl:.0f} "
                f"pb_ratio={pb.pullback_ratio:.3f} rvi={rvi:.2f} "
                f"total_entries={self._total_entries}"
            )

        # ── 멀티 시나리오 병렬 체크 (SC02~SC13) ──────────────────────────
        # SC01(스파이크+풀백)과 독립적으로 모든 시나리오를 매 틱 체크
        if last_price > 0 and rvi is not None:
            # Intra-minute RVI (분봉 내 조기 스파이크 감지용)
            _intra_raw, _intra_proj = compute_intra_minute_rvi(
                intra_minute_vol=st.intra_minute_vol,
                intra_minute_start_ts=st.intra_minute_start_ts,
                minute_volumes=st.minute_volumes,
                window=5,
                now_ts=now,
                min_elapsed_sec=5.0,
            )
            _mtf = self._mtf_cache.get(market, MultiTFCache())
            _hour_kst = int(datetime.now(tz=KST).hour)

            # ── 시장 국면 피처 계산 ──────────────────────────────────────
            # BTC 1시간 변동률 (KRW-BTC MTF 캐시에서)
            _btc_mtf = self._mtf_cache.get("KRW-BTC", MultiTFCache())
            _btc_pct_1h: float = _btc_mtf.pct_change_1h if _btc_mtf.has_data else 0.0

            # 전체 마켓 최근 상승 비율 (price_ticks 최소 2개 이상인 마켓 대상)
            _pct60_vals = []
            for _mkt, _mst in self._states.items():
                if len(_mst.price_ticks) >= 2:
                    _p0, _p1 = _mst.price_ticks[0][1], _mst.price_ticks[-1][1]
                    if _p0 > 0:
                        _pct60_vals.append(_p1 / _p0 - 1.0)
            _market_up_ratio: float = (
                sum(1 for p in _pct60_vals if p > 0) / len(_pct60_vals)
                if _pct60_vals else 0.5
            )

            # ── SC14 Pre-Spike 특화 피처 계산 ────────────────────────────
            # vol_accel_30s: 최근 10초 거래량 vs 20초 구간 거래량 비율 (가속도)
            # recent_trades = deque[(ts, side, vol), ...] 구조
            try:
                _vol_now_10s = compute_recent_trade_volume(st.recent_trades, window_sec=10)
                _vol_10to20s = max(0.0,
                    compute_recent_trade_volume(st.recent_trades, window_sec=20) - _vol_now_10s
                )
                _vol_accel_30s: float = (
                    (_vol_now_10s - _vol_10to20s) / max(_vol_10to20s, 1.0)
                    if _vol_10to20s > 0 else 0.0
                )
            except Exception:
                _vol_accel_30s = 0.0

            # rvi_tick_trend: 30초 전 기준 거래량으로 과거 RVI 근사 후 현재와 비교
            try:
                _target_ts = now - 30
                # recent_trades = [(ts, side, vol), ...] → vol은 index 2
                _old_vol_30s = sum(
                    float(t[2]) for t in st.recent_trades
                    if t[0] <= _target_ts and len(t) > 2
                )
                _avg_min_vol = (
                    sum(st.minute_volumes[-5:]) / max(len(st.minute_volumes[-5:]), 1)
                    if st.minute_volumes else 1.0
                )
                _rvi_prev_30s = _old_vol_30s / max(_avg_min_vol / 6.0, 1.0)
                _rvi_tick_trend: float = (rvi or 0.0) - _rvi_prev_30s
            except Exception:
                _rvi_tick_trend = 0.0

            quick_features: dict[str, Any] = {
                # 식별 정보
                "market": market,
                "entry_price": last_price,
                "entry_ts": now,
                "entry_trigger": "multi_scenario",
                "entry_hour_kst": _hour_kst,
                "scenario_id": "TBD",  # ScenarioEngine에서 sc.id로 덮어씀
                "zone": "SC",
                "input_state": "multi",
                # 실시간 피처 (trade_imbalance는 최대 36.0으로 캡 — 메인 에이전트와 동일)
                "rvi": rvi or 0.0,
                "pa": pa or 0.0,
                "obp": obp or 0.0,
                "best_share": best_share or 0.0,
                "spread_pct": spread_pct or 0.0,
                "trade_imbalance": min(trade_imb or 0.0, 36.0),
                "trade_imbalance_raw": trade_imb or 0.0,  # 원본값 보존
                "pct_change_60s": pct_change_60s or 0.0,
                "intra_rvi": _intra_raw or 0.0,
                "intra_rvi_projected": _intra_proj or 0.0,
                # MTF 피처
                "pct_change_1h": _mtf.pct_change_1h,
                "pct_change_4h": _mtf.pct_change_4h,
                "pct_change_24h": _mtf.pct_change_24h,
                "vol_ratio_1h": _mtf.vol_ratio_1h,
                "vol_ratio_4h": _mtf.vol_ratio_4h,
                "is_higher_high_5h": _mtf.is_higher_high_5h,
                "trend_slope_5h": _mtf.trend_slope_5h,
                "n_green_candles_5h": _mtf.n_green_candles_5h,
                "mtf_cache_age_sec": (now - _mtf.last_updated_ts)
                    if _mtf.last_updated_ts > 0 else 0.0,
                "has_mtf_data": _mtf.has_data,
                # SC01 전용 필드 (멀티 시나리오에서는 N/A → 0/빈값)
                "pullback_ratio": pb.pullback_ratio if pb else 0.0,
                "near_spike_age_sec": 0.0,
                "pre_skip_120s": 0,
                "pre_skip_rvi_low_120s": 0,
                "pre_skip_spread_high_120s": 0,
                "pre_skip_trade_imbalance_low_120s": 0,
                "pre_skip_pullback_imbalance_low_120s": 0,
                "confirm_rvi_required": 0,
                "minutes_since_last_entry_market": 0,
                "confirm_cond_breakout": 0,
                "confirm_cond_rvi": 0,
                "confirm_cond_obp": 0,
                "confirm_cond_pct": 0,
                "spike_high_price": pb.spike_high_price if pb else 0.0,
                "spike_base_price": pb.spike_base_price if pb else 0.0,
                "hour_sin": 0.0,
                "hour_cos": 0.0,
                "rvi_ladder_stage": rvi_ladder_stage or 0,
                "rvi_ladder_prev_mult": rvi_ladder_prev_mult or 0.0,
                "rvi_ladder_required_mult": rvi_ladder_required_mult or 0.0,
                "rvi_ladder_pass": 1 if rvi_ladder_pass else 0,
                "rvi_ladder_triggered": 1 if rvi_ladder_triggered else 0,
                # ── 시장 국면 피처 (신규) ──────────────────────────────
                "btc_pct_1h": _btc_pct_1h,
                "market_up_ratio": _market_up_ratio,
                # ── SC14 Pre-Spike 특화 피처 ───────────────────────────
                "vol_accel_30s": _vol_accel_30s,
                "rvi_tick_trend": _rvi_tick_trend,
            }
            self._scenario_engine.tick(market, quick_features, now)

    def check_positions(self) -> None:
        """열린 가상 포지션 결과 추적 (Ticker tick마다 호출)"""
        now = time.time()
        remaining = []
        for pos in self._positions:
            st = self._get_state(pos.market)
            if not st.price_ticks:
                remaining.append(pos)
                continue
            cur_price = st.price_ticks[-1][1]

            # trailing stop 업데이트
            if cur_price > pos.peak_price:
                pos.peak_price = cur_price
                if self.cfg.trailing_sl_enabled:
                    trail_sl = cur_price * (1 - self.cfg.trailing_sl_pct)
                    if trail_sl > pos.trailing_sl_price:
                        pos.trailing_sl_price = trail_sl

            effective_sl = max(pos.sl_price, pos.trailing_sl_price)

            # TP 도달
            if cur_price >= pos.tp_price:
                self._close_position(pos, exit_price=pos.tp_price, exit_reason="tp", now=now)
                continue
            # SL 도달
            if cur_price <= effective_sl:
                self._close_position(pos, exit_price=effective_sl, exit_reason="sl", now=now)
                continue
            # 타임아웃
            if now >= pos.timeout_ts:
                self._close_position(pos, exit_price=cur_price, exit_reason="timeout", now=now)
                continue

            remaining.append(pos)
        self._positions = remaining

        # 멀티 시나리오 포지션 체크 (SC02~SC13)
        self._scenario_engine.check_positions(now)

    def _close_position(self, pos: ShadowPosition, exit_price: float, exit_reason: str, now: float) -> None:
        """가상 포지션 청산 → 샘플 기록"""
        net_pct = (exit_price - pos.entry_price) / pos.entry_price
        # TP hit 여부가 아닌 실제 수익(net_pct > 0) 기준으로 label_win 산정
        # → TP 미달 타임아웃이어도 수익이면 win=1, 손실이면 win=0
        label_win = 1 if net_pct > 0 else 0
        hold_sec = now - pos.entry_ts

        sample = {
            **pos.features,
            # 결과 라벨
            "label_win": label_win,
            "label_net_pnl_krw": round(net_pct * self.cfg.virtual_position_krw, 4),
            "label_sum_exit_pnl_pct": net_pct * 100,
            # 청산 정보
            "exit_reason": exit_reason,
            "exit_price": exit_price,
            "hold_sec": hold_sec,
            "peak_price": pos.peak_price,
            # 메타
            "data_source": "shadow",
        }
        self._completed.append(sample)
        self._out_f.write(json.dumps(sample, ensure_ascii=False) + "\n")
        self._out_f.flush()
        self._total_completed += 1
        log.info(
            f"[SHADOW_EXIT] {pos.market} {exit_reason} "
            f"pnl={net_pct*100:.2f}% hold={hold_sec:.0f}s "
            f"win={label_win} total_done={self._total_completed}"
        )

    # ── 풀백 상태 머신 ────────────────────────────────────────────────

    def _update_pullback_phase(
        self,
        market: str,
        pb: PullbackPhase,
        st: MarketState,
        last_price: float,
        rvi: Optional[float],
        now: float,
        armed: SpikeArmedState | None,
    ) -> None:
        cfg = self.cfg

        if pb.phase == "IDLE":
            if armed and rvi is not None and rvi >= cfg.spike_arm_rvi_min:
                # 스파이크 확인 → ARMED
                pb.phase = "ARMED"
                pb.started_ts = now
                pb.spike_base_price = armed.arm_price
                pb.spike_high_price = last_price
                pb.ready_ts = 0.0
                log.debug(f"[{market}] pb IDLE→ARMED price={last_price:.0f}")

        elif pb.phase == "ARMED":
            # 스파이크 고점 추적
            if last_price > pb.spike_high_price:
                pb.spike_high_price = last_price

            leg = max(1e-9, pb.spike_high_price - pb.spike_base_price)
            spike_pct = leg / max(1e-9, pb.spike_base_price)

            if spike_pct < cfg.pullback_spike_min_pct:
                # 스파이크 크기 미달 → 초기화
                pb.phase = "IDLE"
                return

            pb.pullback_ratio = max(0.0, (pb.spike_high_price - last_price) / leg)

            # 풀백 조건 충족 → READY_TO_ENTER
            if cfg.pullback_min_ratio <= pb.pullback_ratio <= cfg.pullback_max_ratio:
                if pb.ready_ts == 0.0:
                    pb.ready_ts = now
                if now - pb.ready_ts >= cfg.pullback_ready_ttl_sec:
                    pb.phase = "READY_TO_ENTER"
                    log.debug(f"[{market}] pb ARMED→READY price={last_price:.0f} ratio={pb.pullback_ratio:.3f}")
            elif pb.pullback_ratio > cfg.pullback_max_ratio + 0.15:
                # 너무 많이 빠짐 → 리셋
                pb.phase = "IDLE"
                pb.ready_ts = 0.0
            else:
                pb.ready_ts = 0.0

            # 타임아웃
            if pb.started_ts > 0 and now - pb.started_ts > cfg.pullback_max_wait_sec:
                pb.phase = "IDLE"

        elif pb.phase == "READY_TO_ENTER":
            leg = max(1e-9, pb.spike_high_price - pb.spike_base_price)
            pb.pullback_ratio = max(0.0, (pb.spike_high_price - last_price) / leg)

            if pb.pullback_ratio > cfg.pullback_max_ratio + 0.15:
                pb.phase = "IDLE"
                pb.ready_ts = 0.0

    # ── 피처 빌더 ─────────────────────────────────────────────────────

    def _build_features(
        self,
        market: str,
        st: MarketState,
        pb: PullbackPhase,
        rvi: float,
        pa: float,
        obp: Optional[float],
        best_share: Optional[float],
        spread_pct: Optional[float],
        trade_imb: float,
        pct_change_60s: float,
        entry_price: float,
        now: float,
        rvi_ladder_stage: int,
        rvi_ladder_prev_mult: Optional[float],
        rvi_ladder_required_mult: Optional[float],
        rvi_ladder_pass: bool,
        rvi_ladder_triggered: bool,
    ) -> dict[str, Any]:
        """ml_entry_dataset.csv와 동일한 피처 포맷으로 기록"""
        kst_dt = datetime.fromtimestamp(now, tz=KST)
        hour = kst_dt.hour

        # 직전 120초 스킵 수 (추정: READY_TO_ENTER 도달까지 걸린 시간 기반)
        pre_skip_120s = max(0, int((now - pb.started_ts) / 10))

        # ── 멀티타임프레임 캐시 조회 ──
        mtf = self._mtf_cache.get(market, MultiTFCache())
        mtf_age_sec = now - mtf.last_updated_ts if mtf.last_updated_ts > 0 else 9999.0

        feat: dict[str, Any] = {
            # 메타
            "market": market,
            "entry_ts": now,
            "entry_trigger": "pullback",
            "entry_hour_kst": hour,
            "scenario_id": compute_entry_scenario(
                spread_pct=spread_pct,
                pct_change_60s=pct_change_60s,
                rvi=rvi,
                trade_imbalance=trade_imb,
                input_state="shadow",
                pullback_ratio=pb.pullback_ratio,
            ),
            "zone": "NONE",
            "input_state": "shadow",
            # 핵심 피처
            "rvi": rvi,
            "pa": pa if pa is not None else 0.0,
            "obp": obp if obp is not None else 0.0,
            "best_share": best_share if best_share is not None else 0.0,
            "spread_pct": spread_pct if spread_pct is not None else 0.0,
            "pct_change_60s": pct_change_60s,
            "trade_imbalance": trade_imb,
            "trade_imbalance_raw": trade_imb,
            "pullback_ratio": pb.pullback_ratio,
            "near_spike_age_sec": now - pb.started_ts,
            "pre_skip_120s": pre_skip_120s,
            "pre_skip_rvi_low_120s": 0,
            "pre_skip_spread_high_120s": 0,
            "pre_skip_trade_imbalance_low_120s": 0,
            "pre_skip_pullback_imbalance_low_120s": 0,
            "confirm_rvi_required": rvi,
            "minutes_since_last_entry_market": (now - self._last_entry_ts.get(market, 0)) / 60.0,
            "confirm_cond_breakout": 0,
            "confirm_cond_rvi": 1,
            "confirm_cond_obp": 1 if (obp is not None and obp >= self.cfg.obp_threshold) else 0,
            "confirm_cond_pct": 1 if pct_change_60s >= self.cfg.entry_pct_change_min else 0,
            "spike_high_price": pb.spike_high_price,
            "spike_base_price": pb.spike_base_price,
            "entry_price": entry_price,
            # 파생 피처
            "hour_sin": math.sin(hour / 24.0 * 2.0 * math.pi),
            "hour_cos": math.cos(hour / 24.0 * 2.0 * math.pi),
            "rvi_ladder_stage": rvi_ladder_stage,
            "rvi_ladder_prev_mult": rvi_ladder_prev_mult if rvi_ladder_prev_mult is not None else 0.0,
            "rvi_ladder_required_mult": (
                rvi_ladder_required_mult if rvi_ladder_required_mult is not None else 0.0
            ),
            "rvi_ladder_pass": 1 if rvi_ladder_pass else 0,
            "rvi_ladder_triggered": 1 if rvi_ladder_triggered else 0,
            # ── 멀티타임프레임 피처 (신규) ──────────────────────────────
            "pct_change_1h": mtf.pct_change_1h,
            "pct_change_4h": mtf.pct_change_4h,
            "pct_change_24h": mtf.pct_change_24h,
            "vol_ratio_1h": mtf.vol_ratio_1h,
            "vol_ratio_4h": mtf.vol_ratio_4h,
            "is_higher_high_5h": mtf.is_higher_high_5h,
            "trend_slope_5h": mtf.trend_slope_5h,
            "n_green_candles_5h": mtf.n_green_candles_5h,
            "mtf_cache_age_sec": mtf_age_sec,
            "has_mtf_data": mtf.has_data,
            # ── 시장 국면 피처 (신규) ──────────────────────────────────
            "btc_pct_1h": self._mtf_cache.get("KRW-BTC", MultiTFCache()).pct_change_1h,
            "market_up_ratio": (
                sum(1 for _st2 in self._states.values()
                    if len(_st2.price_ticks) >= 2
                    and _st2.price_ticks[-1][1] > _st2.price_ticks[0][1])
                / max(sum(1 for _st2 in self._states.values() if len(_st2.price_ticks) >= 2), 1)
            ),
        }
        # ── Intra-Minute RVI 피처 ─────────────────────────────────────
        # 현재 분봉 내 실시간 예측 RVI (스파이크 강도의 즉각적 지표)
        intra_rvi_raw, intra_rvi_projected = compute_intra_minute_rvi(
            intra_minute_vol=st.intra_minute_vol,
            intra_minute_start_ts=st.intra_minute_start_ts,
            minute_volumes=st.minute_volumes,
            window=5,  # RVI 기본 윈도우
            now_ts=now,
            min_elapsed_sec=5.0,
        )
        feat["intra_rvi"] = intra_rvi_raw if intra_rvi_raw is not None else 0.0
        feat["intra_rvi_projected"] = intra_rvi_projected if intra_rvi_projected is not None else 0.0
        return feat

    # ── 헬퍼 ─────────────────────────────────────────────────────────

    def _get_state(self, market: str) -> MarketState:
        if market not in self._states:
            self._states[market] = MarketState()
        return self._states[market]

    def _pct_change_60s(self, st: MarketState) -> Optional[float]:
        if len(st.price_ticks) < 2:
            return None
        now_ts, now_price = st.price_ticks[-1]
        target = now_ts - 60
        past = None
        for ts, price in reversed(st.price_ticks):
            if ts <= target:
                past = price
                break
        if past is None or past <= 0:
            return None
        return (now_price - past) / past

    async def refresh_minute_volumes(self, markets: list[str], session: "aiohttp.ClientSession") -> None:
        """
        REST API로 1분봉 거래량을 가져와 minute_volumes 갱신.
        market_data_service.py의 refresh_minute_volumes()와 동일한 방식.
        
        업비트 REST: GET /v1/candles/minutes/1?market=KRW-BTC&count=6
        응답 필드: candle_acc_trade_volume (해당 분봉의 누적 거래량)
        """
        for market in markets:
            try:
                url = f"{UPBIT_REST_BASE}/v1/candles/minutes/1"
                params = {"market": market, "count": str(self.cfg.rvi_window + 2)}
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status != 200:
                        continue
                    candles = await resp.json()
                    if not candles:
                        continue
                    st = self._get_state(market)
                    # 최신→과거 순으로 오므로 역순으로 append
                    for candle in reversed(candles):
                        vol = float(candle.get("candle_acc_trade_volume", 0) or 0)
                        if vol > 0:
                            st.minute_volumes.append(vol)
                await asyncio.sleep(0.05)  # rate limit 방지
            except Exception as e:
                log.debug(f"[minute_vol] {market} 조회 실패: {e}")

    async def refresh_multitf_cache(self, markets: list[str], session: "aiohttp.ClientSession") -> None:
        """
        멀티타임프레임 캐시 갱신 (5분 주기 권장).
        
        수집 피처:
          - 1h봉 5개: pct_change_1h, vol_ratio_1h, is_higher_high_5h,
                       trend_slope_5h, n_green_candles_5h
          - 4h봉 2개: pct_change_4h, vol_ratio_4h
          - 일봉 2개: pct_change_24h
        
        업비트 REST 응답 필드 (분봉):
          candle_date_time_kst, opening_price, high_price, low_price,
          trade_price (종가), candle_acc_trade_volume
        업비트 REST 응답 필드 (일봉):
          prev_closing_price, trade_price (당일 현재가)
        """
        now_ts = time.time()
        n_updated = 0

        for market in markets:
            cache = self._mtf_cache.setdefault(market, MultiTFCache())
            try:
                # ── 1. 1시간봉 5개 조회 ──────────────────────────────────
                url_1h = f"{UPBIT_REST_BASE}/v1/candles/minutes/60"
                params_1h = {"market": market, "count": "6"}  # 현재봉 포함 6개
                async with session.get(url_1h, params=params_1h,
                                       timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status != 200:
                        await asyncio.sleep(0.10)
                        continue
                    candles_1h = await resp.json()
                await asyncio.sleep(0.10)

                if len(candles_1h) < 2:
                    continue

                # 최신→과거 순으로 오므로 index 0이 가장 최근
                # 현재 진행 중인 봉(index 0)은 미완성이므로 제외
                completed_1h = candles_1h[1:]  # 인덱스 1~5 = 완성된 봉 5개 (최신→과거)

                closes_1h = [float(c.get("trade_price", 0)) for c in completed_1h]
                opens_1h = [float(c.get("opening_price", 0)) for c in completed_1h]
                highs_1h = [float(c.get("high_price", 0)) for c in completed_1h]
                vols_1h = [float(c.get("candle_acc_trade_volume", 0)) for c in completed_1h]

                # pct_change_1h: 가장 최근 완성된 1h봉의 시가→종가 변화율
                if opens_1h[0] > 0:
                    # 현재가와 가장 최근 1h봉 시가 비교 (현재 봉 포함)
                    cur_open_1h = float(candles_1h[0].get("opening_price", opens_1h[0]))
                    cur_price_ref = float(candles_1h[0].get("trade_price", closes_1h[0]))
                    cache.pct_change_1h = (cur_price_ref - cur_open_1h) / max(1e-9, cur_open_1h)
                else:
                    cache.pct_change_1h = 0.0

                # vol_ratio_1h: 현재 진행 중인 1h봉 거래량 / 완성된 5봉 평균
                cur_vol_1h = float(candles_1h[0].get("candle_acc_trade_volume", 0))
                avg_vol_1h = sum(vols_1h) / max(1, len(vols_1h))
                cache.vol_ratio_1h = cur_vol_1h / max(1e-9, avg_vol_1h)

                # is_higher_high_5h: 완성된 5봉 고점이 우상향인지 (최신→과거 역순이므로 reverse)
                highs_asc = list(reversed(highs_1h))  # 과거→최신 순
                cache.is_higher_high_5h = int(
                    len(highs_asc) >= 2 and all(
                        highs_asc[i] <= highs_asc[i + 1]
                        for i in range(len(highs_asc) - 1)
                    )
                )

                # trend_slope_5h: 완성된 5봉 종가 선형회귀 기울기 (정규화)
                closes_asc = list(reversed(closes_1h))  # 과거→최신
                if len(closes_asc) >= 2 and closes_asc[0] > 0:
                    n = len(closes_asc)
                    x_mean = (n - 1) / 2.0
                    y_mean = sum(closes_asc) / n
                    num = sum((i - x_mean) * (closes_asc[i] - y_mean) for i in range(n))
                    denom = sum((i - x_mean) ** 2 for i in range(n))
                    slope = num / max(1e-9, denom)
                    # 첫 종가로 정규화 → 단위 없는 상대 기울기
                    cache.trend_slope_5h = slope / max(1e-9, closes_asc[0])
                else:
                    cache.trend_slope_5h = 0.0

                # n_green_candles_5h: 완성된 5봉 중 양봉 수
                cache.n_green_candles_5h = sum(
                    1 for c, o in zip(closes_1h, opens_1h) if c > o
                )

                # ── 2. 4시간봉 2개 조회 ──────────────────────────────────
                url_4h = f"{UPBIT_REST_BASE}/v1/candles/minutes/240"
                params_4h = {"market": market, "count": "7"}  # 완성봉 5+현재봉 1
                async with session.get(url_4h, params=params_4h,
                                       timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        candles_4h = await resp.json()
                    else:
                        candles_4h = []
                await asyncio.sleep(0.10)

                if len(candles_4h) >= 2:
                    # 현재 진행 중인 4h봉 시가 vs 현재가
                    cur_open_4h = float(candles_4h[0].get("opening_price", 0))
                    cur_price_4h = float(candles_4h[0].get("trade_price", 0))
                    if cur_open_4h > 0:
                        cache.pct_change_4h = (cur_price_4h - cur_open_4h) / max(1e-9, cur_open_4h)
                    else:
                        cache.pct_change_4h = 0.0

                    # vol_ratio_4h
                    cur_vol_4h = float(candles_4h[0].get("candle_acc_trade_volume", 0))
                    vols_4h = [float(c.get("candle_acc_trade_volume", 0)) for c in candles_4h[1:]]
                    avg_vol_4h = sum(vols_4h) / max(1, len(vols_4h))
                    cache.vol_ratio_4h = cur_vol_4h / max(1e-9, avg_vol_4h)

                # ── 3. 일봉 2개 조회 → pct_change_24h ───────────────────
                url_day = f"{UPBIT_REST_BASE}/v1/candles/days"
                params_day = {"market": market, "count": "2"}
                async with session.get(url_day, params=params_day,
                                       timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        candles_day = await resp.json()
                    else:
                        candles_day = []
                await asyncio.sleep(0.10)

                if len(candles_day) >= 2:
                    # index 0 = 오늘 (진행 중), index 1 = 어제 (완성)
                    prev_close = float(candles_day[1].get("trade_price", 0)
                                       or candles_day[1].get("prev_closing_price", 0))
                    today_price = float(candles_day[0].get("trade_price", 0))
                    if prev_close > 0:
                        cache.pct_change_24h = (today_price - prev_close) / max(1e-9, prev_close)
                    else:
                        cache.pct_change_24h = 0.0

                cache.last_updated_ts = now_ts
                cache.has_data = 1
                n_updated += 1

            except Exception as e:
                log.debug(f"[mtf_cache] {market} 조회 실패: {e}")

        log.info(f"[mtf_cache] {n_updated}/{len(markets)}개 종목 멀티타임프레임 캐시 갱신 완료")

    def flush_csv(self) -> None:
        """완료된 샘플을 CSV로 저장"""
        if not self._completed:
            return
        out = self.cfg.output_csv
        is_new = not out.exists()

        # 기존 파일 헤더가 현재 스키마와 다르면 백업 후 새 파일로 다시 시작한다.
        if out.exists():
            try:
                with open(out, "r", newline="", encoding="utf-8") as f:
                    reader = csv.reader(f)
                    existing_header = next(reader, [])
                if existing_header != SHADOW_CSV_FIELDS:
                    backup = out.with_name(
                        f"{out.stem}.schema_mismatch_{datetime.now().strftime('%Y%m%d_%H%M%S')}{out.suffix}"
                    )
                    out.rename(backup)
                    log.warning(
                        "[FLUSH] 기존 CSV 헤더 불일치 감지 → 백업 후 재생성: %s",
                        backup,
                    )
                    is_new = True
            except Exception as e:
                log.warning(f"[FLUSH] 기존 CSV 헤더 점검 실패: {e}")

        normalized_rows = []
        for row in self._completed:
            normalized_rows.append({k: row.get(k) for k in SHADOW_CSV_FIELDS})

        with open(out, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=SHADOW_CSV_FIELDS,
                extrasaction="ignore",
            )
            if is_new:
                writer.writeheader()
            writer.writerows(normalized_rows)
        log.info(f"[FLUSH] {len(self._completed)} 샘플 → {out}")
        self._completed.clear()

    def stats(self) -> dict:
        # MTF 캐시 현황
        n_mtf_valid = sum(1 for c in self._mtf_cache.values() if c.has_data == 1)
        now = time.time()
        mtf_ages = [now - c.last_updated_ts for c in self._mtf_cache.values() if c.last_updated_ts > 0]
        avg_mtf_age = sum(mtf_ages) / max(1, len(mtf_ages)) if mtf_ages else 0.0
        return {
            "total_entries": self._total_entries,
            "total_completed": self._total_completed,
            "active_positions": len(self._positions),
            "sc_total_entries": self._scenario_engine._total_entries,
            "sc_total_completed": self._scenario_engine._total_completed,
            "sc_active_positions": self._scenario_engine.active_positions,
            "markets_tracked": len(self._states),
            "mtf_cache_markets": n_mtf_valid,
            "mtf_avg_age_sec": round(avg_mtf_age, 1),
        }

    def close(self) -> None:
        self._out_f.close()


# ── 설정 ─────────────────────────────────────────────────────────────

@dataclass
class ShadowConfig:
    # 출력 파일
    output_jsonl: Path = field(default_factory=lambda: ROOT / "upbit_agent_v6/logs/shadow_entry_dataset.jsonl")
    output_csv: Path = field(default_factory=lambda: ROOT / "upbit_agent_v6/logs/shadow_entry_dataset.csv")

    # 구독 종목 설정
    min_24h_krw: float = 3_000_000_000.0   # 24h 거래대금 최소 30억
    max_markets: int = 80                    # 최대 구독 종목 수
    market_refresh_interval: int = 3600     # 종목 목록 갱신 주기 (초)

    # 스파이크 감지 파라미터 (run_balanced.sh와 동일)
    spike_arm_rvi_min: float = 2.0
    spike_arm_change_min_pct: float = 0.012
    spike_arm_trade_imbalance_min: float = 1.2
    spike_arm_expire_sec: float = 180.0

    # 풀백 파라미터 (run_balanced.sh와 동일)
    pullback_spike_min_pct: float = 0.010
    pullback_min_ratio: float = 0.20
    pullback_max_ratio: float = 0.75
    pullback_ready_ttl_sec: float = 6.0
    pullback_max_wait_sec: float = 180.0
    pullback_entry_min_ratio: float = 0.12
    pullback_entry_max_ratio: float = 0.42

    # 진입 최소 조건 (EV 필터)
    entry_rvi_min: float = 2.0
    entry_pct_change_min: float = 0.0040
    entry_imbalance_min: float = 0.5
    entry_imbalance_max: float = 36.0
    obp_threshold: float = 0.7
    # RVI ladder (초기 10배 트리거 + 1~5분 유지)
    rvi_ladder_enabled: bool = True
    rvi_ladder_trigger_mult: float = 10.0
    rvi_ladder_step1_mult: float = 3.0
    rvi_ladder_step2_mult: float = 1.8
    rvi_ladder_step3_mult: float = 1.6
    rvi_ladder_step4_mult: float = 1.4
    rvi_ladder_step5_mult: float = 1.2
    rvi_ladder_min_elapsed_sec: float = 5.0

    # 피처 계산 파라미터
    rvi_window: int = 5
    pa_window_sec: int = 10
    obp_best_depth: int = 3
    obp_best_weight: float = 0.7
    trade_window_sec: int = 10

    # TP/SL 설정 (실거래 조건과 동일하게 맞춤 — 2026-03-23 기준)
    tp_pct: float = 0.012           # 실거래 TP=1.2%
    sl_pct: float = 0.015           # 실거래 SL=1.5%
    max_hold_sec: float = 1800.0    # 실거래 max_hold=30분

    # Partial take profit (실거래 동일)
    partial_take_enabled: bool = True
    partial_take_pct: float = 0.008     # 부분익절 0.8%
    partial_take_ratio: float = 0.30    # 30% 익절

    # Trailing stop
    trailing_sl_enabled: bool = True
    trailing_sl_pct: float = 0.005      # 실거래 trail_stop=0.5%
    trailing_start_pct: float = 0.008   # 실거래 trail_start=0.8%

    # 포지션 제한 (데이터 누적 최대화)
    max_positions_per_market: int = 3
    max_total_positions: int = 100
    entry_cooldown_sec: float = 120.0   # 같은 종목 2분 내 재진입 금지 (데이터 수집 속도↑)

    # 가상 포지션 투자금 (label_net_pnl_krw 환산 기준, 기본 50,000원)
    virtual_position_krw: float = 50_000.0

    # CSV flush 주기
    csv_flush_interval: int = 300

    # 멀티타임프레임 캐시 갱신 주기 (초)
    multitf_refresh_interval: float = 300.0   # 5분마다 갱신

    def rvi_ladder_steps(self) -> list[float]:
        return [
            self.rvi_ladder_step1_mult,
            self.rvi_ladder_step2_mult,
            self.rvi_ladder_step3_mult,
            self.rvi_ladder_step4_mult,
            self.rvi_ladder_step5_mult,
        ]


# ── 마켓 목록 조회 ────────────────────────────────────────────────────

async def _fetch_top_markets(cfg: ShadowConfig) -> list[str]:
    """24h 거래대금 상위 종목 조회 (KRW 마켓)"""
    import urllib.request, urllib.parse
    try:
        url = f"{UPBIT_REST_BASE}/v1/market/all?isDetails=false"
        with urllib.request.urlopen(url, timeout=10) as r:
            all_markets = json.loads(r.read())
        krw_markets = [m["market"] for m in all_markets if m["market"].startswith("KRW-")]

        # 24h ticker 조회 (배치)
        all_tickers = []
        batch = 50
        for i in range(0, len(krw_markets), batch):
            codes = ",".join(krw_markets[i:i+batch])
            url2 = f"{UPBIT_REST_BASE}/v1/ticker?markets={codes}"
            with urllib.request.urlopen(url2, timeout=10) as r:
                all_tickers.extend(json.loads(r.read()))
            await asyncio.sleep(0.1)

        # 거래대금 필터링 + 정렬
        valid = [
            t for t in all_tickers
            if float(t.get("acc_trade_price_24h", 0)) >= cfg.min_24h_krw
        ]
        valid.sort(key=lambda t: float(t.get("acc_trade_price_24h", 0)), reverse=True)
        markets = [t["market"] for t in valid[:cfg.max_markets]]
        log.info(f"[마켓] {len(markets)}개 구독 예정 (24h 거래대금 ≥ {cfg.min_24h_krw/1e9:.0f}억)")
        return markets
    except Exception as e:
        log.error(f"마켓 목록 조회 실패: {e}")
        return []


# ── WebSocket 메인 루프 ────────────────────────────────────────────────

async def _ws_loop(trader: ShadowTrader, markets: list[str]) -> None:
    """WebSocket 연결 및 메시지 처리 루프"""
    subscribe_payload = [
        {"ticket": "shadow-trader"},
        {"type": "ticker", "codes": markets},
        {"type": "orderbook", "codes": markets},
        {"type": "trade", "codes": markets, "is_only_realtime": True},
    ]

    last_flush = time.time()
    last_stats = time.time()

    while True:
        try:
            async with websockets.connect(
                UPBIT_WS_URL, ping_interval=20, ping_timeout=10, max_size=2**22
            ) as ws:
                await ws.send(json.dumps(subscribe_payload))
                log.info(f"[WS] 연결됨: {len(markets)}개 종목 구독")

                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except asyncio.TimeoutError:
                        continue

                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    dtype = data.get("type", "")
                    market = data.get("code", "")
                    if not market:
                        continue

                    if dtype == "ticker":
                        trader.on_ticker(market, data)
                        trader.tick(market)          # 풀백 감지
                        trader.check_positions()     # 포지션 결과 추적
                    elif dtype == "trade":
                        trader.on_trade(market, data)
                    elif dtype == "orderbook":
                        trader.on_orderbook(market, data)

                    # 주기적 flush
                    now = time.time()
                    if now - last_flush > trader.cfg.csv_flush_interval:
                        trader.flush_csv()
                        last_flush = now
                    if now - last_stats > 300:
                        s = trader.stats()
                        active_sc = sum(
                            1 for sc in trader._scenario_engine.scenarios
                            if sc.status == "active"
                        )
                        log.info(
                            f"[통계] SC01 entries={s['total_entries']} "
                            f"completed={s['total_completed']} "
                            f"active={s['active_positions']} | "
                            f"SC02+ entries={s['sc_total_entries']} "
                            f"completed={s['sc_total_completed']} "
                            f"active={s['sc_active_positions']} "
                            f"scenarios={active_sc} | "
                            f"markets={s['markets_tracked']} "
                            f"mtf_cached={s['mtf_cache_markets']} "
                            f"mtf_age={s['mtf_avg_age_sec']}s"
                        )
                        # 시나리오별 승률·손익 상세 로그 (5분마다)
                        trader._scenario_engine.log_stats()
                        last_stats = now

                    # ── 30분마다 ScenarioAutoTuner 실행 ──────────────────
                    engine = trader._scenario_engine
                    if now - engine._last_tune_ts > 1800:
                        log.info("[TUNER] 30분 주기 자동 튜닝 트리거")
                        engine.run_autotuner()

        except websockets.exceptions.ConnectionClosed as e:
            log.warning(f"[WS] 연결 끊김: {e} → 3초 후 재연결")
            await asyncio.sleep(3)
        except Exception as e:
            log.error(f"[WS] 오류: {e} → 5초 후 재연결")
            await asyncio.sleep(5)


async def _minute_vol_refresh_loop(
    trader: ShadowTrader,
    get_markets_fn: Any,
    interval_sec: float = 60.0,
) -> None:
    """
    60초마다 REST API로 1분봉 거래량을 갱신하는 루프.
    market_data_service.refresh_minute_volumes()와 동일한 역할.
    """
    import aiohttp as _aiohttp
    async with _aiohttp.ClientSession() as session:
        while True:
            markets = get_markets_fn()
            if markets:
                log.debug(f"[minute_vol] {len(markets)}개 종목 분봉 갱신 중...")
                await trader.refresh_minute_volumes(markets, session)
            await asyncio.sleep(interval_sec)


async def _multitf_refresh_loop(
    trader: ShadowTrader,
    get_markets_fn: Any,
    interval_sec: float = 300.0,
) -> None:
    """
    5분마다 REST API로 멀티타임프레임 캐시를 갱신하는 루프.
    
    수집 피처:
      - 1h봉 → pct_change_1h, vol_ratio_1h, is_higher_high_5h,
                trend_slope_5h, n_green_candles_5h
      - 4h봉 → pct_change_4h, vol_ratio_4h
      - 일봉  → pct_change_24h
    
    API 부하:
      - 80개 종목 × 3 타임프레임 = 240 호출
      - 호출 간 sleep 0.05초 → 약 12초 소요
      - 5분 주기이므로 여유 있음
    """
    import aiohttp as _aiohttp
    # 첫 실행은 바로 하지 않고 30초 후 (1분봉 갱신 후 가격 데이터가 안정화된 다음)
    await asyncio.sleep(30.0)
    while True:
        try:
            async with _aiohttp.ClientSession(
                timeout=_aiohttp.ClientTimeout(total=60)
            ) as session:
                while True:
                    markets = get_markets_fn()
                    if markets:
                        log.info(f"[mtf_cache] {len(markets)}개 종목 멀티타임프레임 캐시 갱신 시작...")
                        await trader.refresh_multitf_cache(markets, session)
                    else:
                        log.warning("[mtf_cache] 종목 목록 없음, 60초 후 재시도")
                    await asyncio.sleep(interval_sec)
        except Exception as e:
            log.error(f"[mtf_cache] 루프 오류, 30초 후 재시작: {e}")
            await asyncio.sleep(30.0)


async def _main_loop(cfg: ShadowConfig) -> None:
    """메인 루프: 종목 목록 갱신 + WebSocket + 분봉 갱신"""
    trader = ShadowTrader(cfg)
    current_markets: list[str] = []

    def get_markets() -> list[str]:
        return current_markets

    try:
        # 분봉 갱신 태스크 (백그라운드 상시 실행)
        vol_task = asyncio.create_task(
            _minute_vol_refresh_loop(trader, get_markets, interval_sec=60.0)
        )
        # 멀티타임프레임 캐시 갱신 태스크 (백그라운드 상시 실행, 5분 주기)
        mtf_task = asyncio.create_task(
            _multitf_refresh_loop(trader, get_markets, interval_sec=cfg.multitf_refresh_interval)
        )

        while True:
            markets = await _fetch_top_markets(cfg)
            if not markets:
                log.warning("종목 목록 비어있음 → 60초 후 재시도")
                await asyncio.sleep(60)
                continue

            current_markets = markets

            # 초기 분봉 데이터 즉시 한 번 로드 (RVI 계산 가능하게)
            log.info(f"[minute_vol] 초기 분봉 데이터 로딩 ({len(markets)}개)...")
            import aiohttp as _aiohttp
            async with _aiohttp.ClientSession() as session:
                await trader.refresh_minute_volumes(markets, session)
            log.info("[minute_vol] 초기 분봉 데이터 로딩 완료")

            # 종목 목록이 갱신될 때마다 WS 재연결
            ws_task = asyncio.create_task(_ws_loop(trader, markets))
            # market_refresh_interval 후 종목 목록 재조회
            await asyncio.sleep(cfg.market_refresh_interval)
            ws_task.cancel()
            try:
                await ws_task
            except asyncio.CancelledError:
                pass
            log.info("[종목 갱신] WebSocket 재연결")
    finally:
        vol_task.cancel()
        mtf_task.cancel()
        trader.flush_csv()
        trader.close()


# ── CLI ───────────────────────────────────────────────────────────────

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    p = argparse.ArgumentParser(description="Shadow Trader - 실시간 가상매매 데이터 수집")
    p.add_argument("--min-24h-krw", type=float, default=3_000_000_000)
    p.add_argument("--max-markets", type=int, default=80)
    p.add_argument("--tp-pct", type=float, default=0.012)       # 실거래 TP=1.2%
    p.add_argument("--sl-pct", type=float, default=0.015)       # 실거래 SL=1.5%
    p.add_argument("--max-hold-sec", type=float, default=1800)  # 실거래 max_hold=30분
    p.add_argument("--entry-cooldown-sec", type=float, default=120)  # 2분 재진입 금지
    p.add_argument("--max-total-positions", type=int, default=100)   # 데이터 수집 최대화
    p.add_argument("--virtual-position-krw", type=float, default=50_000,
                   help="가상 포지션 투자금(원) - label_net_pnl_krw 환산 기준")
    p.add_argument("--pullback-min-ratio", type=float, default=0.20)
    p.add_argument("--pullback-max-ratio", type=float, default=0.75)
    p.add_argument("--pullback-entry-min-ratio", type=float, default=0.12)
    p.add_argument("--pullback-entry-max-ratio", type=float, default=0.42)
    p.add_argument("--pullback-spike-min-pct", type=float, default=0.010)
    p.add_argument("--pullback-ready-ttl-sec", type=float, default=6.0)
    p.add_argument("--entry-rvi-min", type=float, default=1.5,
                   help="진입 최소 RVI (shadow는 1.5 권장, 실거래와 달리 완화 가능)")
    p.add_argument("--entry-pct-change-min", type=float, default=0.0040)
    p.add_argument("--entry-imbalance-max", type=float, default=36.0)
    p.add_argument("--spike-arm-rvi-min", type=float, default=2.0,
                   help="스파이크 감지 최소 RVI (낮을수록 더 많은 스파이크 감지)")
    p.add_argument("--spike-arm-change-min-pct", type=float, default=0.012,
                   help="스파이크 감지 최소 변화율")
    p.add_argument("--rvi-ladder", action="store_true")
    p.add_argument("--no-rvi-ladder", action="store_true")
    p.add_argument("--rvi-ladder-trigger-mult", type=float, default=10.0)
    p.add_argument("--rvi-ladder-step1-mult", type=float, default=3.0)
    p.add_argument("--rvi-ladder-step2-mult", type=float, default=1.8)
    p.add_argument("--rvi-ladder-step3-mult", type=float, default=1.6)
    p.add_argument("--rvi-ladder-step4-mult", type=float, default=1.4)
    p.add_argument("--rvi-ladder-step5-mult", type=float, default=1.2)
    p.add_argument("--rvi-ladder-min-elapsed-sec", type=float, default=5.0)
    p.add_argument("--market-refresh-interval", type=int, default=3600)
    p.add_argument("--csv-flush-interval", type=int, default=300)
    p.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "upbit_agent_v6/logs",
    )
    args = p.parse_args()

    cfg = ShadowConfig(
        output_jsonl=args.output_dir / "shadow_entry_dataset.jsonl",
        output_csv=args.output_dir / "shadow_entry_dataset.csv",
        min_24h_krw=args.min_24h_krw,
        max_markets=args.max_markets,
        tp_pct=args.tp_pct,
        sl_pct=args.sl_pct,
        max_hold_sec=args.max_hold_sec,
        entry_cooldown_sec=args.entry_cooldown_sec,
        max_total_positions=args.max_total_positions,
        pullback_min_ratio=args.pullback_min_ratio,
        pullback_max_ratio=args.pullback_max_ratio,
        pullback_entry_min_ratio=args.pullback_entry_min_ratio,
        pullback_entry_max_ratio=args.pullback_entry_max_ratio,
        pullback_spike_min_pct=args.pullback_spike_min_pct,
        pullback_ready_ttl_sec=args.pullback_ready_ttl_sec,
        spike_arm_rvi_min=args.spike_arm_rvi_min,
        spike_arm_change_min_pct=args.spike_arm_change_min_pct,
        entry_rvi_min=args.entry_rvi_min,
        entry_pct_change_min=args.entry_pct_change_min,
        entry_imbalance_max=args.entry_imbalance_max,
        rvi_ladder_enabled=(False if args.no_rvi_ladder else True if args.rvi_ladder else True),
        rvi_ladder_trigger_mult=args.rvi_ladder_trigger_mult,
        rvi_ladder_step1_mult=args.rvi_ladder_step1_mult,
        rvi_ladder_step2_mult=args.rvi_ladder_step2_mult,
        rvi_ladder_step3_mult=args.rvi_ladder_step3_mult,
        rvi_ladder_step4_mult=args.rvi_ladder_step4_mult,
        rvi_ladder_step5_mult=args.rvi_ladder_step5_mult,
        rvi_ladder_min_elapsed_sec=args.rvi_ladder_min_elapsed_sec,
        market_refresh_interval=args.market_refresh_interval,
        csv_flush_interval=args.csv_flush_interval,
        virtual_position_krw=args.virtual_position_krw,
    )

    log.info("=" * 60)
    log.info("Shadow Trader 시작")
    log.info(f"  구독 종목: 최대 {cfg.max_markets}개 (24h ≥ {cfg.min_24h_krw/1e9:.0f}억)")
    log.info(f"  TP={cfg.tp_pct*100:.1f}%  SL={cfg.sl_pct*100:.1f}%  hold={cfg.max_hold_sec/60:.0f}분")
    log.info(f"  pullback_ratio: [{cfg.pullback_entry_min_ratio:.2f}, {cfg.pullback_entry_max_ratio:.2f}]")
    log.info(f"  출력: {cfg.output_csv}")
    log.info("=" * 60)

    asyncio.run(_main_loop(cfg))


if __name__ == "__main__":
    main()
