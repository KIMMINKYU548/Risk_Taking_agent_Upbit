# SC14: Pre-Spike Early Prediction Entry 전략 설계서
> 작성일: 2026-03-24  
> 목표: 스파이크 **이후** 고점 추격 매수의 구조적 한계 극복 → 스파이크 **직전/초기** 진입으로 수익 극대화

---

## 1. 현재 전략의 구조적 실패 분석

```
[현재 흐름]
  거래량 폭발 (스파이크)
    → 가격 +5~10% 급등
      → ARM
        → pullback 대기 (평균 16.7%만 되돌림)
          → 진입 (고점의 83% 위치)
            → TP 1.2% 도달하려면 신고점 경신 필요 → 실패 → SL

[핵심 문제]
- 스파이크 발생 후 진입 → 이미 모멘텀 소진 상태
- pullback_ratio 평균 16.7% → 사실상 고점 매수
- 진입 직전 pct60s 평균 0.91% → 아직 상승 중 (열기 남아있지만 꺾일 시점)
```

---

## 2. 전략 개요: SC14_PRE_SPIKE_ENTRY

### 핵심 철학
> "스파이크가 **시작되는 순간**을 포착하여 폭발 직전에 진입,  
>  스파이크 수익의 60~80%를 획득 후 조기 청산"

```
[새로운 흐름]
  조용한 축적 신호 감지
    → 스파이크 초기 점화 감지
      → 즉시 진입 (가격 아직 낮음)
        → 스파이크 발생 (+2~5%)
          → TP 1.5% 달성 → 청산
```

---

## 3. 진입 신호 체계 (3단계 필터)

### Phase 1 — Quiet Accumulation (조용한 축적 감지)
> 스파이크 이전 "세력이 슬며시 모으는" 구간 포착

| 피처 | 조건 | 의미 |
|------|------|------|
| `rvi` | 1.0 ~ 4.0 | 거래량 서서히 증가 중 (폭발 전 징조) |
| `cvd_slope_30s` | > 0.0 (양수) | 최근 30초 CVD 기울기 상승 (매수 압력 축적) |
| `pct_change_60s` | 0.003 ~ 0.009 | 완만한 상승 (급등 전 워밍업) |
| `trade_imbalance` | 3.0 ~ 15.0 | 매수 체결 우세 (하지만 과열은 아님) |
| `obp` | ≥ 0.60 | 호가창 매수 압력 우세 |

**의미:** 아직 RVI가 크게 튀지 않았지만, CVD가 양전환하고 거래량이 서서히 증가 → "불이 붙기 직전"

### Phase 2 — Early Ignition (초기 점화 감지)
> 스파이크가 막 시작되는 신호

| 피처 | 조건 | 의미 |
|------|------|------|
| `intra_rvi_projected` | ≥ 5.0 | 현재 분봉 내 RVI 급등 예측 |
| `cvd_10s` | > 0.0 | 최근 10초 누적 매수량 양수 |
| `spread_pct` | ≤ 0.006 | 호가 스프레드 좁음 (유동성 충분) |
| `pa` | ≥ 0.00008 | 가격 가속도 양수 |

### Phase 3 — Market Context Gate (시장 맥락 필터)
> 전체 시장 방향이 우호적인지 확인

| 피처 | 조건 | 의미 |
|------|------|------|
| `btc_pct_1h` | ≥ -0.01 (BTC 1시간 -1% 이상) | BTC 급락 중이면 진입 금지 |
| `market_up_ratio` | ≥ 0.40 | 전체 마켓 40% 이상 상승 중 |
| `pct_change_24h` | ≥ -0.05 | 24시간 기준 -5% 이상 (급락 종목 제외) |
| `mtf_cache_age_sec` | ≤ 300 | MTF 데이터 5분 이내 (최신 정보) |

### Phase 4 — AI Gate (최종 AI 필터)
> 학습된 모델의 최종 승인

| 조건 | 값 |
|------|-----|
| AI score | ≥ 0.50 (초기) → 데이터 누적 후 0.55로 상향 |
| 모델 피처 | 위 Phase 1~3 피처 전부 포함 |

---

## 4. 진입/청산 파라미터

```yaml
entry:
  tp_pct: 0.015       # 1.5% 수익 목표 (스파이크 수익 일부)
  sl_pct: 0.008       # -0.8% 손실 한계 (타이트)
  max_hold_sec: 480   # 8분 최대 보유
  cooldown_sec: 180   # 종목당 3분 쿨다운

# 승률 기대: 45~55%
# 기대 PnL (EV): tp_pct × WR - sl_pct × (1-WR)
#   = 0.015 × 0.50 - 0.008 × 0.50 = +0.0035 (양의 기대값)
#   WR ≥ 35%만 되어도 EV 양수: 0.015×0.35 - 0.008×0.65 = +0.00005
```

---

## 5. 기존 전략과의 차이점

| 항목 | 기존 SC01 Pullback | 신규 SC14 Pre-Spike |
|------|-------------------|---------------------|
| 진입 타이밍 | 스파이크 **이후** pullback | 스파이크 **직전/초기** |
| 가격 위치 | 고점의 ~83% | 스파이크 시작 직전 |
| TP 목표 | 1.2% | 1.5% |
| SL 기준 | -1.5% | -0.8% (타이트) |
| 진입 조건 | pullback_ratio ≥ 0.04 | CVD 양전환 + intra_rvi 급등 징조 |
| AI 피처 | pullback 관련 | 사전 축적 신호 |
| 리스크 | 고점 추격 | 오신호 시 빠른 손절 |

---

## 6. 구현 계획 (단계별)

### Step 1: Shadow 데이터 수집 (1~2일)
- `shadow_trader_daemon.py`에 SC14 시나리오 추가
- 새 피처 수집: `cvd_slope_30s`, `cvd_10s`, `intra_rvi_projected`는 이미 있음
- 추가 필요 피처: `vol_accel_30s` (30초 거래량 가속도), `rvi_trend_3tick` (최근 3틱 RVI 추세)
- shadow 데이터 최소 100건 누적 목표

### Step 2: 성과 검증 (shadow 100건 이상)
- 승률(WR) ≥ 40% → Step 3 진행
- EV > 0 → Step 3 진행
- 미달 시 파라미터 자동 튜닝 (AutoTuner 활용)

### Step 3: 실거래 채널 추가 (검증 후)
- `main_agent.py`에 SC14 독립 진입 채널 추가
- `monitor.py`에 SC14 청산 프로파일 추가
- 초기 자금: 소규모 (5만원 per 진입)

### Step 4: AI 모델 강화
- SC14 진입 피처를 `build_ml_dataset.py`에 포함
- Pre-Spike 특화 피처를 AI 모델 학습에 반영
- CT daemon에서 SC14 데이터 학습 자동화

---

## 7. 신규 피처 정의

### 기존 인프라에서 이미 수집 중 (재활용)
| 피처명 | 수집 위치 | 값 |
|--------|----------|-----|
| `cvd_slope_30s` | SignalService | 30초 CVD 기울기 |
| `cvd_10s` | SignalService | 10초 누적 매수량 |
| `intra_rvi_projected` | SignalService | 분봉 내 RVI 예측 |
| `btc_pct_1h` | MTF Cache | BTC 1시간 변동률 |
| `market_up_ratio` | shadow_trader | 전체 마켓 상승 비율 |
| `pa` | SignalService | 가격 가속도 |
| `obp` | SignalService | 호가 매수 압력 비율 |

### 신규 수집 필요
| 피처명 | 계산 방법 | 의미 |
|--------|----------|------|
| `vol_accel_30s` | (vol_10s - vol_10s_prev) / vol_10s_prev | 최근 30초 거래량 가속도 |
| `rvi_tick_trend` | (rvi_now - rvi_3tick_ago) / 3 | 최근 3틱 RVI 변화 기울기 |
| `price_range_5m` | (high_5m - low_5m) / low_5m | 5분 가격 레인지 (변동성) |

---

## 8. 위험 관리

### 진입 금지 조건 (Hard Filter)
```python
# 절대 진입 금지
- 현재 가격이 5분 고점 ≥ 95%  →  이미 고점 근처 (pullback 전략의 실수 반복 방지)
- btc_pct_1h < -0.02           →  BTC 2% 이상 하락 중
- market_up_ratio < 0.35       →  전체 시장 65% 이상 하락 중
- spread_pct > 0.008           →  스프레드 너무 넓음 (슬리피지 위험)
- rvi > 6.0                    →  이미 스파이크 발생 중 (너무 늦음)
```

### 연속 손실 쿨다운
```python
- 3연속 SL 발생 시 → 30분 거래 중단 (loss_cooldown 적용)
```

---

## 9. 성공 지표 (KPI)

| 지표 | 목표값 | 측정 방법 |
|------|--------|----------|
| shadow WR | ≥ 40% | shadow_entry_dataset.csv |
| shadow EV | > 0 | avg pnl × n |
| 실거래 WR | ≥ 42% | trades.jsonl |
| 실거래 EV per trade | > +50원 | trades.jsonl |
| 평균 보유시간 | ≤ 300초 | monitor 로그 |
| AI AUC (SC14 포함) | ≥ 0.65 | ml_entry_model_report.json |

---

## 10. 구현 To-Do (세분화)

### 🔧 Phase A: Shadow 시나리오 추가 (즉시)
- [ ] `shadow_trader_daemon.py`: `_make_scenario_defs()`에 SC14 추가
- [ ] `shadow_trader_daemon.py`: `_check_scenario_entry()`에 `SC14` 진입 로직 추가
- [ ] `shadow_trader_daemon.py`: `SHADOW_CSV_FIELDS`에 `rvi_tick_trend`, `vol_accel_30s` 추가
- [ ] `shadow_trader_daemon.py`: `quick_features`에 신규 피처 계산 및 추가
- [ ] shadow daemon 재시작 → 데이터 수집 시작

### 🧠 Phase B: AI 모델 피처 강화 (Shadow 데이터 50건 이상 후)
- [ ] `build_ml_dataset.py`: SC14 진입 레코드 포함 처리
- [ ] Pre-Spike 특화 피처 AI 학습에 반영
- [ ] CT daemon 자동 재학습으로 모델 업그레이드

### 🚀 Phase C: 실거래 채널 추가 (Shadow WR ≥ 40% 확인 후)
- [ ] `settings.py`: SC14 관련 파라미터 추가
- [ ] `main_agent.py`: SC14 독립 진입 채널 구현
- [ ] `monitor.py`: SC14 청산 프로파일 추가 (TP=1.5%, SL=-0.8%)
- [ ] `run_balanced.sh`: SC14 파라미터 적용
- [ ] 에이전트 재시작 → 실거래 검증

### 📊 Phase D: 자동 최적화 (실거래 30건 이상 후)
- [ ] `sc10_propagator.py` 참고하여 `sc14_propagator.py` 구현
- [ ] CT daemon에 SC14 데이터 처리 로직 추가
- [ ] AutoTuner가 SC14 파라미터 자동 변형 (T/W variants 생성)
