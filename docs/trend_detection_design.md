# 멀티타임프레임 추세 감지 시스템 설계도
> 마지막 업데이트: 2026-03-06  
> 목적: 점진적·지속적 상승 종목(Gradual Uptrend) 조기 감지 모델 구축  
> 기반: pullback 전략 + 멀티타임프레임 추세 필터의 결합

---

## 0. 배경 및 핵심 아이디어

### 현 시스템의 한계
- 진입 피처가 대부분 1분 이내 단기 지표(RVI, PA, trade_imbalance, pct_change_60s)에 집중
- 종목 자체의 거시적 모멘텀(1h/4h/일봉 흐름)은 전혀 반영되지 않음
- 결과: BARD처럼 일봉 +38% 상승하는 종목도 pullback 진입을 자주 놓침
  - S4_LOW_MOMO 블락 (단기 모멘텀 부족으로 분류)
  - pullback_pa_low, pullback_ratio_too_shallow 등

### 핵심 아이디어
```
단기 pullback 조건(기존) × 중장기 추세 필터(신규) = 고승률 진입
```
- "이미 오른 종목 추격"이 아님
- "지속적으로 우상향 중인 구조"를 사전에 감지해 pullback 진입 시 더 높은 EV 기대
- Shadow Trader가 24시간 실시간으로 이 패턴의 학습 데이터를 자동 생성

---

## 1. 수집할 멀티타임프레임 피처

### 1-1. 가격 변화율 (REST API: /v1/candles/minutes/60 + /v1/candles/days)

| 피처명 | 계산 방법 | Upbit API |
|--------|-----------|-----------|
| `pct_change_1h` | (현재가 - 1h봉 시가) / 1h봉 시가 | `/v1/candles/minutes/60?count=2` |
| `pct_change_4h` | (현재가 - 4h봉 시가) / 4h봉 시가 | `/v1/candles/minutes/240?count=2` |
| `pct_change_24h` | (현재가 - 어제 종가) / 어제 종가 | `/v1/candles/days?count=2` |

### 1-2. 거래량 비율 (모멘텀 강도 측정)

| 피처명 | 계산 방법 | 설명 |
|--------|-----------|------|
| `vol_ratio_1h` | 현재 1h 거래량 / 최근 5개 1h봉 평균 거래량 | >1.5면 거래량 급증 |
| `vol_ratio_4h` | 현재 4h 거래량 / 최근 5개 4h봉 평균 거래량 | 중기 거래량 이상 |

### 1-3. 추세 구조 피처

| 피처명 | 계산 방법 | 설명 |
|--------|-----------|------|
| `is_higher_high_5h` | 최근 5개 1h봉 고점이 우상향 여부 (0/1) | 지속 상승 구조 |
| `trend_slope_5h` | 최근 5개 1h봉 종가 선형회귀 기울기 | 상승 각도 |
| `n_green_candles_5h` | 최근 5개 1h봉 중 양봉 수 (0~5) | 강세 지속성 |

### 1-4. Shadow Trader 기존 피처 (현재도 수집 중)

| 피처명 | 현황 |
|--------|------|
| `rvi` | ✅ 이미 수집 |
| `pa` | ✅ 이미 수집 |
| `pct_change_60s` | ✅ 이미 수집 |
| `trade_imbalance` | ✅ 이미 수집 |
| `pullback_ratio` | ✅ 이미 수집 |
| `spread_pct` | ✅ 이미 수집 |
| `hour_sin`, `hour_cos` | ✅ 이미 수집 |

---

## 2. 구현 아키텍처

```
Shadow Trader Daemon
│
├── WebSocket (실시간 1분 이하)
│   ├── ticker → RVI, PA, pct_change_60s
│   ├── trade  → trade_imbalance
│   └── orderbook → spread_pct, obp
│
└── REST API (주기적 갱신)
    ├── /candles/minutes/1 (60초마다) → minute_volumes (RVI용)  ← 기존
    ├── /candles/minutes/60 (5분마다) → pct_1h, vol_ratio_1h, trend_slope_5h  ← 신규
    ├── /candles/minutes/240 (15분마다) → pct_4h, vol_ratio_4h  ← 신규
    └── /candles/days (30분마다) → pct_change_24h  ← 신규

멀티타임프레임 캐시 (per market)
{
  "pct_change_1h": 0.032,
  "pct_change_4h": 0.087,
  "pct_change_24h": 0.38,
  "vol_ratio_1h": 2.1,
  "vol_ratio_4h": 1.8,
  "is_higher_high_5h": 1,
  "trend_slope_5h": 0.0012,
  "n_green_candles_5h": 4,
}
```

---

## 3. 라벨 설계

### 3-1. 기존 pullback 라벨 (단기)
- TP +2.5% 도달 → label_win = 1
- SL -2.2% 도달 → label_win = 0
- 30분 타임아웃 → label_win = 0

### 3-2. 추가: 추세 지속성 라벨 (신규)
- `label_trend_continue_1h`: 진입 후 1시간 동안 추가 +2% 이상 상승 → 1
- `label_trend_continue_4h`: 진입 후 4시간 동안 추가 +5% 이상 상승 → 1  
- (Shadow Trader의 포지션 타임아웃을 4h까지 연장하는 별도 트랙)

> **Phase 1 (현재)**: 단기 pullback 라벨에 멀티타임프레임 피처만 추가 (label은 동일)  
> **Phase 2**: 추세 지속성 라벨을 별도 모델로 학습

---

## 4. 구현 우선순위 및 체크리스트

### ✅ Phase 0 (완료)
- [x] Shadow Trader 기본 구조 (pullback 시뮬레이션)
- [x] 1분봉 거래량 REST 수집 (minute_volumes)
- [x] WebSocket 버그 수정 (timestamp int, ask_bid 대소문자, acc_trade_volume)

### 🔄 Phase 1 (현재 진행)
- [ ] `shadow_trader_daemon.py`: 멀티타임프레임 캐시 데이터 클래스 추가
- [ ] `shadow_trader_daemon.py`: REST API 호출 함수 `refresh_multitf_cache()` 추가
  - 1시간봉 5개 → pct_1h, vol_ratio_1h, is_higher_high_5h, trend_slope_5h, n_green_candles_5h
  - 4시간봉 2개 → pct_4h, vol_ratio_4h
  - 일봉 2개 → pct_24h
- [ ] `shadow_trader_daemon.py`: `_multitf_refresh_loop()` 백그라운드 태스크 추가 (5분 주기)
- [ ] `shadow_trader_daemon.py`: `_build_features()`에 멀티타임프레임 피처 추가
- [ ] `shadow_trader_daemon.py`: `ShadowConfig`에 멀티타임프레임 파라미터 추가
- [ ] 데이터 수집 검증: 5분 후 `upbit_agent_v6/logs/shadow_entry_dataset.csv` 컬럼 확인

### 📋 Phase 2 (다음 단계)
- [ ] `scripts/train_entry_model_torch.py`: 멀티타임프레임 피처 컬럼 자동 인식
- [ ] `scripts/report_entry_feature_insights.py`: 새 피처 분석 추가 (pct_1h, trend_slope_5h)
- [ ] `scripts/retrain_entry_pipeline.py`: shadow_dataset 자동 merge 검증
- [ ] `scripts/build_ml_dataset.py`: 실제 매수 데이터에도 멀티타임프레임 피처 수집 추가
  - (실제 진입 시점에서 REST API로 1h/4h/일봉 조회하여 저장)

### 📋 Phase 3 (장기)
- [ ] 추세 지속성 라벨 별도 모델 학습 (label_trend_4h)
- [ ] pullback × trend 결합 스코어링: `final_score = pullback_score * trend_score`
- [ ] `main_agent.py`에 trend_gate 통합 (segment_model처럼 gate 추가)
- [ ] 추세 종목 우선 구독 전략 (24h 상승률 상위 종목 가중 구독)

---

## 5. API 호출 비용 분석

| API | 빈도 | 종목수 | 호출/시간 | 제한 |
|-----|------|--------|-----------|------|
| `/candles/minutes/1` | 60초 | 80개 | 4,800 | 10/초 → 80개 = 8초 소요 |
| `/candles/minutes/60` | 5분 | 80개 | 960 | 10/초 → 80개 = 8초 소요 |
| `/candles/minutes/240` | 15분 | 80개 | 320 | 10/초 → 8초 소요 |
| `/candles/days` | 30분 | 80개 | 160 | 10/초 → 8초 소요 |

→ **총 API 부하**: 약 6,240 호출/시간 (Upbit 제한 36,000/시간의 17%)  
→ **안전 범위 내**, 추가 구현 시에도 문제 없음

---

## 6. 기대 효과

| 지표 | 현재 | 기대 (Phase 1 이후 30일) |
|------|------|--------------------------|
| Shadow 학습 데이터 품질 | 단기 지표만 | 추세 맥락 포함 |
| 장기 상승 종목 진입 누락 | 빈번 (BARD 같은 케이스) | 추세 필터로 포착 ↑ |
| AI 예측 정확도 | AUC ~0.60 | AUC 0.63+ 기대 |
| 승률 | ~47% | 50%+ 기대 |
| S4_LOW_MOMO 블락 오작동 | 장기 상승 종목도 블락됨 | 추세 필터로 완화 |

---

## 7. 실행 커맨드 모음

```bash
# Shadow Trader 상태 확인
bash scripts/setup_shadow_trader.sh status

# Shadow Trader 재시작 (Phase 1 코드 적용 후)
bash scripts/setup_shadow_trader.sh stop
bash scripts/setup_shadow_trader.sh start

# 수집된 데이터 확인
python3 -c "
import pandas as pd
df = pd.read_csv('upbit_agent_v6/logs/shadow_entry_dataset.csv')
print(df.shape)
print(df.columns.tolist())
print(df[['pct_change_1h','pct_change_4h','pct_change_24h','trend_slope_5h']].describe())
"

# 멀티타임프레임 피처가 추가된 모델 학습
python scripts/retrain_entry_pipeline.py \
  --shadow-dataset upbit_agent_v6/logs/shadow_entry_dataset.csv

# 현재 메인 에이전트 + 쉐도우 트레이더 동시 실행 확인
bash scripts/setup_shadow_trader.sh status
launchctl print gui/$(id -u)/com.risktaking.entry-retrain.daily | grep state
```

---

## 8. 위험 요소 및 대응

| 위험 | 영향 | 대응 |
|------|------|------|
| REST API rate limit 초과 | 데이터 수집 중단 | 호출 간 sleep 0.1초, 80→60개 종목 제한 |
| 멀티타임프레임 피처가 모두 None | 학습 샘플 감소 | None → 0 fallback 처리, 별도 `has_mtf_data` flag |
| 추세 필터가 너무 강해 진입 감소 | 기회 상실 | Phase 1에서는 피처만 수집 (필터 미적용), Phase 2에서 점진 도입 |
| 캐시 데이터 stale (5분 주기) | 오래된 추세 정보 | 진입 시 캐시 나이(seconds) 함께 기록 |

---

## 9. 파일 변경 이력

| 날짜 | 파일 | 변경 내용 |
|------|------|-----------|
| 2026-03-06 | `scripts/shadow_trader_daemon.py` | 멀티타임프레임 캐시 + refresh 루프 추가 |
| (예정) | `scripts/train_entry_model_torch.py` | 새 피처 컬럼 자동 인식 |
| (예정) | `scripts/build_ml_dataset.py` | 실제 매수 데이터에도 MTF 피처 추가 |
