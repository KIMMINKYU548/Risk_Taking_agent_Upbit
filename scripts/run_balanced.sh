#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-both}" # agent | monitor | both
PROFILE="${2:-balanced}" # balanced | pullback_heavy | probe

# ── One Touch 외장하드 마운트 확인 ───────────────────────────────────────────
# logs/ 디렉토리가 One Touch로 심링크되어 있으므로 미연결 시 에이전트가 크래시됨
if [ -L "$ROOT_DIR/upbit_agent_v6/logs" ]; then
  LOGS_TARGET="$(readlink "$ROOT_DIR/upbit_agent_v6/logs")"
  if [[ "$LOGS_TARGET" == /Volumes/* ]]; then
    DRIVE_ROOT="$(echo "$LOGS_TARGET" | cut -d'/' -f1-3)"  # /Volumes/One Touch
    if [ ! -d "$DRIVE_ROOT" ]; then
      echo "[ERROR] 외장하드가 연결되어 있지 않습니다: $DRIVE_ROOT"
      echo "        One Touch를 연결한 후 다시 실행해주세요."
      exit 1
    fi
    if [ ! -d "$LOGS_TARGET" ]; then
      echo "[ERROR] 로그 디렉토리에 접근할 수 없습니다: $LOGS_TARGET"
      echo "        외장하드를 확인해주세요."
      exit 1
    fi
    echo "[OK] One Touch 연결 확인: $DRIVE_ROOT"
  fi
fi

run_agent() {
  cd "$ROOT_DIR"
  local -a args=(
    --run
    --live
    --show-balance
    # [2026-05-06 G4] golden-score-min을 args 최상단으로 이동 — macOS ps args 1024 char
    #   제한으로 인자 끝부분이 잘려 v3 path가 우회되는 회귀 버그를 영구 차단.
    #   (settings.py 기본값 4 fallback도 추가 적용됨)
    --golden-score-min 4
    # [2026-05-06 G1] hybrid → pullback_only — breakout path가 v4.1/F2/F5 안전장치를
    #   우회해 S4_LOW_MOMO/S5_OVERHEAT 같은 위험 시나리오로 진입하는 문제 차단.
    #   pullback_only는 entry_trigger를 항상 'pullback'으로 강제 → v3/v4.1 게이트 필수 통과.
    --strategy-mode pullback_only
    --entry-order-mode market_buy
    --allocation-ratio 1.0
    --allocation-reserve-ratio 1.0
    --max-open-positions 1
    --order-timeout-sec 2.5
    --max-orders-per-minute 120
    --force-resubscribe-sec 45
    --ws-stale-timeout-sec 7
    --data-gap-sec 60
    --data-gap-reconnect-ratio 0.70
    --partial-stale-reconnect-ratio 0.92
    --top-rank-stale-resubscribe-n 5
    --top-rank-stale-resubscribe-cooldown-sec 4.0
    --top-rank-data-gap-n 5
    --top-rank-data-gap-sec-mult 1.50
    --market-entry-cooldown-sec 1.0
    --ioc-retry-count 2
    # [2026-04-22] 8 → 2: cancel 건수 감소 + 황금 진입점 집중 (FLOCK류 과다 재시도 방지)
    --pullback-ioc-retry-count 2
    --ioc-fail-block-count 6
    --ioc-fail-block-sec 45
    --insufficient-funds-block-sec 12
    --max-spread-pct 0.0105
    --max-slippage-pct 0.0080
    --rvi-window-minutes 1
    --rvi-threshold 1.1
    --pa-min -0.0005
    --obp-best-share-min 0.020
    --trade-imbalance-threshold 0.48
    --trade-imbalance-cap 30
    --obp-threshold 0.16
    --spike-arm-rvi-min 1.6
    --spike-arm-change-min-pct 0.010
    --spike-arm-intra-rvi
    --spike-arm-intra-rvi-min 8.0
    --spike-arm-intra-rvi-elapsed-min-sec 5.0
    --spike-confirm-intra-rvi-min 15.0
    --rvi-ladder
    --rvi-ladder-trigger-mult 10.0
    --rvi-ladder-step1-mult 2.4
    --rvi-ladder-step2-mult 1.8
    --rvi-ladder-step3-mult 1.6
    --rvi-ladder-step4-mult 1.4
    --rvi-ladder-step5-mult 1.2
    --rvi-ladder-min-elapsed-sec 5.0
    --spike-confirm-rvi-min 6.2
    # [2026-04-06] 40 → 80: 스파이크 시 RVI가 자연스럽게 40 초과하므로 상한 완화
    --spike-confirm-rvi-max 80
    --spike-confirm-rvi-dynamic
    --spike-confirm-rvi-dyn-high-vol-pct 0.025
    --spike-confirm-rvi-dyn-low-mult 1.0
    --spike-confirm-rvi-dyn-high-mult 0.85
    --spike-confirm-obp-min 0.72
    --spike-confirm-pa-min 0.00010
    --spike-confirm-imbalance-min 1.00
    --spike-confirm-pct-change-min 0.016
    --spike-confirm-pct-change-max 0.120
    --spike-confirm-max-chase-pct 0.0022
    --spike-confirm-buy-share-min 0.35
    --spike-confirm-buy-share-max 0.97
    --spike-confirm-hold-ticks 3
    --spike-confirm-trace-top-n 3
    --no-fast-lane
    --fast-lane-top-n 2
    --fast-lane-rvi-mult 0.90
    --fast-lane-obp-mult 0.95
    --fast-lane-imbalance-mult 0.80
    --fast-lane-pct-change-min 0.012
    --fast-lane-max-spread-pct 0.007
    --stale-trade-fallback
    --spike-confirm-stale-trade-grace-ticks 2
    --stale-confirm-relax
    --stale-confirm-relax-top-n 5
    --stale-confirm-relax-rvi-mult 0.90
    --stale-confirm-relax-obp-mult 0.90
    --stale-confirm-relax-pct-mult 0.85
    # [2026-05-11 v5] breakout 관련 CLI 제거 — strategy_mode=pullback_only로 진입 경로
    #   자체가 차단됨. CLI 인자 길이 절약 + 코드 가독성 향상.
    --loss-cooldown
    # [2026-04-14] 2 → 1: 단건 손실도 즉시 쿨다운 발동 (WET 4회 연속 손실 방지)
    --loss-cooldown-loss-streak 1
    # [2026-04-22] 3600 → 7200: 1시간 → 2시간 (MET2류 1시간 쿨다운 만료 후 재진입 방지)
    --loss-cooldown-sec 7200
    --loss-cooldown-max-win-reset 0.020
    --bid-fee-buffer-pct 0.003
    --pullback-spike-min-pct 0.012
    --pullback-min-ratio 0.1440
    --pullback-max-ratio 0.65
    --pullback-max-spread-pct 0.0120
    # [2026-05-06 X3] 29.75 → 50 — 2h 관측에서 pullback_imbalance_high 446건 차단.
    #   v4.1 안전장치들이 진입 후 추가 검증을 하므로, 진입 전 imbalance 게이트는 완화.
    --pullback-imbalance-max 50.0
    --pullback-confirm-cvd10-min -0.0035
    # [2026-04-22] -0.005 → 0: hard gate 활성화 시 음수 slope 완전 차단 (main_agent.py 연동)
    --pullback-confirm-cvd-slope-min 0
    # [2026-03-25] 0.000029 → 0.000010 (ONT/KITE/ALGO pullback_pa_low 차단 해소; CVD/pct60/imbalance 필터로 대체)
    --pullback-entry-pa-min 0.000032
    --pullback-entry-pct-change-min 0.004372
    --pullback-max-wait-sec 180
    # [2026-04-27] Ah-ha point 바닥 확인 진입: drawdown=0 그룹 승률 95% 분석 근거
    #   진입 전 최저가 대비 0.8% 이상 회복 확인 후 진입 → 즉각 상승 방향 진입 비율 극대화
    #   pullback_heavy 검증값 동일 적용 (0.008)
    --pullback-price-bottom
    --pullback-price-bottom-lookback-sec 60
    --pullback-price-bottom-min-recovery-pct 0.008
    --pullback-price-bottom-recovery-tier-low 0.020
    --pullback-price-bottom-recovery-tier-mid 0.020
    # [2026-04-27] CVD slope 음→양 반전 감지: 매수세 복귀 확인 보조 신호
    #   price_bottom_ok AND (cvd_reversal OR cvd_ok OR rvi_ok) 구조 → 바닥 신뢰도 강화
    --pullback-cvd-slope-reversal
    --pullback-cvd-slope-reversal-window-sec 60.0
  )

  if [[ "$PROFILE" == "probe" ]]; then
    # 주문 접수 확인용 완화 프로필(짧게 5~10분 테스트 후 balanced 복귀 권장)
    args+=(
      --min-change-rate 0.0
      --rvi-threshold 1.6
      --spike-arm-rvi-min 1.8
      --spike-confirm-rvi-min 5.5
      --max-spread-pct 0.0100
      --trade-imbalance-threshold 0.8
    )
  elif [[ "$PROFILE" == "pullback_heavy" ]]; then
    # [2026-04-25] pullback_only 전환: breakout 비활성화, Ah-ha Point 눌림목 감지 집중
    # [2026-04-30] 포지션 크기 고정: allocation_ratio 무한정 → 400,000원 고정
    # [2026-05-02] 실잔고 57,518원에 맞춰 57,000원으로 축소 (수수료 0.3% 버퍼 고려).
    #   기존 400,000은 잔고의 ~7배라 모든 진입이 insufficient_funds_bid 로 실패.
    #   티어별 position_mult 적용: Tiny=0.3 → 17,100원, Mini=0.5 → 28,500원,
    #     Shallow=0.8 → 45,600원, Mid=1.0 → 57,000원, Deep=1.2 → 68,400원(잔고초과 → cap).
    #   업비트 최소 주문 5,000원 OK. 잔고 충전 시 다시 상향 권장.
    args+=(
      --allocation-krw 57000
      --strategy-mode pullback_only
      --pullback-spike-min-pct 0.0100
      --max-open-positions 2
      # [2026-04-28] 3억 → 1억: 구독 가능 종목 수 확대 (소형 코인 포함, 슬리피지 주의)
      --min-volume 100000000
      --rvi-threshold 0.95
      --spike-confirm-rvi-min 6.9
      # [2026-04-05] 0.78 → 0.65: breakout 조기 탐지 완화
      --spike-confirm-obp-min 0.65
      # [2026-04-05] 4 → 2: ARM→CONFIRM 단축, -0.25% 지정가 체결 가능성 향상
      --spike-confirm-hold-ticks 2
      # [2026-04-06] 0.0018 → 0.0035: 실측 평균 0.0032 기준으로 현실적 완화
      --spike-confirm-max-chase-pct 0.0035
      # [2026-04-06] 5.0 → 4.5: 실측 평균 점수 4.95로 기준 완화
      --breakout-score-min 4.5
      # [2026-04-09] 0.30 → 0.10: 눌림 구간에서 매도 우위는 자연스러움, imbalance 기준 완화
      --trade-imbalance-threshold 0.10
      --trade-imbalance-cap 40
      # [2026-04-06] 0.030 → 0.015: 3%가 너무 엄격해 373건 차단, 1.5%로 현실화
      --pullback-entry-min-ratio 0.015
      --pullback-entry-max-ratio 0.60
      --pullback-max-spread-pct 0.0085
      # [2026-04-01] 29.75 → 60.0 (강한 스파이크 이후 매수 압력 허용)
      --pullback-imbalance-max 60.0
      # [2026-03-25] trade_imbalance 상한 23.21→35.0 (강세장 매수 압력 높음 허용)
      # [2026-03-24] trade_imbalance 하한(--pullback-imbalance-min) main.py 미지원
      # [2.7~6.6) WR=21.4% 구간은 AI gate(threshold=0.25)로 간접 차단
      # [2026-04-06] 0.0 → -0.005 → [2026-04-09] -0.015: 눌림 후 반등 초기 CVD 음수 허용
      # [2026-04-18] -0.015 → 0: CYBER gap-down 사태 재발 방지 — CVD10s 음수 시 M-of-N에서 자동 FAIL
      # [2026-04-26] 0 → 5000: M-of-N cvd10 투표 의미 있는 최소값 설정
      #   P_NORMAL mid 실효 임계: 5000 × 0.43 = 2150. cvd10 < 2150 시 투표 실패.
      #   PROVE(cvd10=1543), ORCA2(1124), SOON(-435) 등 약한 cvd10 진입 차단 목적.
      #   HYPER(60,907)/수익 거래는 임계 상회 → 영향 없음.
      # [2026-04-27] 5000 → 20000: 진입 확신 모델 적용. _ready_signal AND 구조 전환과 동시 적용.
      #   근거: 4/16~4/27 데이터 분석 승리 avg cvd=108k vs 손실=34k. cvd<20k 구간 승률 44% 이하.
      #   mid 실효 임계: 20000 × 0.70 = 14000. deep: 20000 × 0.50 = 10000.
      # [2026-04-28] 20000 → 12000: 반등 초기 진입 창(10-20k CVD 구간) 복구
      #   20000은 pullback WAIT 단계에서 거의 달성 불가 → 5시간 이상 거래 0건
      #   ZBT 14:19(cvd=22k)는 조건 충족했지만 limit_timeout(이미 시장가로 수정됨)
      #   12000 = 이전 5000 대비 2.4배 상향 유지, 약한 모멘텀(cvd<12k) 차단 유지
      --pullback-confirm-cvd10-min 12000
      # [2026-04-22] -0.005 → 0: hard gate 활성화 (cvd_slope 음수 진입 완전 차단)
      # [2026-04-25] 0 → -5000: AVNT(slope=-117)류 약한 음수 허용, IN(slope=-16191)류는 여전히 차단
      #   AH-HA fast lane 면제와 함께 적용: price_bottom_ok=True이면 slope 기준 무관하게 통과
      --pullback-confirm-cvd-slope-min -5000
      # [2026-04-27] 복합 모멘텀 품질 필터: slope < 300 AND cvd10 < 50000 동시 미달 시 차단
      #   ENSO(slope=83,cvd10=2858), INJ(slope=-161,cvd10=1610), RAY 20:14(slope=-640,cvd10=2226): 차단
      #   SAHARA(slope=101,cvd10=786K), SONIC 12:49(slope=-611,cvd10=72K): cvd10 bypass → 통과 보호
      #   시뮬레이션: 17건→11건(-35%), 통과 거래 승률 100%
      --pullback-momentum-quality-min 300
      --pullback-momentum-cvd10-bypass 50000
      # [2026-04-27] deep 티어 cvd10<0+저slope 차단: MASK(cvd10=-4294/slope=608) → 차단
      #   slope ≥ 5000이면 강한 단기 반등 모멘텀으로 면제: SONIC 17:21(slope=11137) → 통과 보호
      --pullback-cvd10-deep-slope-exempt-min 5000
      # [2026-04-26] CVD slope 상한: 35,000 초과 시 과열 진입 차단
      #   4/25 손실 분석: KAT(slope=86k,-25k), LINEA(slope=46k,-4k) 등 과도 모멘텀 후 진입 손실
      #   시뮬레이션: 2건 차단(0승2패), PnL +29,516원 개선, 볼륨 -10%
      --pullback-confirm-cvd-slope-max 35000
      # [2026-04-27] CVD slope missing streak 게이트: 연속 N틱 이상 slope 데이터 없으면 진입 보류.
      #   ORCA 00:53 사례: 진입 전 31개 연속 slope missing 구간 → SL. 데이터 불안정 구간 필터링.
      #   0=비활성 (기본값). 단, slope_required=False 프로필(저유동 코인)은 earlier gate에서 missing 허용됨.
      --pullback-cvd-slope-miss-streak-max 0
      # [2026-04-26] mid 티어 CVD10 극단 음수 차단: -10,000 이하 시 진입 거부 (AH-HA 면제)
      #   ZBT 사례: cvd_10s=-22,446 (극단 매도 압력)임에도 mid tier라 차단 안되고 12분 손절 (-2.0%)
      #   shallow 게이트(cvd10 < 0)와 별개로 mid 전용 극단값 threshold 적용
      --pullback-confirm-cvd10-mid-min -10000
      # [2026-04-15] --pullback-entry-pa-min 제거: pct_change_60s와 중복, main_agent.py pa 필터도 동시 제거
      --pullback-entry-pct-change-min 0.004372
      # [2026-03-24] --pullback-entry-pct-change-max 0.009 제거
      # 피처 인사이트: pct60 [0.003~0.009) WR=25% (최악), [0.013~0.014) WR=57% (최고)
      # max 0.009는 좋은 구간을 차단하는 역방향 필터였음 → 완전 제거
      # [2026-04-25] 4.52 → 7.0: mid tier rvi_overheat 차단 해소 (4/19 CPOOL rvi=5.41, MOVE rvi=6.29 유형)
      #   rvi_overheat 가 mid tier 차단 1위(1,079건)였음 → 진입기회 대폭 증가
      # [2026-04-27] 7.0 → 3.5: 진입 확신 모델 적용. 매도 에너지 소진 기준 강화.
      #   근거: 4/16~4/27 승리 avg rvi=1.90 vs 손실 avg=2.84. rvi>3.5는 매도 미소진 불안정 구간.
      #   변경 1(AND 구조)로 cvd가 먼저 필수화되므로 rvi 차단 건수는 기존보다 적음.
      --pullback-entry-rvi-max 4.00
      # [2026-04-25] 추격매수 차단 게이트: 60초 가격변화율 0.5% 초과 시 진입 거부
      #   4/20 수익 구조 복기: 승리한 모든 거래는 pct60 <= 0 (하락/횡보 중 진입)
      #   손실 거래 분석: pct60 > 0.6% 승률 0%, +1.0% 이상 진입 거래 모두 손실
      #   API3(-21918원 pct60=+1.0%), SKR(-1795원 +1.0%), CHIP(-27825원 +0.6%) 재발 방지
      --pullback-entry-pct-change-max 0.005
      # [2026-04-26] 급락 중 진입 차단 하한: 60초 가격변화율 -1.5% 이하 시 진입 거부 (AH-HA 면제 없음)
      #   RAY(-2.22% freefall) 사례: M-of-N 3/4 통과임에도 급락 중 진입 후 56초 손절 (-1.8%)
      #   PIEVERSE 4/20(-1.23%) AH-HA 성공 케이스는 -1.5% 이상이라 영향 없음 (차단 안됨)
      --pullback-entry-pct-change-floor -0.015
      --pullback-ready-ttl-sec 10
      # [2026-04-28] 지정가 진입 비활성화 → 시장가(market_buy)로 즉시 체결
      # 0.0025 지정가 오프셋이 pullback_limit_timeout을 유발 (황금 진입점 27건 손실)
      --pullback-limit-offset-pct 0.0
      --pullback-limit-timeout-sec 30
      # [2026-04-07] MTF 바닥 감지: 5분 내 RVI 최솟값 대비 1.5배 회복 시 조기 진입 허용
      --pullback-rvi-recovery-min-ratio 1.5
      --pullback-rvi-recovery-lookback-sec 300
      # [2026-04-07] breakout ARM 발생 후 90초 초과하면 이미 상승 완료로 판단해 차단
      # [2026-04-09] 90 → 120: ARM 이후 확인 시간 부족으로 17,570건 차단 완화
      --breakout-max-arm-age-sec 120
      # [2026-04-08] 비정상 스파이크 필터: 30% 이상 급등 코인 진입 차단 (CELO류 이상 급등 방지)
      --spike-confirm-pct-change-max 0.030
      # [2026-04-09] Swing High 눌림목 감지: 1분봉 스파이크 없어도 고점 대비 1.5% 하락 시 PULLBACK_WAIT 직진입
      # [2026-04-15] 600s → 1800s: ZAMA류 장기 점진 눌림목(60~90분 하락) 포착을 위해 확대
      #   근거: 10분 윈도우로는 90분 전 고점을 로컬 swing_high로 인식 불가 → SWING ARM 미발동
      # [2026-04-15] 1800s → 7200s: IN류 2시간 눌림목 포착 (price_ticks maxlen=8000으로 동시 확대)
      # [2026-04-15] 7200s → 10800s: IN류 143분(8580s) 눌림목 포착 (price_ticks maxlen=12000으로 동시 확대)
      --pullback-swing-arm
      --pullback-swing-lookback-sec 10800
      # [2026-03-25] 0.015 → 0.030: 저가 종목 얕은 진입 차단, P2 티어 적용 전 글로벌 기준 상향
      --pullback-swing-min-drop-pct 0.030
      # [P2] 가격 구간별 최소 낙폭 티어: LOW(<300원)→2.5%, MID(<1000원)→2.5%
      # [2026-04-14] 3.5% → 2.5%: ORDER/IN/POLYX 등 LOW-tier 3% 수준 눌림목 누락 해소
      #   근거: 10분 윈도 내 local drop이 2.5~3%였던 케이스 전부 SWING ARM 미발동 확인
      --pullback-swing-price-tier-low 300.0
      --pullback-swing-min-drop-tier-low 0.025
      --pullback-swing-price-tier-mid 1000.0
      --pullback-swing-min-drop-tier-mid 0.025
      # [P3] 스파이크 비례 최소 되돌림 비율: lookback 평균 대비 spike_height × 0.45 이상 낙폭 요구
      --pullback-swing-spike-depth-ratio 0.45
      # [P5] 분봉 누적 눌림목 검증: 고점 이후 최소 120초 경과 + 최소 1개 분봉 하락 단계 요구
      # [2026-04-15] min_decline_steps 2→1: "고점→횡보→하락" 패턴 포착 허용
      #   근거: min_age_sec=120s가 급락 차단 역할을 이미 수행. steps=2는 횡보 후 하락 케이스를 차단.
      --pullback-swing-min-age-sec 120.0
      --pullback-swing-min-decline-steps 1
      # [2026-04-14] SWING ARM 전용 RVI 하한: 점진적 눌림목(RVI 0.7~0.95)에서도 발동 허용
      #   근거: 스파이크 전용 rvi_threshold(0.95)를 SWING에 쓰면 완만한 하락 케이스 전부 누락
      --pullback-swing-rvi-min 0.70
      # [2026-04-15] T4: 깊은 하락(≥10%) 시 낮은 RVI(≥0.30)로도 SWING ARM 발동
      #   근거: BIO(-14.2%)/TRUST(-19.4%) 급락 후 바닥에서 RVI가 0.70 미만일 수 있음
      --pullback-swing-rvi-min-deep 0.30
      --pullback-swing-deep-drop-threshold 0.10
      # [2026-04-14] SWING 전용 최대 대기 시간: CLASSIC(300s)보다 길게 10분 허용
      #   근거: ZBT류 지속 하락 패턴은 반전 신호가 5~8분 후 발생
      # [2026-04-15] 600s → 1800s: 2시간 눌림목(lookback 7200) 이후 반등 대기 30분으로 확장
      --pullback-swing-max-wait-sec 1800.0
      # [2026-04-14] Ah-ha point: base 0.6%→1.2%, LOW 1.2%→3.0%, MID 0.8%→2.0%
      #   근거: SWING+AH-HA 동시 발동 7건 전패 분석 → 노이즈 반등(1틱) 발동이 원인
      # [2026-04-15] LOW tier 3.0%→2.0%: BLAST/PLUME/RED 등 300원 미만 코인 AH-HA 발동 빈도 확대
      #   근거: 300원 미만 소형 코인에 3% 기준은 과도(실측 price_bottom_ok=False 100%) → 2%로 완화
      # [2026-04-29] 2.0%→0.5%/0.8%: 실거래 분석(04/26~29) 저가 코인 price_bottom_ok=False 100%
      #   ZBT/PUMP/XCN 모두 price_bottom_ok=False → golden_score ★4 미충족 → 4성 게이트 통과 불가
      #   회복 기준 완화로 바닥 조기 확인 → ★4 충족 빈도 향상
      --pullback-price-bottom
      --pullback-price-bottom-lookback-sec 60
      # [2026-04-23] 1.2% → 0.8%: AH-HA 복구 임계값 완화로 fast-lane 활성화 빈도 향상
      --pullback-price-bottom-min-recovery-pct 0.008
      # [P4] AH-HA recovery 티어: 저가(<300원)→0.5%, 중가(<1000원)→0.8%
      --pullback-price-bottom-recovery-tier-low 0.005
      --pullback-price-bottom-recovery-tier-mid 0.008
      # [2026-04-14] CVD slope 음→양 반전 감지: AH-HA + 매수 압력 전환 동시 확인
      --pullback-cvd-slope-reversal
      --pullback-cvd-slope-reversal-window-sec 60.0
      # [2026-04-10] CFG형 고점 추격 방지: spike_high 대비 1.5% 이상 하락하지 않으면 차단
      --pullback-min-spike-drop-pct 0.015
      # [2026-04-17] 최근 고점 근처 차단: lookback 5분→1분, max_pct 1.5%→3%
      #   근거: Deep 눌림목(8~12%) 후 반등 시 구조적으로 1분 내 고점 3% 이내에 진입.
      #   5분/1.5% 기준은 Shallow 횡보 재진입 방지용으로 Deep 눌림목에는 역효과.
      --pullback-entry-recent-high-lookback-sec 60
      --pullback-entry-max-pct-from-recent-high 0.03
      # [2026-04-14] BTC 중기 하락 레짐 필터: 서서히 하락하는 하락장에서 알트 눌림목 매수 차단
      --btc-trend-block-pct-5m -0.015
      --btc-trend-block-pct-15m -0.025
      # [2026-04-15] 시장 레짐별 파라미터 완화: top1 24h 변동률이 30% 미만이면 저변동 레짐으로 판단
      #   저변동 레짐 (일반 시장): SWING 최소 낙폭 완화(2.5%→1.5%), spike 탐지 완화(1.0%→0.6%)
      #   강세 레짐 (top1 ≥30%): 기존 파라미터 그대로 적용
      --pullback-low-regime-threshold 0.30
      --pullback-low-regime-swing-drop-low 0.015
      --pullback-low-regime-spike-min-pct 0.006
      # [2026-04-15] T6: 거래량 가속 + 가격 모멘텀 진입 신호 활성화
      #   vol_accel_ok: 3분 창에서 RVI가 3구간 모두 단조 증가 시 READY_TO_ENTER 허용 (기본 0=비활성)
      #   price_mom_ok: 90초 전 < 30초 전 < 현재가 이면 연속 상승 모멘텀으로 판단 (기본 0=비활성)
      --vol-accel-window-sec 180
      --price-mom-short-sec 30
      --price-mom-long-sec 90
      # [2026-04-15] T1: 바닥 거래량 폭발 신호 (BIO/TRUST 타입 황금 타이밍 포착)
      #   peak RVI가 배경 RVI의 3배 이상 + 현재가가 창 내 최저가 대비 1.5% 이내
      --vol-exhaust-window-sec 180
      --vol-exhaust-min-peak-ratio 3.0
      --vol-exhaust-max-dist-pct 0.015
      # [2026-04-15] T2: SWING 깊은 하락 전용 pct_change_60s 완화
      #   근거: 바닥 직후 60s는 pct_change_60s가 음수 → 황금 타이밍 차단됨
      #   SWING + drop≥10% 조건 시 -0.3%까지 허용 (하락 중에도 진입 가능)
      --pullback-swing-entry-pct-min -0.003
      # [2026-04-17] 풀백 Tier 경계 차등화 (기존 <8%/8~18%/>=18% → 8~12%/12~20%/>=20%)
      #   근거: 6~8% 낙폭은 구조적 눌림목이 아닌 노이즈 → 진입 차단
      #        BIO 12~15% 구간이 Mid와 동일 필터에 걸려 전량 차단 → Deep 기준 완화 필요
      # [2026-04-23] mid_max 20% → 15%: 15~20% 구간을 deep tier로 인식 (SOON 11~12% 기준)
      # [2026-04-24] 실제 관측 최대 낙폭 ~11.15% 기반으로 경계 재정의 (deep tier 0건 문제 해소)
      #   Shallow(8~10%): 포지션 0.6배, ratio≥0.50, imb×1.0, cvd10×1.0 (엄격)
      #   Mid(10~12%):    포지션 1.0배, ratio≥0.45, imb×0.75, cvd10×0.70 (완화)
      #   Deep(>=12%):    포지션 1.0배, ratio≥0.35, imb×0.60, cvd10×0.50 (대폭 완화)
      # [2026-05-02] Golden v3 — 5단계 티어 (Tiny/Mini/Shallow/Mid/Deep)
      #   시장 분포: 1.0~2.5% 28.5% (Tiny), 2.5~4% 42.9% (Mini),
      #            4~6% 0% (Shallow), 6~10% 8.2% (Mid), >=10% 2.2% (Deep)
      #   v3 게이트: 작은 풀백도 dim_a (반등 신호 40점 만점) 강하면 진입 허용
      #   Tiny:    75점 + dim_a>=30, position_mult=0.3 (매우 엄격, 강한 반등 신호 필수)
      #   Mini:    65점 + dim_a>=25, position_mult=0.5
      #   Shallow: 55점 + dim_a>=20, position_mult=0.8
      #   Mid:     50점 + dim_a>=15, position_mult=1.0
      #   Deep:    45점 + dim_a>=10, position_mult=1.2 (depth가 신호 보장)
      # [2026-05-11 v5] depth 경계 재매핑 (4티어 통합, mini 폐지).
      #   tiny<0.015 (0.4~1.5%) / shallow<0.030 (1.5~3.0%) / mid<0.060 (3.0~6.0%) / deep≥0.060
      #   기존 5티어(tiny<0.025, mini<0.04, ...) 대비 변별력 강화 + 4티어로 단순화.
      --pullback-depth-tiny-max 0.015
      --pullback-depth-shallow-max 0.030
      --pullback-depth-mid-max 0.060
      --pullback-depth-shallow-budget-mult 0.60
      --pullback-depth-mid-budget-mult 1.0
      --pullback-depth-deep-budget-mult 1.4
      --pullback-tier-tiny-position-mult 0.3
      # [2026-05-02 v3.5] Armed-Window 진입 confirmation (12/12 거래 60s 내 추가 하락 데이터 기반)
      #   v3 점수 통과 후 즉시 진입하지 않고 "추가 하락 → 횡보 → 반등 전환" 확인 후 진입.
      #   - max-wait 180s 내에 confirmation 안 오면 disarm
      #   - armed 가격 대비 -0.5% 이상 추가 하락 시 즉시 disarm (= 진입 취소)
      #   - 진입 조건: (a) 0.3% 이상 추가 하락 발생 (b) 직전 30s 양봉 (c) cvd_10s>0
      --golden-v3-armed-enabled
      --golden-v3-armed-max-wait-sec 180
      # [2026-05-04 v4.0 Floor Detection] required-drop 폐기, V자 반등(drop+recovery)으로 대체.
      #   직관: armed 시점 가격에서 한 번 떨어졌다가(min_price < armed*(1-v_drop_pct))
      #         다시 올라온(last_price ≥ min_price*(1+v_recovery_pct)) 구조만 진입.
      #   기존 required_drop은 단방향이라 "armed 시점이 이미 반등 중"이면 무력화 → V자로 변경.
      --golden-v3-armed-required-drop-pct 0.0
      --golden-v3-armed-reject-drop-pct 0.005
      --golden-v3-armed-uptrend-window-sec 30
      # [v4.0 Phase 2 — 폐기] armed 시점 *이후* V자 검증
      #   14h 검증: cond_v_drop 7.47%, max_drop_pct 90% = 0% (armed 후 추가 하락 없음)
      #   → "armed = 반등 *시작 후*"라 자기참조 V자 0% 동시 충족 → 진입 0건
      #   → 0으로 비활성, [v4.1] prior_window 검증으로 대체.
      --golden-v3-armed-v-drop-pct 0.0
      --golden-v3-armed-v-recovery-pct 0.0
      --golden-v3-armed-cvd-turn-window-sec 30
      --golden-v3-armed-intra-rvi-max 5.0
      # [v4.1] armed *이전* V자 검증 — 진짜 반등 시작점 식별 (5 AND 추가)
      #   ① 직전 60s V자 drop ≥ -0.5% (V자 좌측 검증)
      #   ② V자 최저점 → 현재가 회복 ≥ +0.2% (반등 시작 확인)
      #   ③ 회복 < +1.0% (이상이면 추격 매수, 차단)
      --golden-v3-armed-prior-window-sec 60
      --golden-v3-armed-prior-drop-min-pct 0.005
      --golden-v3-armed-recovery-min-pct 0.002
      --golden-v3-armed-recovery-max-pct 0.010
      # [F2] 저가 코인 tick 슬리피지 가드 — tick/price ≥ 0.3% 차단 (TP 0.4%와 3:1 안전마진)
      #   ZK(26.9 KRW, tick 0.1=0.37%) 같은 종목 진입 차단 → 1 tick 슬리피지로 본전화 방지
      --golden-v3-min-tick-pct 0.003
      # [F5] D 컨텍스트 최소조건 — D≥5 OR intra_rvi_projected≥3 (둘 다 미달 시 차단)
      #   "쓰레기 진입" 방지: 약한 추세/모멘텀 신호 차단
      # [2026-05-06 X3] 5.0/3.0 → 3.0/0.0 — F5 게이트 완화
      #   2h 관측 결과 진입 0건. 신호가 v3 도달조차 못함 → F5 임계가 settings.py 기본값을
      #   덮어쓰고 있어 완화 효과 무력화. CLI 인자에서 직접 완화.
      --golden-v3-dim-d-min 3.0
      --golden-v3-intra-rvi-projected-min 0.0
      # [2026-05-02] depth_min 0.04 → 0.010 (Tiny tier 진입 가능)
      #   1% 미만은 노이즈, 1.0~2.5% Tiny tier로 진입 허용 (75점/dim_a>=30 엄격 가드)
      --pullback-depth-min 0.010
      # Tier별 ratio(회복비율) 최소값 - 얕을수록 확실한 반등 필요
      --pullback-tier-shallow-ratio-min 0.50
      --pullback-tier-mid-ratio-min 0.45
      --pullback-tier-deep-ratio-min 0.35
      # Tier별 imbalance 배수 - 깊을수록 매수세 약함 반영 (기준 완화)
      --pullback-tier-shallow-imb-mult 1.0
      --pullback-tier-mid-imb-mult 0.75
      --pullback-tier-deep-imb-mult 0.60
      # Tier별 CVD10 배수 - 깊을수록 초기 반등 약함 반영
      --pullback-tier-shallow-cvd10-mult 1.0
      --pullback-tier-mid-cvd10-mult 0.70
      --pullback-tier-deep-cvd10-mult 0.50
      # [2026-04-17] 시동 시 3시간 분봉 백필 (워밍업 제거)
      #   근거: pullback_swing_lookback_sec=10800(3h)이지만 재시작 후 price_ticks가
      #        채워지기까지 3시간 걸려 Deep/Mid tier 눌림목 감지 불가 → 185분봉 선로딩
      #   Semaphore=8: 업비트 market data 10req/s 안전 마진 / ~50 markets → ~3-5초 완료
      #   ticks-per-minute=3: 분당 high/close/low 3포인트 주입 → 3시간 고점·저점 즉시 가시화
      --backfill-lookback-minutes 185
      --backfill-concurrency 8
      --backfill-ticks-per-minute 3
      # [2026-04-17] Coin Profile Adaptive Pullback (Hybrid 3축: 24h rank × 1h ATR × 가격대)
      #   근거: 글로벌 임계값이 Hot 코인 맞춤으로 굳어 저변동 코인 4~7% 눌림목 100% 차단
      #   → 4개 프리셋(COLD_CALM/NORMAL/HOT_VOLATILE/EXTREME)으로 자동 분류 후 per-coin 임계값
      #   롤백: --no-coin-profile-adaptive 로 기존 글로벌 체인 100% 복귀
      --coin-profile-adaptive
      --coin-profile-cache-ttl-sec 60
      # M-of-N 완화: 프로필 없음 fallback. imbalance/cvd10/cvd_slope/pct_change 중 M개 통과
      --pullback-m-of-n-threshold 3
      # 티어 진화(터닝포인트) 감지 — 저점 연속 갱신 + 약세 지속 시 READY 홀드, 반등 확인 후 해제
      --pullback-tier-escalation-hold-max-sec 180
    # [2026-05-02 v3.5.1] C1 임시 비활성 — armed_pass(7건/90s, KAVA gv3 70~75) 후 즉시
    #   pullback_blocked_hour [9,10,11,21,22,23]에 차단되어 진입 0건. v3.5 검증을 위해 시간대
    #   블록을 일시 해제. 24시간 데이터 누적 후 C3(armed_pass 통과 시 시간대 우회) 검토.
    --no-loss-regression-block
    --loss-regression-block-path upbit_agent_v6/config/loss_regression_blocks_manual.json
      --pullback-min-ratio 0.1440
      # [2026-04-10] S0_BASE 제거: 기본 케이스 전체 차단으로 SWING/AH-HA 등 양질 진입 포함 차단됨
      #   ORDER(SWING, ok=True) → pct=0.83%(<1%) → S0_BASE → 차단 사례 확인
      # [2026-04-23] S4_LOW_MOMO 추가: pct_change<=0.63% 또는 imb<8 낮은 모멘텀 진입 차단
      # [2026-04-25] S4_LOW_MOMO 해제: 4/20 수익 거래(CFG+16174, PIEVERSE+11323) 전부 S4였음.
      #   실손실 원인은 S4 자체가 아닌 추격매수(pct60>0.5%)였으며 pct60_max=0.005로 이미 차단.
      #   HOLO -170만원은 CSV 부분청산 버그(실제 +14640원) → S4 차단 근거 소멸.
      # [2026-05-04 v4.0] S4_LOW_MOMO 재차단: C1 후 24h 분석에서 45건 진입 중 40건(89%)이
      #   S4_LOW_MOMO이고 0승 43패 전패. 약신호로 진입한 결과 + V자 반등 시퀀스로 양질 진입 보강.
      --pullback-block-scenarios S5_OVERHEAT,S4_LOW_MOMO,S2_WIDE_SPREAD
      --pullback-max-wait-sec 300
      --no-rvi-ladder
      --pullback-rule-score-gate
      # [2026-04-15] 46 → 55: PLUME(53.1점)/RED(49.3점) 등 저품질 진입 차단
      #   근거: 실측 WIN 최저 rule_score=61.5 / LOSS 최고=79.6(BLAST, 별도 seg 차단)
      #   55점 미만은 명확한 저품질 진입 패턴 → seg model과 이중 차단
      # [2026-04-17] Phase-A probe: 55 → 40 (24h 0건 → 체결 샘플 확보 우선)
      #   rule_score_min이 FSM 통과 후 최종 AND 게이트로 작용 → 샘플 수집 단계에선 하향 필요
      # [2026-04-27] 40 → 50: 실거래 분석(04/26~27 N=26) 결과 rule<50 구간 승률 40% vs rule≥50 승률 62%
      #   차단 대상: MASK(40), ZBT(42/43), API3(44), INJ(47), ENSO(49) 등 주요 손실 패턴
      --pullback-rule-score-min 50
      # [2026-04-27] Deep 티어 전용 rule_score 강화 게이트
      #   Deep(낙폭 12%+) 진입은 SL이 크므로(-4%) 고품질 진입만 허용.
      #   데이터 분석: Deep 손실 케이스 MASK(rule=40), API3(rule=44) → rule<50 전패.
      #   성공 케이스: ZBT(rule=70), THETA(rule=54) → rule≥54 승리.
      #   설정값 50: AWE(rule=45 WIN) 일부 누락 감수, 저품질 Deep 차단 우선.
      --pullback-deep-rule-score-min 50
      # [2026-04-30 v5] 황금 진입점 9성 복합 게이트 (min=4/9)
      #   ★1 RVI 0.3~2.0(절대값) / ★2 CVD_KRW>=3M / ★3 depth>=5%
      #   ★4 rule>=60 / ★5 pct>=0.0(양수 반등) / ★6 intra_rvi<8.0
      #   ★7 pa>0.00005 / ★8 cvd_slope>=10000 / ★9 segment>=0.0
      #   [변경] RVI 상한선 2.0 추가(과열 진입 차단), mandatory 제거(자연 OR 로직으로)
      #   [변경] min 5→4, cvd_krw 5M→3M (100원 이하 코인 과도 차단 해소)
      #   [신규] RVI 프로필별 override(coin_profile.py), Relative CVD/PA/slope 활성화
      #   ratio>=0.99 시 -1점 패널티 / 하드게이트: depth<4% 즉시 차단
      #   [2026-04-30] depth 재조정: 실측 최대 7.84%로 8% 하드게이트가 전체 차단 중
      #     → hard-min 8%→4%, depth-min(★3) 9%→5% 완화. 품질은 CVD확인+near_high+RVI+골든스코어로 보장
      # [2026-05-06 G4] --golden-score-min 4 는 args 최상단으로 이동됨 (중복 제거)
      --golden-score-rvi-min 0.3
      --golden-score-cvd-krw-min 3000000
      --golden-score-depth-min 0.05
      --golden-score-rule-min 60.0
      --golden-score-pct-min 0.0
      --golden-score-intra-rvi-max 8.0
      --golden-score-pa-min 0.00005
      --golden-score-cvd-slope-min 10000
      --golden-score-segment-min 0.0
      --golden-score-depth-hard-min 0.04
      --golden-score-ratio-penalty
      --golden-score-ratio-threshold 0.99
      # [2026-04-30 Phase2] RVI 상한: 2.0 초과는 과열 진입 차단 (CoinProfile이 있으면 프로필값 우선)
      --golden-score-rvi-max 2.0
      # [2026-04-30 Phase2] 연속 SL 쿨다운: 동일 코인 2회 연속 손절 시 4시간 재진입 차단
      --market-sl-streak-cooldown
      --market-sl-streak-count 2
      --market-sl-streak-cooldown-sec 14400
      # [2026-04-30 Phase2] 24h 급락 코인 필터: -10% 이하 코인은 golden_min +1 (0=차단 대신 완화 선택)
      --market-crash-coin-24h-pct -0.10
      --market-crash-coin-golden-bump 1
      # [2026-04-30 Phase2] price_bottom CVD 확인: cvd_10s < 25000이면 노이즈 반등으로 처리
      --pullback-price-bottom-cvd-confirm-min 25000
      # [2026-04-30 Phase3] Relative 지표 — 히스토리 20개 쌓이면 자동 활성, 미만이면 절대값 fallback
      #   CVD: 코인 평균 CVD 대비 1.5배 이상 매수세 (OR cvd_krw>=3M)
      --golden-score-cvd-relative-min 1.5
      #   PA: 코인 평균 PA 대비 1.0배 이상 (OR pa>0.00005)
      --golden-score-pa-relative-min 1.0
      #   CVD slope: 코인 평균 slope 대비 1.5배 이상 (OR slope>=10000)
      --golden-score-slope-relative-min 1.5
      # [2026-05-04 v4.0] 1800s(30분) → 3600s(1h): KNC 9건/24h, KAVA 5건/24h 등
      #   동일 종목 반복 진입 패턴이 누적 손실 키움 → 1시간 cooldown으로 클러스터 진입 방지
      --market-reentry-cooldown-sec 3600
      --market-daily-entry-limit 3
      --market-daily-limit-golden-bump 1
      --market-hotcoin-24h-pct 0.30
      --market-hotcoin-golden-bump 1
      --segment-insights
      --segment-insights-path upbit_agent_v6/logs/segment_feature_insights.json
      --segment-insights-max-boost 8
      --segment-model-gate
      --segment-model-gate-mode soft
      --segment-model-path upbit_agent_v6/logs/segment_model.pkl
      --segment-model-threshold 0.38
      --segment-model-allowed-triggers pullback
      # [2026-04-15] soft_block 0.30→0.50: BLAST(seg=0.472) 등 하위 seg score 차단 강화
      #   근거: 실측 WIN seg_score=0.849/0.872 vs LOSS=0.472/0.780/0.794 → 0.50 미만 전패
      #   size 구간 재조정: [0.50~0.70) → 포지션 70%, [0.70~0.85) → 포지션 85%, ≥0.85 전량
      # [2026-04-17] Phase-A probe: 0.50 → 0.30 (체결 샘플 확보 우선)
      #   seg_model 차단이 rule_score와 이중 AND로 작용 → 낮은 seg score 진입도 일시 허용
      --segment-model-soft-block-threshold 0.30
      --segment-model-size-low-threshold 0.70
      --segment-model-size-mid-threshold 0.85
      --segment-model-size-low-mult 0.70
      --segment-model-size-mid-mult 0.85
      --segment-model-rollback
      --ai-gate
      --no-ai-gate-shadow-only
      --ai-gate-model-path upbit_agent_v6/logs/ml_entry_model.pkl
      # [2026-03-25] 0.38 → 0.25 완화 (6,156건이 AI gate에서 전량 차단됨 확인)
      # [2026-03-28] 0.25 → 0.35 상향 (모델 AUC=0.679, t=0.35 WR=22% coverage=65.5%)
      # [2026-04-01] 0.35 → 0.30 완화 (모델 추천값 0.3253 반영, coverage 2.7%→83% 회복)
      # context-adjust 제거: threshold-add(+0.02x2)로 실효 임계값이 더 높아지는 문제
      # [2026-04-09] 0.30 → 0.25: 수정 후 pullback 승률 75%, AI gate 과다 차단 해소
      # [2026-04-10] 0.25 → 0.001: 모델 학습 데이터 126건으로 극소 (재시작 후 신규 거래 0건)
      #   → score≈0 부여로 ok=True 신호 전부 차단됨. 새 CFG필터가 품질 게이트 대신 수행.
      #   데이터 50건+ 축적 후 모델 재학습 및 threshold 재상향 예정
      --ai-gate-threshold 0.001
      --ai-gate-allowed-triggers pullback
      --no-ai-gate-context-adjust
      --no-breakout-block-on-stale-trade
      # SC10: 2026-03-23 성과 저조 + 반복매수 버그로 실거래 비활성화
      # 재활성화 조건: shadow WR≥45%, EV≥100원/건, n≥50 달성 후 검토
      # --sc10
      # --sc10-ai-gate
      # --sc10-ai-gate-threshold 0.40
      # --sc10-mtf-refresh-interval-sec 60
    )
  fi

  echo "[run_balanced] mode=${MODE} profile=${PROFILE}" >&2
  /opt/homebrew/Caskroom/miniconda/base/envs/Investment_agent/bin/python main.py "${args[@]}"
}

run_monitor() {
  cd "$ROOT_DIR"
  # [2026-04-18] 청산 구조 개편: 티어별 고정 TP/SL (부분청산 제거, ATR 비활성화)
  # - Shallow: TP 0.8% / SL 0.8% / 20분
  # - Mid:     TP 1.5% / SL 1.2% / 45분  [2026-04-27] trailing_start 0.4%, stop 0.25%
  # - Deep:    TP 4.0% / SL 2.5% / 3시간  [2026-04-27] deep SL 4%→2.5%
  # NOTE: 주석을 env var 인라인 블록 밖(위)에 위치 - 백슬래시 연속 내 주석은 env 전달 불가 버그
  UPBIT_MONITOR_ATR_ENABLED=false \
  UPBIT_MONITOR_ATR_STOP_MULT=1.6 \
  UPBIT_MONITOR_MAX_DYNAMIC_SL_PCT=0.050 \
  UPBIT_MONITOR_ATR_TRAIL_START_MULT=2.0 \
  UPBIT_MONITOR_ATR_TRAIL_STOP_MULT=1.5 \
  UPBIT_MONITOR_TRAILING_ENABLED=true \
  UPBIT_MONITOR_EXIT_ORDER_MODE=market \
  UPBIT_MONITOR_CANCEL_OPEN_ASK_BEFORE_SELL=true \
  UPBIT_MONITOR_TIME_STOP_ENABLED=true \
  UPBIT_MONITOR_TIME_STOP_MAX_HOLD_SEC=2700 \
  UPBIT_MONITOR_TIME_STOP_MAX_PNL_PCT=0.010 \
  UPBIT_MONITOR_USE_TRIGGER_EXIT_PROFILE=true \
  UPBIT_MONITOR_BREAKOUT_TP_PCT=0.008 \
  UPBIT_MONITOR_BREAKOUT_SL_PCT=0.008 \
  UPBIT_MONITOR_BREAKOUT_TRAIL_START_PCT=0.011 \
  UPBIT_MONITOR_BREAKOUT_TRAIL_STOP_PCT=0.003 \
  UPBIT_MONITOR_BREAKOUT_TIME_STOP_MAX_HOLD_SEC=600 \
  UPBIT_MONITOR_BREAKOUT_TIME_STOP_MAX_PNL_PCT=0.004 \
  UPBIT_MONITOR_PULLBACK_TP_PCT=0.010 \
  UPBIT_MONITOR_PULLBACK_SL_PCT=0.005 \
  UPBIT_MONITOR_PULLBACK_TRAIL_START_PCT=0.005 \
  UPBIT_MONITOR_PULLBACK_TRAIL_STOP_PCT=0.003 \
  UPBIT_MONITOR_PULLBACK_TIME_STOP_MAX_HOLD_SEC=300 \
  UPBIT_MONITOR_PULLBACK_TIME_STOP_MAX_PNL_PCT=0.003 \
  UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_ENABLED=true \
  UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_PCT=0.004 \
  UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_RATIO=0.50 \
  UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_FULL_CLOSE=false \
  UPBIT_MONITOR_PULLBACK_POST_PARTIAL_STOP_PCT=-0.001 \
  UPBIT_MONITOR_PULLBACK_POST_PARTIAL_TRAIL_STOP_PCT=0.002 \
  UPBIT_MONITOR_PULLBACK_TINY_TP_PCT=0.004 \
  UPBIT_MONITOR_PULLBACK_TINY_SL_PCT=0.003 \
  UPBIT_MONITOR_PULLBACK_TINY_TIME_STOP=600 \
  UPBIT_MONITOR_PULLBACK_MINI_TP_PCT=0.004 \
  UPBIT_MONITOR_PULLBACK_MINI_SL_PCT=0.003 \
  UPBIT_MONITOR_PULLBACK_MINI_TIME_STOP=600 \
  UPBIT_MONITOR_PULLBACK_SHALLOW_TP_PCT=0.006 \
  UPBIT_MONITOR_PULLBACK_SHALLOW_SL_PCT=0.004 \
  UPBIT_MONITOR_PULLBACK_SHALLOW_TIME_STOP=900 \
  UPBIT_MONITOR_PULLBACK_MID_TP_PCT=0.010 \
  UPBIT_MONITOR_PULLBACK_MID_SL_PCT=0.006 \
  UPBIT_MONITOR_PULLBACK_MID_TIME_STOP=1500 \
  UPBIT_MONITOR_PULLBACK_DEEP_TP_PCT=0.015 \
  UPBIT_MONITOR_PULLBACK_DEEP_SL_PCT=0.008 \
  UPBIT_MONITOR_PULLBACK_DEEP_TIME_STOP=2400 \
  UPBIT_MONITOR_FEE_RATE=0.0005 \
  UPBIT_MONITOR_SC10_TP_PCT=0.0156 \
  UPBIT_MONITOR_SC10_SL_PCT=0.012 \
  UPBIT_MONITOR_SC10_TRAIL_START_PCT=0.008 \
  UPBIT_MONITOR_SC10_TRAIL_STOP_PCT=0.006 \
  UPBIT_MONITOR_SC10_TIME_STOP_MAX_HOLD_SEC=1080 \
  UPBIT_MONITOR_SC10_TIME_STOP_MAX_PNL_PCT=0.008 \
  UPBIT_MONITOR_TP_EXIT_MODE=limit \
  UPBIT_MONITOR_TP_LIMIT_TIMEOUT_SEC=2 \
  UPBIT_MONITOR_SL_EXIT_MODE=limit \
  UPBIT_MONITOR_SL_LIMIT_TIMEOUT_SEC=3 \
  UPBIT_MONITOR_PARTIAL_EXIT_MODE=limit \
  UPBIT_MONITOR_PARTIAL_LIMIT_TIMEOUT_SEC=2 \
  UPBIT_MONITOR_SKIP_UNKNOWN_POSITIONS=true \
  UPBIT_MONITOR_ENTRY_PROTECTION_SEC=0 \
  UPBIT_MONITOR_ENTRY_PROTECTION_SL_MULT=0.5 \
  UPBIT_MONITOR_PEAK_TOO_FAST_ENABLED=true \
  UPBIT_MONITOR_PEAK_TOO_FAST_CHECK_SEC=30 \
  UPBIT_MONITOR_PEAK_TOO_FAST_MIN_PNL=0.0005 \
  /opt/homebrew/Caskroom/miniconda/base/envs/Investment_agent/bin/python Monitoring_agent/monitor.py
# [2026-04-25] UPBIT_MONITOR_SKIP_UNKNOWN_POSITIONS=true: loop_latency 구간 잔존 포지션 오인식 방어
#   15초 grace period 내 trades.jsonl에 없으면 skip → 경과 후에도 없으면 이번 세션 외 포지션 제외
# [2026-04-27] UPBIT_MONITOR_ENTRY_PROTECTION_SEC=0: 진입 직후 타이트 SL 보호구간 (0=비활성)
#   활성화 예: ENTRY_PROTECTION_SEC=120 (2분) + ENTRY_PROTECTION_SL_MULT=0.5 (SL 절반)
#   pullback_mid 기준: -1.8% → -0.9%. 진입 직후 역방향 급락 시 조기 손절 보호.
}

agent_supervisor() {
  # [2026-04-27] 에이전트 자동 재시작 루프
  #   에이전트 크래시(비정상 종료) 시 5초 후 자동 재시작.
  #   SIGINT(130)/SIGTERM(143)/SIGHUP(129) 수신 시에는 재시작하지 않고 종료.
  #   AVNT 04:16 사례: ZBT 진입 직후 크래시 → 7시간 다운타임 + trades.jsonl 누락.
  while true; do
    run_agent
    local code=$?
    if [[ $code -eq 130 || $code -eq 143 || $code -eq 129 || $code -eq 0 ]]; then
      echo "[run_balanced] agent stopped (code=${code}), exiting." >&2
      break
    fi
    echo "[run_balanced] agent crashed (code=${code}), restarting in 5s..." >&2
    sleep 5
  done
}

case "$MODE" in
  agent)
    agent_supervisor
    ;;
  monitor)
    run_monitor
    ;;
  both)
    monitor_supervisor() {
      while true; do
        run_monitor
        local code=$?
        echo "[run_balanced] monitor exited(code=${code}), restarting in 2s..." >&2
        sleep 2
      done
    }
    stop_monitor() {
      if [[ -z "${MONITOR_PID:-}" ]]; then
        return
      fi
      # 1) Graceful stop
      kill -TERM "$MONITOR_PID" >/dev/null 2>&1 || true
      # 2) Wait briefly
      for _ in {1..20}; do
        if ! kill -0 "$MONITOR_PID" >/dev/null 2>&1; then
          break
        fi
        sleep 0.1
      done
      # 3) Force stop if still alive
      if kill -0 "$MONITOR_PID" >/dev/null 2>&1; then
        kill -KILL "$MONITOR_PID" >/dev/null 2>&1 || true
      fi
      wait "$MONITOR_PID" >/dev/null 2>&1 || true
      # Fallback: clean up any stray monitor process from prior sessions.
      pkill -TERM -f "Monitoring_agent/monitor.py" >/dev/null 2>&1 || true
    }

    cleanup() {
      stop_monitor
    }
    monitor_supervisor &
    MONITOR_PID=$!
    trap cleanup EXIT TERM HUP QUIT
    trap 'cleanup; exit 130' INT
    agent_supervisor
    ;;
  *)
    echo "Usage: $0 [agent|monitor|both] [balanced|pullback_heavy|probe]"
    exit 1
    ;;
esac

