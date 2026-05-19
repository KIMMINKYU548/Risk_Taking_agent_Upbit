# Upbit 에이전트 수익성 피벗 설계서 (CTO Review + 실행 설계)

## 1. 결론 요약

제안한 방향은 타당하며, 현재 시스템의 병목(가짜 돌파 추격, 슬리피지, 허수 호가 의존)을 정확히 찌르고 있다.  
특히 아래 3가지는 **즉시 적용 가치가 높다**.

- `Breakout Chase -> Pullback Entry` 전환
- `OBP 보조화 + CVD(체결 델타)` 주신호화
- `시장가/IOC 편향 -> 지정가 우선(짧은 타임아웃 후 추격)` 전환

현재 코드베이스는 비동기/상태관리/로그 체계가 이미 준비되어 있으므로, 전략 레이어와 실행 레이어를 중심으로 단계적 교체가 가능하다.

---

## 2. 현 전략의 실패 원인 진단

## 2.1 시장 미스매치

- 현재 로직은 스파이크 직후 추격 성향이 강함.
- 업비트 잡알트 구간에서는 순간 펌프 후 즉시 덤프가 빈번.
- 결과적으로 진입 직후 역행으로 `-1%` 손절이 빈발.

## 2.2 체결 구조 문제

- 급등 시점 IOC/시장가는 체결 품질이 나쁨.
- 고점 체결 + 스프레드 확장 + 수수료로 기대값 악화.

## 2.3 지표 신뢰도 문제

- 호가 잔량 기반 OBP는 spoofing 내성이 낮음.
- 반면 체결 기반 흐름(CVD)은 상대적으로 조작 난도가 높고 정보력이 큼.

---

## 3. 피벗 목표 (KPI)

- 1차 목표: 승률 12.5% -> 30% 이상
- 2차 목표: 기대값(거래당 EV) 양수 전환
- 3차 목표: 최대 연속손실/일손실 축소

권장 추적 지표:

- `win_rate`
- `avg_win / avg_loss` (손익비)
- `EV = win_rate * avg_win - lose_rate * avg_loss`
- `max_consecutive_losses`
- `slippage_bps` (진입/청산)

---

## 4. 전략 피벗 상세 설계

## 4.1 전략 A: Pullback Sniper (핵심)

### 개념

스파이크를 진입 신호로 쓰지 않고, **관찰 시작 신호**로만 사용.  
진입은 눌림 + 지지 확인 이후에만 수행.

### 상태 머신

- `IDLE`: 평시
- `SPIKE_DETECTED`: 급등 감지, 고점 추적
- `PULLBACK_WAIT`: 눌림 구간 진입 대기
- `READY_TO_ENTER`: 지지 확인 완료
- `ENTERED`: 진입 후 포지션 관리
- `INVALIDATED`: 패턴 무효화(시간 초과/저점 이탈)

### 진입 로직 (초안)

1. 스파이크 감지:
   - `pct_change_60s >= spike_arm_change_min_pct`
   - `rvi >= spike_arm_rvi_min`
   - `trade_imbalance >= spike_arm_trade_imbalance_min`
2. 고점 확정 및 눌림 구간 산출:
   - `pullback_zone = [high - 0.5*leg, high - 0.382*leg]` 또는 단순 `-1.2% ~ -2.0%`
3. 지지 확인:
   - 가격이 눌림 구간 내에서 저점 갱신 중단
   - CVD가 10~30초 양전환 또는 기울기 증가
   - 체결량 감소(볼륨 드라이업) + 매수 체결 재유입
4. 지정가 진입:
   - 최우선 매수호가(`best bid`) 또는 1틱 상단 지정가
   - 2~3초 미체결 시 취소 후 재평가 (무조건 추격 금지)

### 기대 효과

- 추격 매수 감소
- 손절 폭 축소, 손익비 개선
- 승률/EV 동시 개선 가능

---

## 4.2 전략 B: CVD-First Signal (OBP 보조화)

### CVD 정의

- `CVD(t) = Σ(aggressive_buy_volume - aggressive_sell_volume)` over rolling window
- 업비트 trade 채널의 `ask_bid`, `trade_volume` 활용

### 신호화 규칙

- `cvd_10s`, `cvd_30s`, `cvd_60s` 3개 창 계산
- 진입 필수 조건 예시:
  - `cvd_10s > cvd_10s_min`
  - `cvd_slope_10s > 0`
  - 가격 횡보/완만상승 중 CVD 선행 급등

### OBP 역할 변경

- 기존: 진입 필수 게이트
- 변경: 보조 가점/감점 (필수 아님)

---

## 4.3 전략 C: 섹터/짝꿍 (Leader-Laggard)

### 개념

선행 급등 리더를 추격하지 않고, 동일 섹터 후행 종목 진입.

### 구현 방식

- 정적 맵 + 점진적 동적 군집화 병행
- 예: BTC 생태계, AI, RWA 등
- 트리거:
  - 리더 1분 수익률 급등 + CVD 강세
  - 래가드 미상승/저상승 + 유동성 충족

### 리스크

- 테마 맵 품질이 낮으면 오탐 증가
- 초기에는 소규모 자금/가중치 낮게 적용 권장

---

## 5. 주문 실행 레이어 개선

## 5.1 지정가 우선 실행

- 기본: `best_bid` 지정가
- TTL: 2~3초
- 미체결 시:
  - 조건 유지 + 스프레드 정상 -> 1회 재호가
  - 조건 약화 -> 취소/포기
  - 강한 재돌파 + CVD 강화 시에만 제한적 추격

## 5.2 체결 품질 지표 로그

- `intended_price`, `filled_price`, `slippage_bps`
- `time_to_fill_ms`, `cancel_count`
- 종목/시간대별 체결 품질 리포트 생성

---

## 6. 손절/익절 재설계

질문한 `+1.5% / -1%`는 고정값으로는 권장하지 않음.  
대신 **변동성 기반 동적 규칙**으로 전환.

권장:

- 초기 손절: `max(구조적 저점 이탈, k * ATR_1m)` (k: 0.8~1.2)
- 분할익절:
  - +1.0~1.4% 구간 30~50% 익절
  - 잔여는 트레일링
- 트레일링:
  - 고점 대비 `0.8%~1.5%` (변동성 연동)

---

## 7. 코드 반영 설계 (파일별)

## 7.1 `upbit_agent_v6/models.py`

- `MarketState` 확장:
  - `signal_state`
  - `spike_start_ts`, `spike_low`, `spike_high`
  - `pullback_low`, `pullback_high`
  - `cvd_window` 관련 캐시

## 7.2 `upbit_agent_v6/core/calculator.py`

- 추가:
  - `compute_cvd(recent_trades, window_sec)`
  - `compute_cvd_slope(...)`
  - `compute_pullback_ratio(...)`

## 7.3 `upbit_agent_v6/services/signal_service.py`

- `entry_reason` 체계 확장:
  - `state_idle`, `waiting_pullback`, `pullback_not_ready`,
    `cvd_weak`, `support_not_confirmed`, `limit_queue_wait` 등
- 상태 머신 기반 `evaluate_signal_state(market, state, settings)`

## 7.4 `upbit_agent_v6/execution/order_manager.py`

- `place_limit_with_timeout(...)` 추가
- `IOC-like`를 보조 경로로 격하

## 7.5 `upbit_agent_v6/main_agent.py`

- 기존 spike arm/confirm과 병행 실험 가능하도록 feature flag 도입:
  - `strategy_mode = breakout | pullback | hybrid`
- 스캔/진입/미체결 이유 로그를 전략 모드별로 분리

## 7.6 `upbit_agent_v6/config/settings.py`

- 신규 파라미터:
  - `cvd_window_short_sec`, `cvd_window_long_sec`
  - `cvd_min`, `cvd_slope_min`
  - `pullback_min_ratio`, `pullback_max_ratio`
  - `limit_order_ttl_sec`, `limit_retry_count`
  - `strategy_mode`

---

## 8. 롤아웃 계획 (안전 우선)

## Phase 0: 계측 강화 (1일)

- 체결 품질, CVD, 상태 머신 전이 로그만 추가
- 실거래는 기존 로직 유지

## Phase 1: Hybrid A/B (2~3일)

- 진입 70% 기존 + 30% Pullback/CVD
- 전략별 KPI 분리 집계

## Phase 2: 비중 전환 (3~5일)

- EV 우세 전략 비중 확대
- 손실 전략 자동 비활성화 룰 적용

## Phase 3: 완전 피벗

- Breakout 추격 비활성화
- Pullback+CVD 중심으로 운영

---

## 9. 운영 리스크 및 방어 장치

- 연속 손실 N회 시 쿨다운
- 일손실 한도 초과 시 자동 중지
- 변동성 폭증/유동성 저하 시간대 포지션 축소
- 모니터링 에이전트 단독 청산 원칙 유지

---

## 10. 즉시 실행 우선순위 (이번 주)

1. `CVD 모듈` 구현 + 로그 추가
2. `Pullback 상태 머신` 최소 버전 적용
3. `지정가 우선 + TTL 취소` 실행 경로 추가
4. `하이브리드 A/B`로 3일 검증 후 파라미터 고정

## 10.1 성과 비교 리포트 실행

Phase 2 이후에는 아래 스크립트로 `breakout` vs `pullback` 성과를 비교한다.

```bash
python scripts/report_entry_trigger_performance.py
```

최근 24시간만 보려면:

```bash
python scripts/report_entry_trigger_performance.py --since-hours 24
```

프리셋 자동 추천:

```bash
python scripts/recommend_preset.py --windows 24,48
```

출력 예시:

- `recommended_preset=balanced`
- `run: ./scripts/run_balanced.sh both`

기본 입력 파일:

- `upbit_agent_v6/logs/decisions.jsonl` (진입 성공 reason: `order_sent:<trigger>`)
- `upbit_agent_v6/logs/trades.jsonl` (fallback: `entry_trigger`)
- `Monitoring_agent/logs/monitor_events.jsonl` (청산 이벤트: `sell_sent`, `pnl_pct`)

출력 지표:

- trigger별 거래 수
- 승률
- 평균 손익(%)
- 평균 이익/평균 손실(%)
- trigger x exit reason 분포

## 10.2 실전 프리셋 (공격/중립/보수)

아래 프리셋은 현재 구현된 기능(`hybrid`, `maker_first`, `ATR 동적 청산`) 기준의 운영 템플릿이다.

### A) 공격형 (신호 포착 우선)

특징:

- Pullback 진입 기회 확대
- 지정가 재호가 적극 사용
- ATR 기반 손절/트레일링 폭을 상대적으로 넓게

메인:

```bash
python main.py \
  --strategy-mode hybrid \
  --entry-order-mode maker_first \
  --maker-first-ttl-sec 1.2 \
  --maker-first-requote-count 2 \
  --maker-first-fallback \
  --maker-first-fallback-max-spread-pct 0.0028 \
  --pullback-min-ratio 0.25 \
  --pullback-max-ratio 0.60 \
  --pullback-confirm-cvd10-min 0.0 \
  --pullback-confirm-cvd-slope-min 0.0
```

모니터:

```bash
UPBIT_MONITOR_ATR_ENABLED=true \
UPBIT_MONITOR_ATR_STOP_MULT=1.2 \
UPBIT_MONITOR_ATR_TRAIL_START_MULT=2.5 \
UPBIT_MONITOR_ATR_TRAIL_STOP_MULT=1.5 \
python Monitoring_agent/monitor.py
```

### B) 중립형 (기본 추천)

특징:

- 체결 품질과 빈도의 균형
- 폴백 스프레드 제한을 중간 강도로 유지

메인:

```bash
python main.py \
  --strategy-mode hybrid \
  --entry-order-mode maker_first \
  --maker-first-ttl-sec 1.5 \
  --maker-first-requote-count 1 \
  --maker-first-fallback \
  --maker-first-fallback-max-spread-pct 0.0025 \
  --pullback-min-ratio 0.30 \
  --pullback-max-ratio 0.55 \
  --pullback-confirm-cvd10-min 0.0 \
  --pullback-confirm-cvd-slope-min 0.0
```

모니터:

```bash
UPBIT_MONITOR_ATR_ENABLED=true \
UPBIT_MONITOR_ATR_STOP_MULT=1.0 \
UPBIT_MONITOR_ATR_TRAIL_START_MULT=2.0 \
UPBIT_MONITOR_ATR_TRAIL_STOP_MULT=1.2 \
python Monitoring_agent/monitor.py
```

### C) 보수형 (노이즈 손절 최소화)

특징:

- 진입 횟수 줄이고 체결 품질 우선
- 무리한 폴백 억제

메인:

```bash
python main.py \
  --strategy-mode hybrid \
  --entry-order-mode maker_first \
  --maker-first-ttl-sec 2.0 \
  --maker-first-requote-count 0 \
  --maker-first-fallback \
  --maker-first-fallback-max-spread-pct 0.0020 \
  --pullback-min-ratio 0.35 \
  --pullback-max-ratio 0.50 \
  --pullback-confirm-cvd10-min 0.0 \
  --pullback-confirm-cvd-slope-min 0.0
```

모니터:

```bash
UPBIT_MONITOR_ATR_ENABLED=true \
UPBIT_MONITOR_ATR_STOP_MULT=0.9 \
UPBIT_MONITOR_ATR_TRAIL_START_MULT=1.8 \
UPBIT_MONITOR_ATR_TRAIL_STOP_MULT=1.0 \
python Monitoring_agent/monitor.py
```

### 공통 검증 루틴 (권장)

1. 24~48시간 수집 후 리포트 실행:

```bash
python scripts/report_entry_trigger_performance.py
```

2. 최소 표본 권장:

- trigger별 체결 20건 이상
- 승률만 보지 말고 `avg_pnl`, `avg_loss`, `stop_loss 비중` 동시 확인

3. 프리셋 선택 기준:

- `avg_pnl`이 양수이고 `avg_loss` 절대값이 안정적인 프리셋 채택

### 원클릭 실행 스크립트

아래 스크립트로 프리셋을 빠르게 실행할 수 있다.

- `scripts/run_aggressive.sh`
- `scripts/run_balanced.sh`
- `scripts/run_conservative.sh`

사용법:

```bash
./scripts/run_balanced.sh both
```

모드:

- `agent`: 메인 에이전트만 실행
- `monitor`: 모니터 에이전트만 실행
- `both`: 모니터를 백그라운드로 띄운 뒤 메인 실행

### 섹터/짝꿍 전략 실행 옵션

기본은 안전하게 비활성 상태이며, 아래 옵션으로 활성화할 수 있다.

```bash
python main.py \
  --strategy-mode hybrid \
  --sector-pair \
  --sector-map-path upbit_agent_v6/config/sector_map.json \
  --sector-leader-min-pct-60s 0.03 \
  --sector-laggard-max-pct-60s 0.012 \
  --sector-pair-cvd10-min 0.0
```

shadow 로그만 보려면(기본):

- `--sector-pair`만 사용

실진입까지 연결하려면:

- `--sector-pair --sector-pair-live`

---

## 11. 최종 평가

제안한 피벗은 단순 아이디어가 아니라, 현재 시스템 구조에서 현실적으로 구현 가능한 **고확률 개선 경로**다.  
핵심은 "신호를 더 많이 만들기"가 아니라, **나쁜 진입을 제거하고 체결 품질을 높여 기대값을 양수로 전환**하는 것이다.

