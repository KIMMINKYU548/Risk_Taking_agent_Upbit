from __future__ import annotations

import os
from typing import Sequence

from dotenv import load_dotenv
from pydantic import BaseModel, Field


class Settings(BaseModel):
    access_key: str = Field(default="", description="UPBIT_ACCESS_KEY")
    secret_key: str = Field(default="", description="UPBIT_SECRET_KEY")

    rest_url: str = "https://api.upbit.com"
    ws_public_url: str = "wss://api.upbit.com/websocket/v1"

    max_rps: int = 8
    token_bucket_capacity: int = 8
    rest_timeout_sec: float = 10.0
    max_retries: int = 2
    retry_backoff_sec: float = 0.25

    reconnect_backoff_sec: float = 1.0
    ws_stale_timeout_sec: float = 3.0
    order_timeout_sec: float = 1.0
    data_gap_sec: float = 30.0
    data_gap_reconnect_ratio: float = 0.6
    partial_stale_reconnect_ratio: float = 0.9
    data_reconnect_cooldown_sec: float = 8.0
    force_resubscribe_sec: float = 10.0
    top_rank_stale_resubscribe_n: int = 5
    top_rank_stale_resubscribe_cooldown_sec: float = 2.0
    top_rank_data_gap_n: int = 5
    top_rank_data_gap_sec_mult: float = 1.35

    dynamic_market_limit: int = 100
    min_krw_volume_24h: float = 1_000_000_000.0

    # [2026-04-17] 시동 시 과거 분봉 백필 확장
    #   - pullback_swing_lookback_sec=10800(3h) 워밍업 제거
    #   - 시작/신규 마켓 추가 시 최근 185분봉을 가져와 price_ticks 즉시 채움
    backfill_lookback_minutes: int = 185        # 3시간 + 5분 버퍼
    backfill_concurrency: int = 8               # 업비트 10req/s rate limit 안전 마진
    backfill_ticks_per_minute: int = 3          # 분봉당 (high, close, low) 3포인트 주입

    rvi_window_minutes: int = 5
    rvi_threshold: float = 3.5
    pa_window_sec: int = 10
    pa_min: float = -3e-4
    obp_best_depth: int = 3
    obp_best_weight: float = 0.7
    obp_threshold: float = 0.7
    obp_best_share_min: float = 0.035
    max_spread_pct: float = 0.006
    trade_window_sec: int = 10
    trade_imbalance_threshold: float = 1.0
    trade_imbalance_cap: float = 20.0

    zone1_min_pct: float = 0.01
    zone1_max_pct: float = 0.06
    zone2_min_pct: float = 0.03
    zone2_max_pct: float = 0.15
    zone3_block_pct: float = 0.35

    spike_arm_enabled: bool = True
    spike_arm_rvi_min: float = 2.0
    spike_arm_change_min_pct: float = 0.012
    spike_arm_trade_imbalance_min: float = 1.2
    spike_arm_expire_sec: float = 180.0
    # Intra-Minute RVI: 현재 분봉 경계 기준 실시간 예측 RVI로 조기 ARM/CONFIRM
    spike_arm_intra_rvi_enabled: bool = True
    spike_arm_intra_rvi_min: float = 8.0          # projected RVI ≥ 이 값이면 즉시 ARM
    spike_arm_intra_rvi_elapsed_min_sec: float = 5.0  # 최소 경과 시간 (잡음 방지)
    spike_confirm_intra_rvi_min: float = 15.0     # projected RVI ≥ 이 값이면 confirm 가속
    # RVI ladder: 전 1분 대비 급증(초기) + 1~5분 지속 모니터링
    rvi_ladder_enabled: bool = True
    rvi_ladder_trigger_mult: float = 10.0
    rvi_ladder_step1_mult: float = 3.0
    rvi_ladder_step2_mult: float = 1.8
    rvi_ladder_step3_mult: float = 1.6
    rvi_ladder_step4_mult: float = 1.4
    rvi_ladder_step5_mult: float = 1.2
    rvi_ladder_min_elapsed_sec: float = 5.0
    spike_confirm_breakout_lookback_sec: float = 40.0
    spike_confirm_breakout_buffer_pct: float = 0.001
    spike_confirm_rvi_min: float = 6.5
    spike_confirm_rvi_max: float = 40.0
    spike_confirm_rvi_dynamic_enabled: bool = True
    spike_confirm_rvi_dynamic_low_vol_pct: float = 0.006
    spike_confirm_rvi_dynamic_high_vol_pct: float = 0.025
    spike_confirm_rvi_dynamic_low_mult: float = 1.25
    spike_confirm_rvi_dynamic_high_mult: float = 0.9
    spike_confirm_obp_min: float = 0.65
    spike_confirm_pa_min: float = 0.0
    spike_confirm_trade_imbalance_min: float = 0.8
    spike_confirm_pct_change_60s_min: float = 0.015
    spike_confirm_pct_change_60s_max: float = 0.12
    spike_confirm_max_chase_pct: float = 0.004
    spike_confirm_buy_share_min: float = 0.55
    spike_confirm_buy_share_max: float = 0.97
    spike_confirm_hold_ticks: int = 3
    spike_confirm_trace_top_n: int = 3
    fast_lane_enabled: bool = True
    fast_lane_top_n: int = 3
    fast_lane_rvi_mult: float = 0.85
    fast_lane_obp_mult: float = 0.85
    fast_lane_imbalance_mult: float = 0.75
    fast_lane_pct_change_min: float = 0.012
    fast_lane_max_spread_pct: float = 0.007
    stale_trade_fallback_enabled: bool = True
    spike_confirm_stale_trade_grace_ticks: int = 2
    stale_confirm_relax_enabled: bool = True
    stale_confirm_relax_top_n: int = 5
    stale_confirm_relax_rvi_mult: float = 0.9
    stale_confirm_relax_obp_mult: float = 0.9
    stale_confirm_relax_pct_mult: float = 0.85
    breakout_block_on_stale_trade: bool = True
    breakout_score_gate_enabled: bool = True
    breakout_score_min: float = 3.2
    # ARM 발생 후 이 초를 초과하면 이미 상승 완료로 판단해 breakout 진입 차단 (0이면 비활성)
    breakout_max_arm_age_sec: float = 0.0
    loss_cooldown_enabled: bool = True
    loss_cooldown_loss_streak: int = 2
    loss_cooldown_sec: float = 1800.0
    loss_cooldown_max_win_reset: float = 0.002
    ai_gate_enabled: bool = False
    ai_gate_shadow_only: bool = True
    ai_gate_model_path: str = "upbit_agent_v6/logs/ml_entry_model.pkl"
    ai_gate_threshold: float = 0.5
    ai_gate_allowed_triggers: str = "breakout,pullback"
    segment_model_gate_enabled: bool = False
    segment_model_gate_shadow_only: bool = True
    segment_model_path: str = "upbit_agent_v6/logs/segment_model.pkl"
    segment_model_threshold: float = 0.55
    segment_model_allowed_triggers: str = "pullback"
    segment_model_gate_mode: str = "shadow"  # shadow | soft | hard
    segment_model_soft_block_threshold: float = 0.30
    segment_model_size_low_threshold: float = 0.42
    segment_model_size_mid_threshold: float = 0.55
    segment_model_size_low_mult: float = 0.45
    segment_model_size_mid_mult: float = 0.75
    segment_model_rollback_enabled: bool = True
    segment_model_rollback_window_sec: float = 21600.0
    segment_model_rollback_min_sells: int = 8
    segment_model_rollback_net_pnl_pct_min: float = -0.03
    segment_model_rollback_stop_loss_ratio_min: float = 0.75
    segment_model_rollback_max_drawdown_pct: float = 0.08
    segment_insights_enabled: bool = False
    segment_insights_path: str = "upbit_agent_v6/logs/segment_feature_insights.json"
    segment_insights_max_boost: float = 8.0

    strategy_mode: str = "breakout"
    pullback_shadow_enabled: bool = True
    pullback_spike_min_pct: float = 0.02
    pullback_min_ratio: float = 0.30
    pullback_max_ratio: float = 0.55
    pullback_entry_min_ratio: float = 0.0
    pullback_entry_max_ratio: float = 0.0
    # [2026-04-17] SWING 전용 entry_max_ratio:
    #   SWING 경로는 ratio = (high - last) / estimated_leg 구조상 바닥 진입 시 1.0에서 시작.
    #   반등 후 ratio 가 감소하므로 일반 max_ratio=0.55 로 차단하면 영구 미진입됨.
    #   1.5 = 바닥 대비 50% 추가 낙폭까지만 허용 (절반 빠진 케이스도 catch).
    pullback_swing_entry_max_ratio: float = 1.5
    pullback_max_spread_pct: float = 0.008
    pullback_trade_imbalance_max: float = 0.0
    pullback_confirm_cvd10_min: float = 0.0
    pullback_confirm_cvd_slope_min: float = 0.0
    pullback_confirm_cvd_slope_max: float = 0.0  # 0이면 비활성. 이 값 초과 시 과열 진입 거부
    # MTF 바닥 감지: N초 내 RVI 최솟값 대비 현재 RVI 회복 배율 (1.5 = 50% 회복)
    # PULLBACK_WAIT → READY_TO_ENTER에서 CVD 조건 OR로 사용
    pullback_rvi_recovery_min_ratio: float = 1.5
    pullback_rvi_recovery_lookback_sec: float = 300.0
    # 거래량 비율 기반 RVI 대체 조건: 과거 window_sec 평균 대비 현재 RVI 배율이 이 값 이상이면
    # CVD 조건 없이 pullback 진입 허용 (RVI 절댓값 기준 대신 상대적 거래량 폭발 감지)
    vol_ratio_rvi_min: float = 3.0       # 기본 3배 (과거 평균 RVI 대비)
    vol_ratio_rvi_window_sec: float = 60.0  # 비교 기준 window (초)
    # Swing High 기반 눌림목 감지: 1분봉 스파이크 없이도 최근 N분 고점 대비 K% 이상 하락했으면
    # PULLBACK_WAIT로 직진입 (서서히 형성된 눌림목 인식용)
    pullback_swing_arm_enabled: bool = False
    pullback_swing_lookback_sec: float = 600.0   # 최근 고점 탐색 윈도우 (run_balanced: 1800s=30분)
    pullback_swing_min_drop_pct: float = 0.015   # 고점 대비 최소 1.5% 하락
    pullback_swing_cooldown_sec: float = 120.0   # swing 실패(TTL 만료) 후 재감지 억제 시간 (기본 2분)
    # [P2] 가격 구간별 swing min_drop 티어: 저가 종목일수록 더 깊은 낙폭 요구
    pullback_swing_price_tier_low: float = 300.0          # 이 가격 미만 = 저가 티어
    pullback_swing_price_tier_mid: float = 1000.0         # 이 가격 미만 = 중가 티어
    pullback_swing_min_drop_tier_low: float = 0.035       # 저가 티어 최소 낙폭 (3.5%, 0 = 비활성)
    pullback_swing_min_drop_tier_mid: float = 0.025       # 중가 티어 최소 낙폭 (2.5%, 0 = 비활성)
    # [P3] 스파이크 비례 최소 되돌림 비율: 스파이크가 클수록 더 깊은 눌림 요구 (0 = 비활성)
    pullback_swing_spike_depth_ratio: float = 0.0
    # [P5] 분봉 누적 눌림목 검증: 1-2분봉 급락 오인 진입 차단
    pullback_swing_min_age_sec: float = 0.0               # 고점 이후 최소 경과 시간 (0 = 비활성)
    pullback_swing_min_decline_steps: int = 0             # 최소 하락 분봉 단계 수 (0 = 비활성)
    # [2026-04-14] SWING ARM 전용 RVI 하한: 스파이크 없는 점진적 눌림목 감지 시
    #   rvi_threshold(0.95) 대신 이 값 사용 (0 = rvi_threshold 공용)
    pullback_swing_rvi_min: float = 0.0
    # [2026-04-14] SWING 진입 전용 최대 대기 시간: CLASSIC(pullback_max_wait_sec)보다 길게 허용
    #   (0 = pullback_max_wait_sec 공용)
    pullback_swing_max_wait_sec: float = 0.0
    # 가격 바닥 반등(Ah-ha point) 감지: PULLBACK_WAIT → READY_TO_ENTER 전환 조건
    # 최근 lookback_sec 내 최저가 대비 현재가가 min_recovery_pct 이상 상승했으면 반등 확인
    pullback_price_bottom_enabled: bool = False
    pullback_price_bottom_lookback_sec: float = 60.0
    pullback_price_bottom_min_recovery_pct: float = 0.012
    # [P4] AH-HA recovery 가격 티어: 저가 종목은 1틱 노이즈 방어를 위해 더 큰 반등 요구 (0 = 비활성)
    # [2026-04-14] LOW 1.2%→3.0%, MID 0.8%→2.0%: 노이즈 반등 발동 차단 (SWING+AH-HA 7건 전패 원인)
    pullback_price_bottom_recovery_tier_low: float = 0.030   # 저가 티어 최소 반등 (3.0%)
    pullback_price_bottom_recovery_tier_mid: float = 0.020   # 중가 티어 최소 반등 (2.0%)
    # CVD slope 음→양 반전 감지: 바닥 확인 보조 신호 (price_bottom_ok와 함께 사용)
    pullback_cvd_slope_reversal_enabled: bool = False
    pullback_cvd_slope_reversal_window_sec: float = 60.0
    pullback_entry_pa_min: float = 0.0002
    pullback_entry_pct_change_60s_min: float = 0.01
    pullback_entry_pct_change_60s_max: float = 0.0  # 0이면 비활성. 진입 직전 60s 상승률 상한 (이 값 이상이면 pullback 진입 거부)
    pullback_entry_pct_change_60s_floor: float = 0.0  # 0이면 비활성. 음수로 설정 시 급락 중 진입 차단 (e.g., -0.015 = -1.5% 이하 급락 차단)
    pullback_confirm_cvd10_mid_min: float = 0.0  # 0이면 비활성. 음수로 설정 시 mid 티어 CVD10 극단 음수 차단 (e.g., -10000)
    pullback_momentum_quality_min: float = 0.0  # 0=비활성. slope 이 값 이상 OR cvd10>bypass 이어야 진입 허용 (e.g., 300)
    pullback_momentum_cvd10_bypass: float = 0.0  # 0=비활성. cvd10이 이 값 이상이면 slope 조건 면제 (e.g., 50000)
    pullback_cvd10_deep_slope_exempt_min: float = 0.0  # 0=비활성. deep 티어 cvd10<0 차단 시 slope≥이 값이면 면제 (e.g., 5000)
    # spike_high 대비 절대 낙폭 필터: 진입 시 현재가가 spike_high 대비 이 비율 이상 하락하지 않으면 차단
    # CFG 사례처럼 0.6% 하락 후 진입하는 고점 추격 매수를 방지 (0 = 비활성)
    pullback_min_spike_drop_pct: float = 0.0
    # 최근 N분 최고가 근접 차단: 현재가가 최근 lookback_sec 최고가의 (1 - max_pct) 이상이면 진입 거부
    # 상승 추세 고점 근처에서의 진입을 구조적으로 차단 (두 값 모두 0이면 비활성)
    pullback_entry_recent_high_lookback_sec: float = 0.0
    pullback_entry_max_pct_from_recent_high: float = 0.0
    pullback_entry_rvi_max: float = 0.0
    pullback_ready_ttl_sec: float = 8.0
    pullback_max_wait_sec: float = 120.0
    pullback_rule_score_gate_enabled: bool = False
    pullback_rule_score_min: float = 0.0
    # [2026-04-27] Deep 티어 전용 rule_score 최소값
    #   Deep 진입(낙폭 ≥ depth_mid_max)은 SL 폭이 크므로 별도로 더 높은 rule_score를 요구.
    #   0=비활성 (기본값). pullback_rule_score_min보다 높은 값으로 설정 시에만 의미 있음.
    #   예: pullback_rule_score_min=50 이지만 deep 티어는 55 이상 요구 → 50으로 설정
    pullback_deep_rule_score_min: float = 0.0
    # [2026-04-29] 황금 진입점 복합 게이트 (5가지 지표 중 golden_score_min개 이상 충족 시 진입 허용)
    #   0=비활성. 4=4성이상 진입허용 (권장)
    # [2026-05-05 fix] 기본값 0 → 4. CLI 인자 누락 시 v3 path 우회되는 회귀 버그 fallback.
    #   run_balanced.sh의 macOS args 길이 제한으로 --golden-score-min이 잘리는 케이스가 발생.
    #   이 기본값으로 보호 — _effective_golden_min > 0 조건이 항상 만족되어 v3 게이트가 가동됨.
    golden_score_min: int = 4
    golden_score_rvi_min: float = 2.0           # ★1 RVI 하한
    golden_score_cvd_krw_min: float = 0.0       # ★2 CVD KRW 하한 (0=비활성)
    golden_score_depth_min: float = 0.09        # ★3 pullback_depth 하한
    golden_score_rule_min: float = 60.0         # ★4 rule_score 하한
    golden_score_pct_floor: float = -0.003      # ★5 pct_change 하한 (-0.3%)
    golden_score_intra_rvi_max: float = 50.0    # ★5 intra_rvi 이상값 상한
    # [2026-04-29] depth 선행 하드 게이트: 이 값 미만이면 golden_score 계산 전 즉시 차단 (0=비활성)
    #   API3(7.34%), PUMP(7.95%), XCN(5.82%) 등 얕은 눌림목 차단 목적
    golden_score_depth_hard_min: float = 0.0
    # [2026-04-29] pullback_ratio >= 1.0 패널티: 스윙 고점 위 추격 진입 시 golden_score -1점
    #   ratio >= 1.0 = 현재가가 스윙 고점을 이미 돌파한 상태 = 눌림목이 아닌 고점 추격
    golden_score_ratio_penalty_enabled: bool = False
    # [2026-04-29 v3] 9성 확장 게이트 — 신규 별점 및 패널티 임계값 파라미터화
    #   ★5: pct_change30s >= golden_score_pct_min (기존 golden_score_pct_floor를 0.0으로 강화)
    golden_score_pct_min: float = 0.0
    #   ★6: intra_rvi_projected < golden_score_intra_rvi_max (기존 ★5 분리 독립)
    #        → golden_score_intra_rvi_max 기존 필드 재사용
    #   ★7: pa > golden_score_pa_min (가격 반등 가속 확인)
    golden_score_pa_min: float = 0.0
    #   ★8: cvd_slope_30s >= golden_score_cvd_slope_min (매수 압력 증가 추세, -1=비활성)
    golden_score_cvd_slope_min: float = -1.0
    #   ★9: segment_model_score >= golden_score_segment_min (ML 확신도, 0=비활성)
    golden_score_segment_min: float = 0.0
    #   ratio 패널티 임계값 파라미터화 (기존 하드코딩 1.0 → 설정값, 강화: 0.99)
    golden_score_ratio_penalty_threshold: float = 1.0
    # [2026-04-29 v4] 필수 별점 — 이 조건이 미달이면 점수 계산 없이 즉시 차단
    #   ★7 pa 필수화: True 시 pa <= pa_min 이면 golden_mandatory_fail
    golden_score_pa_mandatory: bool = False
    #   ★8 cvd_slope 필수화: True 시 cvd_slope < slope_min 이면 golden_mandatory_fail
    golden_score_cvd_slope_mandatory: bool = False
    # [2026-04-29 v3] 동일 종목 재진입 쿨다운 (0=비활성, 권장: 1800초=30분)
    market_reentry_cooldown_sec: float = 0.0
    # [2026-04-29 v3] 당일 동일 종목 최대 진입 횟수 제한 (0=비활성)
    #   초과 시 golden_score_min += market_daily_limit_golden_bump
    market_daily_entry_limit: int = 0
    market_daily_limit_golden_bump: int = 1
    # [2026-04-29 v3] 급등 종목 golden_score_min 자동 상향 (0=비활성, 예: 0.30 = 24h +30%)
    #   BLEND(+151%) 같은 급등 후 분배 구간 진입 방지
    market_hotcoin_24h_pct: float = 0.0
    market_hotcoin_golden_bump: int = 1
    # [2026-04-30 adaptive] ★1 RVI 상한 (global; CoinProfile이 있으면 override됨)
    #   글로벌 상한 99.0 = 사실상 비활성. run_balanced.sh 에서 2.0으로 설정 권장.
    golden_score_rvi_max: float = 99.0
    # [2026-04-30 adaptive] Relative 지표 임계값 (0.0 = 비활성 = 절대값 fallback)
    #   히스토리 min_samples 미만이면 compute_relative()=None → 자동으로 절대값 조건만 사용
    golden_score_rvi_percentile_min: float = 0.0   # ★1 RVI 백분위 하한 (예: 0.70)
    golden_score_cvd_relative_min: float = 0.0     # ★2 CVD relative ratio (예: 1.5 = 코인 평균 1.5배)
    golden_score_pa_relative_min: float = 0.0      # ★7 PA relative ratio (예: 1.0)
    golden_score_slope_relative_min: float = 0.0   # ★8 slope relative ratio (예: 1.5)
    # [2026-04-30] 연속 SL 쿨다운 — 동일 코인에서 N회 연속 손절 시 장기 재진입 차단
    market_sl_streak_cooldown_enabled: bool = False
    market_sl_streak_count: int = 2               # 연속 SL 횟수 기준
    market_sl_streak_cooldown_sec: float = 14400.0  # 쿨다운 시간 (기본 4시간)
    # [2026-04-30] 24h 급락 코인 필터 — 24h -10% 이하 코인은 golden_min +1 또는 차단
    #   market_crash_coin_24h_pct: -0.10 = -10% 이하 시 발동 (0.0=비활성)
    #   market_crash_coin_golden_bump: 0=차단, 1=golden_min +1, 그 이상=n 추가
    market_crash_coin_24h_pct: float = 0.0
    market_crash_coin_golden_bump: int = 0
    # [2026-04-30] price_bottom CVD 확인 조건 — 가격 반등해도 CVD 뒷받침 없으면 노이즈로 처리
    #   0.0 = 비활성. 예: 25000 = cvd_10s < 25000이면 price_bottom_ok=False로 override
    pullback_price_bottom_cvd_confirm_min: float = 0.0
    ai_gate_context_adjust_enabled: bool = False
    ai_gate_context_spread_high_pct: float = 0.0068
    ai_gate_context_pct_change_low: float = 0.0063
    ai_gate_context_threshold_add: float = 0.02
    ai_gate_context_threshold_max: float = 0.72
    pullback_block_scenarios: str = ""
    # 풀백 진입 시 현재가 대비 이 비율만큼 낮은 지정가 매수 (0이면 기존 market_buy 유지)
    pullback_limit_offset_pct: float = 0.0
    # 풀백 지정가 주문 미체결 취소 대기 시간 (초)
    pullback_limit_timeout_sec: float = 15.0
    loss_regression_block_enabled: bool = True
    loss_regression_block_path: str = "upbit_agent_v6/config/loss_regression_blocks.json"
    loss_regression_block_refresh_sec: float = 300.0

    # ── SC10 MTF 추세 진입 채널 ──────────────────────────────────────────────
    # Shadow SC10_MTF_TREND_ENTRY_T1 검증 결과 기반 (n=534, 좋은 시간대 EV=+70원/건)
    sc10_enabled: bool = False
    sc10_pct_1h_min: float = 0.006          # 1h 등락률 최소값 (T1 강화: +19%)
    sc10_rvi_min: float = 0.96              # RVI 최소값 (T1 강화)
    sc10_max_spread_pct: float = 0.005      # 최대 스프레드 (pullback보다 엄격)
    sc10_min_trade_imbalance: float = 0.0   # 최소 매수 우위 비율 (0=비활성)
    sc10_cooldown_sec: float = 300.0        # 동일 종목 재진입 쿨다운 (5분)
    sc10_max_hold_sec: float = 900.0        # 최대 보유 시간 (15분, Shadow 동일)
    sc10_allowed_hours: str = "1,2,4,6,9,10,11,14,15,16,18"  # 허용 시간대(KST)
    sc10_mtf_refresh_interval_sec: float = 60.0  # MTF 캐시 갱신 주기
    sc10_ai_gate_threshold: float = 0.40    # SC10 전용 AI Gate threshold (pullback보다 낮게)
    sc10_ai_gate_enabled: bool = True       # SC10 채널에서 AI Gate 적용 여부
    sc10_max_open_positions: int = 1        # SC10 최대 동시 포지션 수

    sector_pair_enabled: bool = False
    sector_pair_shadow_only: bool = True
    sector_map_path: str = "upbit_agent_v6/config/sector_map.json"
    sector_leader_min_pct_60s: float = 0.03
    sector_laggard_max_pct_60s: float = 0.012
    sector_pair_cvd10_min: float = 0.0

    btc_drop_block_pct_1m: float = -0.005
    btc_kill_switch_pct_1m: float = -0.03
    # BTC 중기 하락 레짐 필터: 서서히 하락하는 하락장에서 알트 눌림목 매수 차단 (0.0이면 비활성)
    # [2026-04-14] 추가: 4/13 전반적 크립토 하락장에서 승률 급락 원인 분석 후 도입
    btc_trend_block_pct_5m: float = 0.0    # BTC 5분 변화율 하한 (예 -0.015 = -1.5%)
    btc_trend_block_pct_15m: float = 0.0   # BTC 15분 변화율 하한 (예 -0.025 = -2.5%)
    # [2026-04-15] 시장 레짐별 SWING 파라미터 완화
    #   top1 코인 24h 변동률이 regime_threshold 미만 = "일반(저변동) 레짐"으로 판단
    #   일반 레짐에서는 SWING ARM의 최소 낙폭·스파이크 기준을 완화하여 탐지 범위 확대
    #   (0.0 = 비활성, 강세 레짐과 동일)
    pullback_low_regime_threshold: float = 0.0        # top1 24h 변동률 기준 (예 0.30 = 30%)
    pullback_low_regime_swing_drop_low: float = 0.0   # 일반 레짐 LOW-tier min_drop (예 0.015)
    pullback_low_regime_spike_arm_pct: float = 0.0    # 일반 레짐 spike_arm_change_min_pct (예 0.006)
    pullback_low_regime_spike_min_pct: float = 0.0    # 일반 레짐 pullback_spike_min_pct (예 0.006)

    # [2026-04-15] T6: 거래량 가속 + 가격 모멘텀 신호 (0=비활성)
    vol_accel_window_sec: float = 0.0          # 거래량 가속 감지 창 (예: 180 → 3분 창)
    price_mom_short_sec: float = 0.0           # 가격 모멘텀 단기 창 (예: 30)
    price_mom_long_sec: float = 0.0            # 가격 모멘텀 장기 창 (예: 90)

    # [2026-04-15] T4: SWING ARM RVI 조건 이중화 (깊은 하락 시 낮은 RVI 허용)
    pullback_swing_rvi_min_deep: float = 0.0          # 깊은 하락 시 낮은 RVI 임계값 (예: 0.30, 0=비활성)
    pullback_swing_deep_drop_threshold: float = 0.0   # 깊은 하락 기준 낙폭 (예: 0.10 = 10%, 0=비활성)

    # [2026-04-15] T1: 바닥 거래량 폭발 신호 (vol_exhaustion) (0=비활성)
    vol_exhaust_window_sec: float = 0.0       # 거래량 폭발 감지 창 (예: 180)
    vol_exhaust_min_peak_ratio: float = 3.0   # 배경 RVI 대비 peak RVI 최소 배수
    vol_exhaust_max_dist_pct: float = 0.015   # 창 내 최저가 대비 현재가 최대 거리 (예: 0.015 = 1.5%)

    # [2026-04-15] T2: SWING 깊은 하락 전용 pct_change_60s 완화 (0=비활성)
    pullback_swing_entry_pct_min: float = 0.0  # SWING deep 전용 pct_change 임계값 (예: -0.003)

    # [2026-04-16] 풀백 3단계 Depth Tier 시스템
    #   Shallow (depth_min~shallow_max): 얕은 눌림목 → 작은 포지션
    #   Mid (shallow_max~mid_max): 표준 눌림목 → 기본 포지션
    #   Deep (>=mid_max): 깊은 눌림목 → 넓은 TP/SL
    # [2026-04-17] Tier 경계 상향 + 8% 미만 노이즈 진입 차단 + Tier별 필터 차등화
    pullback_depth_shallow_max: float = 0.12          # Shallow 상한 낙폭 (12%) - 0.08 → 0.12
    pullback_depth_mid_max: float = 0.20              # Mid 상한 낙폭 (20%) - 0.18 → 0.20
    pullback_depth_shallow_budget_mult: float = 0.6   # Shallow 포지션 배수
    pullback_depth_mid_budget_mult: float = 1.0       # Mid 포지션 배수
    pullback_depth_deep_budget_mult: float = 1.0      # Deep 포지션 배수 (TP/SL로 차별화)

    # [2026-05-02] Golden v3 — 5단계 티어 경계 (Tiny/Mini/Shallow/Mid/Deep)
    #   시장 분포 근거: 1.0~2.5% 28.5%, 2.5~4% 42.9%, 4~6% 0%, 6~10% 8.2%, ≥10% 2.2%
    pullback_depth_tiny_max: float = 0.025            # Tiny: 1.0~2.5%
    pullback_depth_mini_max: float = 0.04             # Mini: 2.5~4%
    pullback_tier_tiny_position_mult: float = 0.3     # Tiny: 0.3× (가장 작은 포지션)
    pullback_tier_mini_position_mult: float = 0.5     # Mini: 0.5×

    # [2026-05-02] Golden v3 — 100점 다차원 황금 점수 시스템 토글
    #   True: compute_golden_score_v3() 사용 (티어별 차등 임계값)
    #   False: 기존 9성 시스템 (롤백 경로)
    golden_v3_enabled: bool = True
    # 티어별 (총점 임계값, dim_a 최소값) — calculator.get_golden_v3_tier_threshold 기본값과 동기화
    #   Tiny:    75/30 (가장 엄격, 강한 반등 신호 필수)
    #   Mini:    65/25
    #   Shallow: 55/20
    #   Mid:     50/15
    #   Deep:    45/10 (가장 완화, depth가 신호 보장)
    # [2026-05-02] 무거래 시간 동적 보정 (Phase 4)
    #   진입 없는 시간이 길어지면 임계값을 점진적 완화
    golden_v3_no_trade_adjust_enabled: bool = True
    # [2026-05-06 G3] 12h+ 동안 진입이 0건인 회귀 상황 대응 — 보정 폭 확대.
    #   v3 임계가 너무 엄격해 pullback path 진입이 사실상 불가능한 케이스 발생.
    #   1h+: -3 → -5,  3h+: -7 → -10,  6h+: -12 → -18,  12h+: -15 → -25.
    #   12h+ 도달 시 Tiny 75 → 50, Mini 65 → 40, Shallow 55 → 30 — 무거래 해소 우선.
    golden_v3_no_trade_1h_adjust: float = -5.0        # 1h+: -5
    golden_v3_no_trade_3h_adjust: float = -10.0       # 3h+: -10
    golden_v3_no_trade_6h_adjust: float = -18.0       # 6h+: -18
    golden_v3_no_trade_12h_adjust: float = -25.0      # 12h+: -25 (최대 완화)

    # [2026-05-02] Golden v3.5 — Armed-Window 진입 confirmation
    #   v3 점수 통과 후 즉시 진입하지 않고, 가격이 추가 하락 → 횡보 → 반등 전환을
    #   확인한 시점에 진입한다. 14건 분석 결과 12/12 거래가 진입 후 60초 내 평균
    #   -0.44% 추가 하락 → 100% 조기 진입 패턴 검출.
    #   동작:
    #     1) v3 통과 시점에 _GV3_ARMED[market] = {armed_ts, armed_price, ...} 적재
    #     2) max_wait_sec 내에 (a) 추가 하락 ≥ required_drop_pct 발생 후
    #        (b) 직전 uptrend_window_sec 양봉 + cvd_10s>0 충족 시 진입
    #     3) (now - armed_ts) > max_wait_sec 또는 armed_price 대비 reject_drop_pct
    #        이상 추가 하락 시 disarm (= 진입 취소)
    golden_v3_armed_enabled: bool = True
    golden_v3_armed_max_wait_sec: float = 180.0
    golden_v3_armed_required_drop_pct: float = 0.003   # armed 이후 최소 0.3% 추가 하락 필요
    golden_v3_armed_reject_drop_pct: float = 0.005     # armed 대비 0.5% 이상 추가 하락 시 취소
    golden_v3_armed_uptrend_window_sec: float = 30.0   # 직전 30s 양봉 확인 윈도우

    # [2026-05-04 v4.0 Floor Detection Phase 2] V자 반등 + CVD turn + 비과열 RVI
    #   [v4.0 초기 설계] armed 시점 *이후* drop+recovery — 14h 검증에서 max_drop_pct
    #     90%가 0%(armed 후 더 안 떨어짐) → cond_v_drop 7.47% → ALL 5 동시 0/1873 → 0건 진입.
    #   [v4.1 재설계] armed 시점 *이전* 직전 N초 시계열에서 V자 패턴 검증으로 교체.
    #     ① 직전 prior_window_sec 동안 V자 drop ≥ prior_drop_min_pct 발생
    #     ② 직전 V자 최저점 → 현재가 회복 ≥ recovery_min_pct
    #     ③ 회복이 recovery_max_pct 미만 (그 이상이면 추격 매수)
    #     ④ cvd_10s > 0  ⑤ 30s 양봉  ⑥ intra_rvi < max
    golden_v3_armed_v_drop_pct: float = 0.0           # [v4.1] 폐기 (이전 자기참조 V자), 0=비활성
    golden_v3_armed_v_recovery_pct: float = 0.0       # [v4.1] 폐기, 0=비활성
    golden_v3_armed_cvd_turn_window_sec: float = 30.0  # CVD turn 분석 윈도우 (확장 슬롯)
    golden_v3_armed_intra_rvi_max: float = 5.0         # intra_rvi_projected ≥ 5.0이면 과열로 차단

    # [v4.1] armed 시점 *이전* V자 검증 — 진짜 반등 시작점 식별
    golden_v3_armed_prior_window_sec: float = 60.0     # armed 시점에서 과거 60초 시계열 분석
    golden_v3_armed_prior_drop_min_pct: float = 0.005  # 직전 60s 동안 -0.5% 이상 V자 drop 필수
    golden_v3_armed_recovery_min_pct: float = 0.002    # V자 최저점 대비 +0.2% 이상 회복 필수
    golden_v3_armed_recovery_max_pct: float = 0.010    # +1.0% 이상 회복했으면 추격 매수 차단

    # [F2] 저가 코인 tick 슬리피지 가드 — tick/price 비율이 임계 이상이면 진입 차단
    #   예: ZK 26.9 KRW → tick 0.1 KRW → 0.37% (TP 0.4%/SL 0.5%와 거의 동일).
    #   1 tick 슬리피지 한 번에 익절/손절이 무력화되므로 진입 자체를 차단.
    #   0이면 비활성. 기본 0.003 = 0.3% (TP 0.4% 대비 3:1 안전 마진).
    golden_v3_min_tick_pct: float = 0.003

    # [F5] gv3 D 차원(컨텍스트) 최소 조건 — 추세/모멘텀 약한 신호 차단
    #   기존 v3 점수는 4차원 합산이므로 다른 차원이 강하면 D=2~3에서도 통과.
    #   하지만 D 컨텍스트가 0~3이면 시장 환경이 우호적이지 않은 경우가 많음.
    #   "D ≥ dim_d_min OR intra_rvi_projected ≥ projected_min" 둘 중 하나는 필수.
    #   둘 다 0이면 비활성.
    # [2026-05-06 G3] 5.0/3.0 → 3.0/0.0 — F5가 너무 엄격해 v3 점수 통과 후에도 컷되는 경우 방지.
    #   D≥3 또는 intra_rvi_projected가 어떤 값이든 통과 → 추세 약해도 진입 허용
    #   (대신 v3 총점 임계 완화 효과로 전체 진입율 상승 기대)
    golden_v3_dim_d_min: float = 3.0
    golden_v3_intra_rvi_projected_min: float = 0.0

    # ════════════════════════════════════════════════════════════════════════
    # [2026-05-11 v5] Tier-Adaptive Golden Entry — 4티어 독립 황금진입점
    # ════════════════════════════════════════════════════════════════════════
    #   배경: 5/11 7건 시그널 모두 price_bottom_ok=false + tiny tier + armed_wait<0.5초
    #         → 10건 거래 win 3/loss 7 (-505원). 변별력 부족이 핵심 문제.
    #   해결: ① breakout 완전 제거 (strategy_mode=pullback_only로 이미 차단됨)
    #         ② 4티어 (tiny/shallow/mid/deep) 독립 GEP 임계 + dim_a 강제
    #         ③ price_bottom_ok=true 강제 (no_swing 케이스)
    #         ④ armed_wait_sec 티어별 최소 시간 강제 (V자 안정화 대기)
    #         ⑤ S4_LOW_MOMO / S5_OVERHEAT / S2_WIDE_SPREAD 시나리오 차단
    #         ⑥ 동일 마켓 손실 후 쿨다운 (기존 loss-cooldown + 더 엄격)
    golden_v5_enabled: bool = True

    # ── 4티어 GEP 총점 임계 (v3 함수의 임계 override) ────────────────────
    # [2026-05-12 P1] 19h 가동 후 진입 0건 회귀 — 실측 분포 median 65 대비 임계 85가 너무 높음.
    #   score_low 12건 데이터: tier=tiny median 65 / threshold 85 (20점 부족).
    #   각 티어 -10 일괄 완화. v3 default(55/55/50/45) 대비 +5~+20점 엄격 유지.
    #   price_bottom_ok=true 시 calculator에서 a_price_bottom +15점 자동 가산 → 우대형 필수로 보강.
    #   tiny:    85→75 + dim_a 30→25  (수수료 회수 마진 보장)
    #   shallow: 75→65 + dim_a 25→22
    #   mid:     65→55 + dim_a 20→18
    #   deep:    55→50 + dim_a 15→13
    golden_v5_tiny_threshold: float = 75.0
    golden_v5_tiny_dim_a_min: float = 25.0
    golden_v5_shallow_threshold: float = 65.0
    golden_v5_shallow_dim_a_min: float = 22.0
    golden_v5_mid_threshold: float = 55.0
    golden_v5_mid_dim_a_min: float = 18.0
    golden_v5_deep_threshold: float = 50.0
    golden_v5_deep_dim_a_min: float = 13.0

    # ── 4티어 depth 경계 재매핑 (mini 제거, 4티어 통합) ────────────────────
    #   기존: tiny<0.025, mini<0.04, shallow<0.06, mid<0.10, deep≥0.10
    #   v5:   tiny<0.015, shallow<0.030, mid<0.060, deep≥0.060
    #   → mini 카테고리 폐지 (tiny에 0.4-1.5% 흡수)
    golden_v5_depth_tiny_max: float = 0.015
    golden_v5_depth_shallow_max: float = 0.030
    golden_v5_depth_mid_max: float = 0.060

    # ── price_bottom_ok 강제 → 가산 (P2) ──────────────────────────────
    # [2026-05-12 P2] 19h 가동에서 2,062건이 v5-G3에 의해 차단됨 (tiny 1926 + shallow 136).
    #   강제 차단을 풀고 calculator.py의 a_price_bottom +15점 가산으로 *우대형 필수*로 전환.
    #   효과:
    #     - price_bottom_ok=true → v3 점수에 +15 자연 가산 → 임계 통과 가능성 ↑
    #     - price_bottom_ok=false → -15점 페널티 effect로 거의 통과 못함 (변별력 유지)
    #     - 결과적으로 *바닥 확인된 시그널이 점수로 우대*받는 정교한 필터로 변환
    #   강제→가산 전환: True → False.
    golden_v5_price_bottom_required: bool = False

    # ── 티어별 armed_wait 최소 시간 (V자 안정화 대기) ──────────────────
    #   tiny:    5초 — 가장 엄격한 V자 확인
    #   shallow: 3초
    #   mid:     2초
    #   deep:    1초 — 깊은 풀백은 반등 폭이 커서 wait 짧아도 OK
    golden_v5_armed_wait_min_tiny: float = 5.0
    golden_v5_armed_wait_min_shallow: float = 3.0
    golden_v5_armed_wait_min_mid: float = 2.0
    golden_v5_armed_wait_min_deep: float = 1.0

    # ── 차단 시나리오 (콤마 구분) ──────────────────────────────────────
    #   S4_LOW_MOMO: 5/11 5/7건 진입 시나리오 → 100% 손실
    #   S5_OVERHEAT: RVI 과열 (이미 다른 게이트 있지만 명시적 차단)
    #   S2_WIDE_SPREAD: 스프레드 0.5% 이상 — TP 0.5% 미만이면 즉시 손실
    golden_v5_blocked_scenarios: str = "S4_LOW_MOMO,S5_OVERHEAT,S2_WIDE_SPREAD"

    # ── 동일 마켓 손실 쿨다운 (기존 loss_cooldown 보강) ───────────────
    #   해당 마켓에서 손실 거래 발생 후 N초간 재진입 차단.
    #   5/11 KRW-SONIC 3회 연속 손실 패턴 방지.
    golden_v5_same_market_loss_cooldown_sec: float = 7200.0  # 2h

    # ── 티어별 포지션 배수 (run_balanced.sh CLI에 통합) ─────────────
    golden_v5_position_mult_tiny: float = 0.3
    golden_v5_position_mult_shallow: float = 0.6
    golden_v5_position_mult_mid: float = 1.0
    golden_v5_position_mult_deep: float = 1.4

    # ── 티어별 TP/SL/Trail (Monitor에 전달) ─────────────────────────
    golden_v5_tp_tiny: float = 0.004      # 0.4%
    golden_v5_sl_tiny: float = 0.003      # 0.3%
    golden_v5_trail_start_tiny: float = 0.003
    golden_v5_trail_stop_tiny: float = 0.002

    golden_v5_tp_shallow: float = 0.006    # 0.6%
    golden_v5_sl_shallow: float = 0.004    # 0.4%
    golden_v5_trail_start_shallow: float = 0.004
    golden_v5_trail_stop_shallow: float = 0.0025

    golden_v5_tp_mid: float = 0.010        # 1.0%
    golden_v5_sl_mid: float = 0.006        # 0.6%
    golden_v5_trail_start_mid: float = 0.006
    golden_v5_trail_stop_mid: float = 0.003

    golden_v5_tp_deep: float = 0.015       # 1.5%
    golden_v5_sl_deep: float = 0.008       # 0.8%
    golden_v5_trail_start_deep: float = 0.008
    golden_v5_trail_stop_deep: float = 0.004

    # [2026-04-17] 최소 낙폭 (이하 진입 전면 차단) - 6~8% 노이즈 구간 필터링
    pullback_depth_min: float = 0.08                  # 8% 미만은 구조적 눌림목 아님

    # [2026-04-17] Tier별 ratio(회복비율) 최소값 - 얕을수록 확실한 반등 요구
    pullback_tier_shallow_ratio_min: float = 0.50     # Shallow: 50% 이상 회복 필수
    pullback_tier_mid_ratio_min: float = 0.45         # Mid: 45% 회복
    pullback_tier_deep_ratio_min: float = 0.35        # Deep: 35% 회복 (초기 반등 약함)

    # [2026-04-17] Tier별 trade_imbalance 배수 (trade_imbalance_threshold에 곱함)
    #   깊을수록 매수세 약함이 당연하므로 기준 완화
    pullback_tier_shallow_imb_mult: float = 1.0       # Shallow: 기준 유지
    pullback_tier_mid_imb_mult: float = 0.75          # Mid: 25% 완화
    pullback_tier_deep_imb_mult: float = 0.60         # Deep: 40% 대폭 완화

    # [2026-04-17] Tier별 CVD10 배수 (pullback_confirm_cvd10_min에 곱함)
    pullback_tier_shallow_cvd10_mult: float = 1.0     # Shallow: 기준 유지
    pullback_tier_mid_cvd10_mult: float = 0.70        # Mid: 30% 완화
    pullback_tier_deep_cvd10_mult: float = 0.50       # Deep: 50% 대폭 완화

    # [2026-04-17] Coin Profile Adaptive (Hybrid 3축: Rank × ATR × Price)
    #   True: services.coin_profile.CoinProfileResolver 기반 마켓별 adaptive 임계값
    #   False: 기존 글로벌 임계값 체인 100% 복귀 (단일 토글 롤백 경로)
    coin_profile_adaptive_enabled: bool = True
    coin_profile_cache_ttl_sec: float = 60.0

    # [2026-04-17] M-of-N 보조필터 기본 임계값 (프로필 없음 fallback)
    #   후보 4지표: imbalance / cvd_10s / cvd_slope_30s / pct_change_60s
    #   값 2~4 중 선택. 기본 3은 "기존 현행 AND 체인과 동등 수준"
    pullback_m_of_n_threshold: int = 3

    # [2026-04-17] 티어 진화(터닝포인트) 감지 — escalation hard-hold 최대 시간 (초)
    #   프로필 값 있으면 우선, 없으면 이 값 사용
    pullback_tier_escalation_hold_max_sec: float = 180.0

    # [2026-04-27] CVD slope missing 연속 누적 필터
    #   trades.jsonl 진입 직전 N틱 이상 cvd_slope_30s 데이터가 없으면
    #   CVD 데이터 자체가 불안정한 구간으로 판단하여 진입 보류.
    #   ORCA 00:53 사례: 진입 전 31개 cvd_slope_missing 누적 후 진입 → SL.
    #   0=비활성 (기본값)
    pullback_cvd_slope_miss_streak_max: int = 0   # 연속 missing 허용 최대 횟수 (예: 20, 0=비활성)

    fat_finger_max_notional_krw: float = 2_000_000.0
    fat_finger_max_qty: float = 1_000_000.0
    max_orders_per_minute: int = 20
    max_position_krw: float = 5_000_000.0
    allocation_reserve_ratio: float = 0.99
    max_open_positions: int = 1
    min_notional_krw: float = 5_000.0
    bid_fee_buffer_pct: float = 0.004
    max_slippage_pct: float = 0.003
    entry_order_mode: str = "maker_first"  # ioc_like | maker_first | market_buy
    maker_first_ttl_sec: float = 2.0
    maker_first_requote_count: int = 1
    maker_first_fallback_enabled: bool = True
    maker_first_fallback_max_spread_pct: float = 0.0025
    market_entry_cooldown_sec: float = 2.0
    ioc_retry_count: int = 3
    pullback_ioc_retry_count: int = 6
    ioc_fail_block_count: int = 4
    ioc_fail_block_sec: float = 45.0
    insufficient_funds_block_sec: float = 8.0
    loop_warn_sec: float = 0.5
    metrics_flush_sec: float = 60.0
    cancel_rate_warn: float = 0.5
    fill_rate_warn: float = 0.2
    prometheus_enabled: bool = True
    prometheus_port: int = 9100
    debug_log_sec: float = 2.0
    debug_signal_every: int = 50
    console_log_sec: float = 2.0
    monitor_interval_sec: float = 0.2
    min_change_rate: float = 0.01
    take_profit_pct: float = 0.015
    internal_exit_enabled: bool = False

    dry_run: bool = True
    log_dir: str = "upbit_agent_v6/logs"

    ticker_markets: Sequence[str] = ("KRW-BTC",)


def load_settings() -> Settings:
    try:
        load_dotenv()
    except PermissionError:
        pass
    return Settings(
        access_key=os.getenv("UPBIT_ACCESS_KEY", ""),
        secret_key=os.getenv("UPBIT_SECRET_KEY", ""),
    )

