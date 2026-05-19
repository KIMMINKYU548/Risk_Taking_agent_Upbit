# 🗺️ Upbit Risk-Taking Agent — 업그레이드 로드맵

> 최종 업데이트: 2026-03-18  
> 현재 버전: v6 (pullback_heavy 프로파일 운용 중)

---

## 📊 현재 성과 요약

| 지표 | 값 | 평가 |
|------|----|------|
| 3월 실거래 승률 | 27.5% | 🔴 손실 |
| 3월 누적 손익 | –120,173원 | 🔴 개선 필요 |
| Shadow EV (아카이브 제외) | –9원/건 | 🔴 거의 손익분기 |
| SC10_T1 좋은시간대 EV | +70원/건 | 🟢 수익 가능 |
| CT PROMOTED 횟수 | 10회 (AUC 0.62→0.74) | 🟡 점진 개선 |

---

## 🏗️ 구조 개요

```
[Upbit 시장 데이터]
        │
        ├──▶ [Shadow Trader Daemon]          ← 가상 트레이딩 (시나리오 실험)
        │        │ SC10_T1 최우수 성과
        │        ▼
        │    [shadow_entry_dataset.jsonl]
        │
        ├──▶ [Continuous Trainer Daemon]     ← AI 모델 연속 학습
        │        │ shadow + real 데이터 병합
        │        ▼
        │    [ml_entry_model.pkl]            ← AI Gate 모델 (핫리로드)
        │
        └──▶ [Main Agent]                   ← 실거래 의사결정
                 │
                 ├── Pullback Channel       ← 현재 운용 중
                 └── SC10 Channel           ← ⭐ 신규 구현 목표
```

---

## 🎯 Phase 1: 즉시 조치 (당일)

### 1-1. AI Gate threshold 재조정
- **현재**: 0.42 (과도하게 완화 → 저품질 거래 증가)
- **목표**: `0.46` (score 분포 대비 적정 타협점)
- **파일**: `scripts/run_balanced.sh`

### 1-2. Loss Regression Block 시간대 개선
- **현재 차단**: [1, 3, 7, 8, 11, 15]시 (pullback 기준)
- **목표**: SC10_T1 음수 EV 시간대로 업데이트
  - SC10_T1 음수 EV 시간대: 03, 07, 12, 13, 17, 19, 20, 21, 22, 23시
- **파일**: `upbit_agent_v6/config/loss_regression_blocks.json`

---

## 🎯 Phase 2: SC10 실거래 채널 구현 (핵심)

### 배경

Shadow Trader의 `SC10_MTF_TREND_ENTRY_T1` 시나리오가 n=534건 기준 **시뮬레이션 검증 완료**:

| 구분 | 건수 | 승률 | EV |
|------|------|------|-----|
| SC10_T1 전체 | 534건 | 37% | –3원 |
| **SC10_T1 좋은시간대** | **300건** | **45%** | **+70원/건** 🟢 |

허용 시간대: **01, 02, 04, 06, 09, 10, 11, 14, 15, 16, 18시**

### SC10 진입 조건 (Shadow에서 검증된 조건)

```python
# SC10_T1 진입 조건 (pct_1h_min 19% 강화된 AutoTuner 파생)
is_higher_high_5h == 1          # 1시간봉 5개 고점 우상향
pct_change_1h >= 0.006          # 1시간 등락률 +0.6% 이상
rvi >= 0.96                     # RVI 0.96 이상
```

### 구현 방안 (방안 B: 완전 분리 채널)

```
[기존] spike → armed → pullback_ready → pullback 진입
[신규] MTF 조건 충족 → SC10 진입 가능 → AI Gate → SC10 실거래 진입
```

#### 2-1. `settings.py` — SC10 설정 파라미터 추가

```python
# SC10 MTF Trend 진입 채널
sc10_enabled: bool = False
sc10_pct_1h_min: float = 0.006           # 1h 등락률 최소값
sc10_rvi_min: float = 0.96               # RVI 최소값
sc10_max_spread_pct: float = 0.005       # 최대 스프레드
sc10_cooldown_sec: float = 300.0         # 진입 쿨다운
sc10_max_hold_sec: float = 900.0         # 최대 보유 시간
sc10_allowed_hours: str = "1,2,4,6,9,10,11,14,15,16,18"  # 허용 시간대
sc10_mtf_refresh_interval_sec: float = 60.0  # MTF 캐시 갱신 주기
sc10_ai_gate_threshold: float = 0.40     # SC10 전용 AI Gate threshold
```

#### 2-2. `main_agent.py` — MTF 캐시 + SC10 진입 채널

**추가 구조:**
```python
# ① MTF 캐시 (1h 캔들 5개 주기적 갱신)
sc10_mtf_cache: dict[str, SC10MTFState] = {}  # market → MTF 상태
last_sc10_mtf_refresh_ts: float = 0.0

# ② SC10 진입 쿨다운 추적
sc10_last_entry_ts: dict[str, float] = {}

# ③ 메인 루프 내 SC10 체크 블록
if sc10_enabled and sc10_condition_met(market, state, cache):
    if hour in sc10_allowed_hours and cooldown_ok:
        if ai_gate_pass(score, sc10_ai_gate_threshold):
            → SC10 진입 실행
```

#### 2-3. `monitor.py` — SC10 전용 청산 프로파일

```python
# SC10는 추세 추종이므로 pullback보다 넓은 익절/손절
SC10_TP = 0.012   # +1.2% 익절 (shadow TP 동일)
SC10_SL = 0.012   # -1.2% 손절
SC10_MAX_HOLD = 900  # 15분
```

#### 2-4. `run_balanced.sh` — SC10 플래그 추가

```bash
--sc10-enabled
--sc10-pct-1h-min 0.006
--sc10-rvi-min 0.96
--sc10-ai-gate-threshold 0.40
--sc10-allowed-hours "1,2,4,6,9,10,11,14,15,16,18"
```

---

## 🎯 Phase 3: 모델 품질 향상 (중기)

### 3-1. CT 평가 안정성 개선
- **문제**: rec_n이 5~7건으로 너무 작아 PROMOTED/REJECTED가 불안정
- **목표**: rec_n >= 15건일 때만 PROMOTED 허용
- **파일**: `scripts/continuous_trainer_daemon.py`

### 3-2. Shadow 데이터 질 개선
- **목표**: SC10_T1 허용 시간대 데이터 비중 확대
- shadow_weight를 시간대별 EV에 따라 차등 적용

### 3-3. 실거래 데이터 피드백 루프
- SC10 실거래 결과를 `ml_entry_dataset`에 자동 추가
- CT가 SC10 진입 패턴도 학습하도록 확장

---

## 🎯 Phase 4: 자동화 완성 (장기)

### 4-1. ScenarioAutoTuner 강화
- 실거래 결과 기반으로 Shadow 시나리오 자동 재조정
- 승률 < 30% + EV 음수 지속 시 자동 아카이브

### 4-2. 동적 파라미터 조정
- 시간대별 시장 변동성에 따라 `pullback_min_ratio` 자동 조정
- 고변동성 시간: min_ratio 확대 / 저변동성 시간: min_ratio 축소

### 4-3. 포트폴리오 관리
- SC10 + Pullback 동시 운용 시 포지션 한도 분리
- 전략별 최대 손실 한도 설정

---

## 📁 파일 구조 (변경 대상)

```
Risk_Taking_agent_Upbit_ver1/
├── scripts/
│   ├── run_balanced.sh                  ← Phase 1, 2-4
│   ├── continuous_trainer_daemon.py     ← Phase 3
│   └── shadow_trader_daemon.py          ← (참조용, 변경 없음)
├── upbit_agent_v6/
│   ├── config/
│   │   ├── settings.py                  ← Phase 2-1
│   │   └── loss_regression_blocks.json  ← Phase 1-2
│   ├── main_agent.py                    ← Phase 2-2 (핵심)
│   └── logs/
│       └── scenario_registry.json       ← (참조용)
└── Monitoring_agent/
    └── monitor.py                       ← Phase 2-3
```

---

## ✅ 진행 체크리스트

### Phase 1 (즉시)
- [x] `ai_gate_threshold` 0.42 → 0.46 ✅ (2026-03-18)
- [x] `loss_regression_blocks.json` 검토 완료 (현행 유지 — SC10은 별도 allowed_hours 관리) ✅

### Phase 2 (SC10 채널)
- [x] `settings.py` SC10 파라미터 추가 ✅ (2026-03-18)
- [x] `main_agent.py` `SC10MTFState` 데이터클래스 추가 ✅
- [x] `main_agent.py` MTF 캐시 갱신 루프 추가 (60초마다) ✅
- [x] `main_agent.py` SC10 독립 진입 채널 구현 (position 체크·시간대 필터·AI Gate·주문 실행) ✅
- [x] `main.py` SC10 argparse 인수 + overrides 매핑 추가 ✅
- [x] `run_balanced.sh` SC10 플래그 추가 (pullback_heavy 프로파일) ✅
- [x] `monitor.py` SC10 청산 프로파일 추가 (TP=1.2%, SL=1.2%, hold=900s) ✅
- [x] `run_balanced.sh` SC10 모니터 환경변수 추가 ✅

### Phase 3 (모델 품질)
- [ ] CT rec_n 최소 기준 강화
- [ ] Shadow 시간대별 가중치

### Phase 4 (자동화)
- [ ] ScenarioAutoTuner 실거래 피드백
- [ ] 동적 파라미터 조정
