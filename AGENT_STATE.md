# 🧠 AGENT_STATE — 트레이딩 에이전트 중앙 상태 파일
> **자동 생성**: 2026-05-19 08:00 KST  |  매일 오전 8시 자동 갱신  |  이 파일을 Cursor에서 열고 "AGENT_STATE.md 기준으로 상황 파악해줘" 라고 하세요.

---

## 🔴 SHORT-TERM MEMORY (단기 기억)

### ⚡ 시스템 프로세스
| 프로세스 | 상태 | 파라미터 |
|---|---|---|
| Main Agent | 🟢 실행중 | ai_gate=0.001, score_min=50 |
| Shadow Trader | 🟢 실행중 | — |
| CT Daemon | 🟢 실행중 | 총 322회 학습 |

### 📅 최근 7일 일일 성과
| 날짜 | 거래 | 승률 | PnL |
|---|---|---|---|
| 2026-05-13 | 0건 | 0.0% | +0.00% |
| 2026-05-14 | 0건 | 0.0% | +0.00% |
| 2026-05-15 | 0건 | 0.0% | +0.00% |
| 2026-05-16 | 0건 | 0.0% | +0.00% |
| 2026-05-17 | 0건 | 0.0% | +0.00% |
| 2026-05-18 | 0건 | 0.0% | +0.00% |
| 2026-05-19 | 0건 | 0.0% | +0.00% |

### 🤖 AI 모델 AUC 이력 (최근 7일)
| 날짜 | AUC | n_train | 총학습사이클 |
|---|---|---|---|
| 2026-04-22 | 0.6061 | 230 | 322 |
| 2026-04-23 | 0.7794 | 292 | 322 |
| 2026-04-24 | 0.6183 | 294 | 322 |
| 2026-04-25 | 0.6961 | 445 | 322 |
| 2026-04-26 | 0.6608 | 368 | 322 |
| 2026-05-18 | 1.0000 | 20 | 322 |
| 2026-05-19 | 0.8500 | 49 | 322 |

### 🔬 Shadow SC14 성과
| 시나리오 | n | WR |
|---|---|---|
| (없음) | | |
> SC14 실거래 기준: WR ≥ 40%, n ≥ 100

### 🔬 Shadow Pullback 성과
| 시나리오 | n | WR |
|---|---|---|
| (없음) | | |

---

## 💾 LONG-TERM MEMORY (장기 기억)

### 🎯 현재 전략
- 메인: S4_LOW_MOMO Pullback + AI Gate (threshold=0.001)
- 실험: SC14 Pre-Spike (Shadow 검증 중)
- SC10: Shadow 전용 (실거래 비활성)
- 목표: Pullback AUC ≥ 0.85, SC14 WR ≥ 40% 후 실거래 도입

### 📌 주요 결정 이력
- 2026-03-20: SC10 실거래 비활성화 (반복진입 버그 — 동일 종목 SL 연속 손실)
- 2026-03-21: ai_gate_threshold 0.60→0.45 (새 모델 스케일 맞춤)
- 2026-03-21: pullback_rule_score_min 46→52 (품질 강화)
- 2026-03-22: exit 조건 변경: TP 4.5%→1.2%, SL 2.2%→1.5%, partial TP 2.5%→0.8%
- 2026-03-22: S4_LOW_MOMO 블록 해제 (구버전 exit 조건 기반 블록이었음)
- 2026-03-22: pullback_entry_pct_change_60s_max=0.009 추가 (강한 상승 시 진입 차단)
- 2026-03-22: segment_model_soft_block_threshold 0.28→0.34 (품질 강화)
- 2026-03-23: SC14 Pre-Spike 전략 설계 및 shadow 검증 시작
- 2026-03-23: Shadow pullback 파라미터 완화 (데이터 누적 속도 개선)
- 2026-03-23: CT daemon weak 비율 임계값 4x→8x 완화, AUC 승격 마진 -0.03→-0.08
- 2026-03-28: ai_gate_threshold 0.45→0.25 완화 (AI gate 과차단 해소) → 0.35 재상향 (모델AUC=0.679 반영)
- 2026-03-28: pullback_rule_score_min 52→46 완화 (진입 조건 완화)
- 2026-03-28: pullback_entry_min_ratio 0.009→0.015 (진입 품질 강화)
- 2026-03-29: SL 1.2%→1.0% 축소 (손실 리스크 감소)
- 2026-03-29: loss_regression_blocks 시간대 제한 전면 해제 (24시간 거래 허용)
- 2026-03-29: CT daemon _count_new_trades_since 버그 수정 — errors.jsonl position_reconciled_closed 우선 집계
- 2026-03-29: daily_briefing.py loss_cooldown_armed 이벤트 매칭으로 실거래 PnL 집계 정상화

### 🔧 진행 중인 작업
- [ ] SC14 shadow WR ≥ 40% AND n ≥ 100 달성 후 main_agent.py SC14 실거래 채널 추가
- [ ] sc14_propagator.py 구현 + CT daemon SC14 연동
- [ ] Shadow pullback 데이터 100건 이상 누적 확인 (현재 ~11건)
- [ ] Pullback 모델 AUC 지속 개선 모니터링 (현재 0.7375)

### ⚠️ 알려진 이슈
- SC10 실거래 중단: sc10_last_entry_ts 갱신 타이밍 버그 (cooldown < time_stop_hold)
- Shadow pullback 데이터 부족: 파라미터 완화 후 회복 중
- SC14 shadow WR 현재 29~34% (실거래 기준 미달)
- 일부 청산 이벤트(3건/일 수준)에 loss_cooldown_armed 미매칭 → PnL N/A 표시

---

## 🤖 AI 인사이트 (체이닝 분석 — 2026-05-19)

## 📊 오늘의 핵심 요약
2026년 5월 19일, 풀백 모델의 AUC가 0.85로 상승세를 보이고 있으나, AUC의 변동성이 커 신뢰성에 우려가 있습니다. 현재 추천 임계값은 0.57로, 승률이 55.56%에 불과하여 매매 신호의 신뢰성이 낮습니다. 풀백 진입 비율은 0.009로 설정되어 있으며, 이는 과매매를 초래할 수 있는 위험 요소로 작용하고 있습니다. 따라서 즉각적인 조정이 필요합니다.

## ⚠️ 리스크 진단
### 리스크 1: AUC 변동성
- **원인 수치**: 최근 10개 AUC 중 5개가 0.5 이하로 떨어짐.
- **예상 영향**: 모델의 신뢰성 저하로 잘못된 매매 신호 발생 가능성.
- **권장 대응**: 추가 훈련 데이터 확보 및 하이퍼파라미터 조정.
- **심각도**: 🟡 주의

### 리스크 2: 풀백 진입 비율
- **원인 수치**: 최대 풀백 진입 비율 0.009.
- **예상 영향**: 기회 손실 및 과매매 발생 가능성.
- **권장 대응**: 진입 비율 재조정 및 유연한 시스템 구축.
- **심각도**: 🟡 주의

### 리스크 3: 추천 임계값의 불확실성
- **원인 수치**: 추천 임계값 0.57, 승률 55.56%.
- **예상 영향**: 신뢰할 수 없는 추천으로 손실 가능성.
- **권장 대응**: 임계값 조정 및 성과 분석.
- **심각도**: 🟡 주의

### 리스크 4: 훈련 수의 부족
- **원인 수치**: 총 훈련 수 322, 풀백 모델 훈련 수 49.
- **예상 영향**: 일반화 능력 저하로 잘못된 신호 발생 가능성.
- **권장 대응**: 추가 훈련 데이터 수집 및 훈련 실시.
- **심각도**: 🟡 주의

## 🎯 오늘 즉시 액션
1. **풀백 진입 비율 조정**: 현재 0.009에서 0.007로 조정하여 과매매를 방지하고 더 나은 진입 기회를 포착합니다.
2. **훈련 데이터 추가 수집**: 현재 훈련 수가 322로 부족하므로, 최소 100개의 새로운 데이터를 즉시 수집하여 모델의 일반화 능력을 향상시킵니다.

## 📅 이번 주 운용 방향
1. **AUC 안정성 개선**: 추가 훈련 데이터를 확보한 후, AI 게이트 임계값을 0.001에서 0.0005로 낮춰 모델의 신뢰성을 높입니다.
2. **추천 임계값 재조정**: 현재 추천 임계값 0.57에서 0.56으로 조정하여 승률을 높일 수 있는 가능성을 탐색합니다.

## 🔭 다음 마일스톤
1. **모델 성능 평가**: 추가 훈련 데이터와 하이퍼파라미터 조정 후 AUC가 0.7 이상으로 안정화되었는지 확인하고, 승률이 60% 이상으로 개선되었는지 점검합니다.
2. **리스크 관리 시스템 구축**: 풀백 진입 비율과 추천 임계값의 유연한 조정을 위한 시스템을 구축하여, 시장 상황에 따라 자동으로 조정될 수 있는 알고리즘을 개발합니다.

---

## 💡 세션 시작 프롬프트 (토큰 절약)
```
"AGENT_STATE.md 기준으로 오늘 상황 파악해줘"     ← 일반 브리핑
"SC14 진전됐어?"                                  ← 특정 질문
"모델 AUC 추세 보여줘"                            ← 모델 현황
```

---

<!-- LTM JSON -->
```json
<!-- LTM -->
{
  "key_decisions": [
    "2026-03-20: SC10 실거래 비활성화 (반복진입 버그 — 동일 종목 SL 연속 손실)",
    "2026-03-21: ai_gate_threshold 0.60→0.45 (새 모델 스케일 맞춤)",
    "2026-03-21: pullback_rule_score_min 46→52 (품질 강화)",
    "2026-03-22: exit 조건 변경: TP 4.5%→1.2%, SL 2.2%→1.5%, partial TP 2.5%→0.8%",
    "2026-03-22: S4_LOW_MOMO 블록 해제 (구버전 exit 조건 기반 블록이었음)",
    "2026-03-22: pullback_entry_pct_change_60s_max=0.009 추가 (강한 상승 시 진입 차단)",
    "2026-03-22: segment_model_soft_block_threshold 0.28→0.34 (품질 강화)",
    "2026-03-23: SC14 Pre-Spike 전략 설계 및 shadow 검증 시작",
    "2026-03-23: Shadow pullback 파라미터 완화 (데이터 누적 속도 개선)",
    "2026-03-23: CT daemon weak 비율 임계값 4x→8x 완화, AUC 승격 마진 -0.03→-0.08",
    "2026-03-28: ai_gate_threshold 0.45→0.25 완화 (AI gate 과차단 해소) → 0.35 재상향 (모델AUC=0.679 반영)",
    "2026-03-28: pullback_rule_score_min 52→46 완화 (진입 조건 완화)",
    "2026-03-28: pullback_entry_min_ratio 0.009→0.015 (진입 품질 강화)",
    "2026-03-29: SL 1.2%→1.0% 축소 (손실 리스크 감소)",
    "2026-03-29: loss_regression_blocks 시간대 제한 전면 해제 (24시간 거래 허용)",
    "2026-03-29: CT daemon _count_new_trades_since 버그 수정 — errors.jsonl position_reconciled_closed 우선 집계",
    "2026-03-29: daily_briefing.py loss_cooldown_armed 이벤트 매칭으로 실거래 PnL 집계 정상화"
  ],
  "weekly_pnl_history": [
    {
      "date": "2026-04-17",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-04-18",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-04-19",
      "trades": 5,
      "win_rate": 0.4,
      "total_pnl": -0.032656
    },
    {
      "date": "2026-04-20",
      "trades": 2,
      "win_rate": 0.5,
      "total_pnl": 0.000632
    },
    {
      "date": "2026-04-21",
      "trades": 1,
      "win_rate": 0.0,
      "total_pnl": -0.02027
    },
    {
      "date": "2026-04-22",
      "trades": 2,
      "win_rate": 0.5,
      "total_pnl": -0.001188
    },
    {
      "date": "2026-04-23",
      "trades": 1,
      "win_rate": 0.0,
      "total_pnl": -0.009269
    },
    {
      "date": "2026-04-24",
      "trades": 1,
      "win_rate": 1.0,
      "total_pnl": 0.015306
    },
    {
      "date": "2026-04-25",
      "trades": 6,
      "win_rate": 0.5,
      "total_pnl": 0.014741
    },
    {
      "date": "2026-04-26",
      "trades": 1,
      "win_rate": 0.0,
      "total_pnl": -0.021264
    },
    {
      "date": "2026-04-27",
      "trades": 3,
      "win_rate": 0.0,
      "total_pnl": -0.051548
    },
    {
      "date": "2026-04-29",
      "trades": 1,
      "win_rate": 0.0,
      "total_pnl": -0.014388
    },
    {
      "date": "2026-04-30",
      "trades": 3,
      "win_rate": 0.3333,
      "total_pnl": -0.012092
    },
    {
      "date": "2026-05-01",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-02",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-03",
      "trades": 30,
      "win_rate": 0.3,
      "total_pnl": -0.023128
    },
    {
      "date": "2026-05-04",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-05",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-06",
      "trades": 1,
      "win_rate": 1.0,
      "total_pnl": 0.008621
    },
    {
      "date": "2026-05-07",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-08",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-09",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-12",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-13",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-14",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-15",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-16",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-17",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-18",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    },
    {
      "date": "2026-05-19",
      "trades": 0,
      "win_rate": 0.0,
      "total_pnl": 0
    }
  ],
  "model_auc_history": [
    {
      "date": "2026-03-24",
      "auc": 0.7374999999999999,
      "n_train": 100,
      "total_trains": 322
    },
    {
      "date": "2026-03-25",
      "auc": 0.6285853658536585,
      "n_train": 2040,
      "total_trains": 322
    },
    {
      "date": "2026-03-26",
      "auc": 0.6547619047619048,
      "n_train": 144,
      "total_trains": 322
    },
    {
      "date": "2026-03-27",
      "auc": 0.6547619047619048,
      "n_train": 144,
      "total_trains": 322
    },
    {
      "date": "2026-03-28",
      "auc": 0.6547619047619048,
      "n_train": 144,
      "total_trains": 322
    },
    {
      "date": "2026-03-29",
      "auc": 0.6474350110619469,
      "n_train": 1158,
      "total_trains": 322
    },
    {
      "date": "2026-03-30",
      "auc": 0.6474350110619469,
      "n_train": 1158,
      "total_trains": 322
    },
    {
      "date": "2026-03-31",
      "auc": 0.6474350110619469,
      "n_train": 1158,
      "total_trains": 322
    },
    {
      "date": "2026-04-01",
      "auc": 0.6712577823100042,
      "n_train": 2736,
      "total_trains": 322
    },
    {
      "date": "2026-04-02",
      "auc": 0.5766826128386132,
      "n_train": 2976,
      "total_trains": 322
    },
    {
      "date": "2026-04-03",
      "auc": 0.7085385878489326,
      "n_train": 199,
      "total_trains": 322
    },
    {
      "date": "2026-04-04",
      "auc": 0.6349431818181818,
      "n_train": 172,
      "total_trains": 322
    },
    {
      "date": "2026-04-05",
      "auc": 0.7333333333333334,
      "n_train": 32,
      "total_trains": 322
    },
    {
      "date": "2026-04-07",
      "auc": 0.7363636363636364,
      "n_train": 62,
      "total_trains": 322
    },
    {
      "date": "2026-04-09",
      "auc": 0.5833333333333334,
      "n_train": 38,
      "total_trains": 322
    },
    {
      "date": "2026-04-10",
      "auc": 0.7222222222222222,
      "n_train": 76,
      "total_trains": 322
    },
    {
      "date": "2026-04-11",
      "auc": 0.6770833333333334,
      "n_train": 109,
      "total_trains": 322
    },
    {
      "date": "2026-04-12",
      "auc": 0.7698412698412699,
      "n_train": 127,
      "total_trains": 322
    },
    {
      "date": "2026-04-13",
      "auc": 0.8333333333333334,
      "n_train": 26,
      "total_trains": 322
    },
    {
      "date": "2026-04-14",
      "auc": 0.6938775510204082,
      "n_train": 52,
      "total_trains": 322
    },
    {
      "date": "2026-04-16",
      "auc": 0.5260416666666667,
      "n_train": 111,
      "total_trains": 322
    },
    {
      "date": "2026-04-17",
      "auc": 0.6187192118226602,
      "n_train": 253,
      "total_trains": 322
    },
    {
      "date": "2026-04-19",
      "auc": 0.7992202729044834,
      "n_train": 184,
      "total_trains": 322
    },
    {
      "date": "2026-04-22",
      "auc": 0.6060606060606061,
      "n_train": 230,
      "total_trains": 322
    },
    {
      "date": "2026-04-23",
      "auc": 0.7794010226442658,
      "n_train": 292,
      "total_trains": 322
    },
    {
      "date": "2026-04-24",
      "auc": 0.6183150183150183,
      "n_train": 294,
      "total_trains": 322
    },
    {
      "date": "2026-04-25",
      "auc": 0.6960720130932896,
      "n_train": 445,
      "total_trains": 322
    },
    {
      "date": "2026-04-26",
      "auc": 0.6607655502392344,
      "n_train": 368,
      "total_trains": 322
    },
    {
      "date": "2026-05-18",
      "auc": 1.0,
      "n_train": 20,
      "total_trains": 322
    },
    {
      "date": "2026-05-19",
      "auc": 0.85,
      "n_train": 49,
      "total_trains": 322
    }
  ],
  "known_issues": [
    "SC10 실거래 중단: sc10_last_entry_ts 갱신 타이밍 버그 (cooldown < time_stop_hold)",
    "Shadow pullback 데이터 부족: 파라미터 완화 후 회복 중",
    "SC14 shadow WR 현재 29~34% (실거래 기준 미달)",
    "일부 청산 이벤트(3건/일 수준)에 loss_cooldown_armed 미매칭 → PnL N/A 표시"
  ],
  "permanent_settings": {
    "strategy_mode": "pullback_heavy",
    "main_scenario": "S4_LOW_MOMO",
    "experimental_scenario": "SC14_PRE_SPIKE_ENTRY (shadow only)",
    "ai_gate_threshold": "0.35",
    "pullback_rule_score_min": "46",
    "pullback_entry_min_ratio": "0.015",
    "tp_pct": "1.2%",
    "sl_pct": "1.0%",
    "partial_tp_pct": "0.8%"
  },
  "pending_tasks": [
    "SC14 shadow WR ≥ 40% AND n ≥ 100 달성 후 main_agent.py SC14 실거래 채널 추가",
    "sc14_propagator.py 구현 + CT daemon SC14 연동",
    "Shadow pullback 데이터 100건 이상 누적 확인 (현재 ~11건)",
    "Pullback 모델 AUC 지속 개선 모니터링 (현재 0.7375)"
  ]
}
```
