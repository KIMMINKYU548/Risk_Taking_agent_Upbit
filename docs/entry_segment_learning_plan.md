# Entry Segment Learning Plan (30m/60m)

## 목적

- 구독 종목 전체에서 "등락은 반복하지만 우상향이 유지되는 구간"을 자동 탐지한다.
- 해당 구간의 공통 지표 패턴을 추출해 진입 점수와 게이트에 반영한다.

## 데이터 소스

- 실시간 지표 로그:
  - `upbit_agent_v6/logs/decisions.jsonl`
  - `upbit_agent_v6/logs/trades.jsonl`
  - `Monitoring_agent/logs/monitor_events.jsonl`
- 캔들 데이터:
  - 1m OHLCV를 종목별로 30m/60m 윈도우로 롤업

## 라벨 정의

- `label_uptrend_30m`: 30분 순상승률 > +X% 이면서 최대 낙폭(MDD) < Y%
- `label_uptrend_60m`: 60분 순상승률 > +X2% 이면서 최대 낙폭(MDD) < Y2%
- `label_choppy_uptrend`: 변동성(고저폭)은 크지만 종가 기준 순상승 유지

## 핵심 특징량

- 가격/변동성:
  - `return_5m`, `return_15m`, `return_30m`, `return_60m`
  - `atr_14`, `atr_ratio`(ATR/price), `mdd_30m`, `mdd_60m`
- 체결/호가:
  - `trade_imbalance`, `trade_imbalance_raw`, `best_share`, `spread_pct`
- 수급/모멘텀:
  - `rvi`, `obp`, `pa`, `cvd_10s`, `cvd_slope_30s`, `pct_change_60s`
- 구조적 특징:
  - 고점/저점 갱신 횟수, 눌림 폭 대비 회복 속도, 거래대금 증가율

## 분석 절차

1. 종목-시간 기준으로 1m 캔들 정렬 및 결측 보정
2. 30m/60m 롤링 윈도우 생성
3. 라벨 계산 (`uptrend`, `choppy_uptrend`)
4. 특징량 중요도 계산:
   - 베이스라인: LogisticRegression + permutation importance
   - 보강: LightGBM/XGBoost SHAP
5. 공통점 추출:
   - 승률/손익 상위 구간의 특징량 범위(quantile band)

## 현 로직 도입 포인트

- `main_agent.py`
  - `rule_score`에 "우상향 구간 확률" 가산점 추가
  - `pullback_rule_score_min`을 시장상태(상승/중립/약세)별 동적 조정
- `Monitoring_agent/monitor.py`
  - 우상향 구간일 때만 `time_stop` 완화/연장
  - 우상향 확률 하락 시 trailing 강화

## 운영 방식

- 단계 1: Shadow (점수 기록만)
- 단계 2: Soft Gate (포지션 사이즈만 조정)
- 단계 3: Hard Gate (입장 차단) - 충분한 표본 확보 후

## 성공 기준

- 24h 기준:
  - `stop_loss` 비중 감소
  - `sum_exit_pnl_pct` 개선
  - `net_pnl_krw_sum` 개선
- 7d 기준:
  - drawdown 악화 없이 win rate 상승

## 실행 커맨드 (초안 구현)

- 피처 스토어 생성 (전 KRW 종목, 최근 1m 캔들 기반)
  - `python scripts/build_segment_feature_store.py --minutes-per-market 1800`
- 세그먼트 모델 학습 (기본: 60m 진동-우상향 라벨)
  - `python scripts/train_segment_model.py --label-col label_choppy_uptrend_60m`
- 인사이트 리포트 추출 (중요 특징 및 권장 밴드)
  - `python scripts/report_segment_insights.py --label-col label_choppy_uptrend_60m`

## Entry 데이터 확장 (API 기반 약지도)

- 체결 로그가 부족할 때, `decisions/spikes` 후보 시점에 대해 Upbit 1m 캔들 API로 후행 60m 라벨을 붙여 학습량을 확대한다.
- 스크립트:
  - `python scripts/build_entry_weak_dataset.py --hours 72 --max-markets 100 --min-24h-value-krw 3000000000 --minutes-per-market 4320 --max-candidates-per-market 1500 --candidate-min-gap-sec 20 --weak-sources decision_skip --default-unknown-trigger pullback`
- 핵심 API 파라미터:
  - `GET /v1/ticker?markets=...` : 24h 거래대금(`acc_trade_price_24h`) 필터링
  - `GET /v1/candles/minutes/1?market=KRW-XXX&count=200&to=...` : 시계열 과거 확장 수집 (`count`, `to`)
- 라벨:
  - `label_win = 1` if `fwd_ret_60m >= label_ret_60m` and `fwd_mdd_60m >= -label_max_dd_60m`
  - 기본값: `label_ret_60m=1.2%`, `label_max_dd_60m=1.5%`
- 학습 시 real + weak 동시 투입:
  - `python scripts/train_entry_model.py --dataset upbit_agent_v6/logs/ml_entry_dataset.csv --extra-dataset upbit_agent_v6/logs/ml_entry_weak_dataset.csv --weak-weight 0.25`

## Entry 지속학습 파이프라인

- 단일 커맨드:
  - `python scripts/retrain_entry_pipeline.py`
- 내부 단계:
  - `build_ml_dataset.py` (실체결 라벨)
  - `build_entry_weak_dataset.py` (API 기반 약지도 라벨)
  - `train_entry_model.py` (real + weak 결합 학습)
  - 성능 기준 통과 시 active 모델 승격

### 자동 승격 기준 (기본값)

- `auc_used >= 0.55`
- `test_rows >= 80`
- 직전 best 대비 `auc_used` 하락 폭 `<= 0.015`
- 미통과 시:
  - 기존 운영 모델 유지
  - `ml_entry_candidate_rejected_*.json`에 사유 저장

### 운영 파일

- 활성 모델: `upbit_agent_v6/logs/ml_entry_model.pkl`
- 활성 리포트: `upbit_agent_v6/logs/ml_entry_model_report.json`
- 포인터(프로파일별):
  - `upbit_agent_v6/logs/ml_entry_best_model_pullback.json`
  - `upbit_agent_v6/logs/ml_entry_best_model_pullback_breakout.json`
- 실운영 pullback 전용 모델:
  - `upbit_agent_v6/logs/ml_entry_model_pullback.pkl`
  - `upbit_agent_v6/logs/ml_entry_model_report_pullback.json`

## macOS 자동 실행 (launchd) - Entry

- 실행 스크립트: `scripts/run_retrain_entry_pipeline_daily.sh`
- launchd plist: `scripts/com.risktaking.entry-retrain.daily.plist`
- 설치 스크립트: `scripts/install_launchd_entry_retrain.sh`

- 1회 설치:
  - `chmod +x scripts/run_retrain_entry_pipeline_daily.sh scripts/install_launchd_entry_retrain.sh`
  - `./scripts/install_launchd_entry_retrain.sh`

- 즉시 테스트 실행:
  - `launchctl kickstart -k gui/$(id -u)/com.risktaking.entry-retrain.daily`

- 상태/로그 확인:
  - `launchctl print gui/$(id -u)/com.risktaking.entry-retrain.daily`
  - `tail -n 80 /tmp/com.risktaking.entry-retrain.daily.out.log`

## 지속 학습 파이프라인

- 단일 커맨드로 수집/학습/인사이트/승격까지 실행:
  - `python scripts/retrain_segment_pipeline.py --label-col label_choppy_uptrend_60m`
- 이 커맨드는 `main.py` 실거래 루프와 **별도 프로세스**(오프라인 배치 학습)다.
- 내부 단계:
  - `build_segment_feature_store.py`
  - `train_segment_model.py`
  - `report_segment_insights.py`
  - 성능 기준 통과 시 active 파일 승격

## 자동 승격 기준 (기본값)

- `auc >= 0.62`
- `test_rows >= 20000`
- 직전 최고 모델 대비 `auc` 하락 폭이 `0.01` 이내
- 미통과 시:
  - 기존 운영 파일 유지
  - `segment_candidate_rejected_*.json`에 사유 저장

## 운영 파일

- 활성 모델: `upbit_agent_v6/logs/segment_model.pkl`
- 활성 리포트: `upbit_agent_v6/logs/segment_model_report.json`
- 활성 인사이트: `upbit_agent_v6/logs/segment_feature_insights.json`
- 포인터: `upbit_agent_v6/logs/segment_best_model.json`

## 모델 운영 모드 (실시간)

- `segment_model_gate_mode=shadow`
  - 저점수 구간을 기록만 하고 진입은 차단하지 않음
- `segment_model_gate_mode=soft`
  - 저점수 구간은 포지션 사이즈 축소
  - 극저점수 구간은 진입 차단
- `segment_model_gate_mode=hard`
  - 임계값 미만은 전면 차단

### 자동 롤백

- 성능 악화 조건 충족 시 `soft/hard -> shadow` 자동 강등
- 기준:
  - 최근 윈도우 순손익(`pnl_pct` 합) 하한
  - `stop_loss` 비중 하한
  - 최악 drawdown 하한

## macOS 자동 실행 (launchd)

- 실행 스크립트: `scripts/run_retrain_pipeline_daily.sh`
- launchd plist: `scripts/com.risktaking.segment-retrain.daily.plist`

- 1회 설치:
  - `chmod +x scripts/run_retrain_pipeline_daily.sh`
  - `cp scripts/com.risktaking.segment-retrain.daily.plist ~/Library/LaunchAgents/`
  - `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.risktaking.segment-retrain.daily.plist`
  - `launchctl enable gui/$(id -u)/com.risktaking.segment-retrain.daily`

- 즉시 테스트 실행:
  - `launchctl kickstart -k gui/$(id -u)/com.risktaking.segment-retrain.daily`

- 상태 확인:
  - `launchctl print gui/$(id -u)/com.risktaking.segment-retrain.daily`
