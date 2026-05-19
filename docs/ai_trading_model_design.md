# Upbit Agent AI 모델 설계안 (v1)

## 목표
- 현재 룰 기반 진입 로직 위에 AI 점수 게이트를 추가해 승률/기대값을 개선한다.
- 1차 목표는 "진입 차단 정확도"가 아니라 "KRW 순손익 개선"이다.
- 완전 교체가 아닌 하이브리드(룰 + AI)로 점진 배포한다.

## 현재 문제 요약
- 최근 재집계에서 필터 과강화로 체결 표본이 급감하는 구간이 발생했다.
- 승률만으로는 실제 KRW 손익을 설명하지 못한다(부분청산, 포지션 크기 차이).
- `pullback_imbalance_high`, `spread_high`, `stale_trade_block` 차단이 과도한 시간대가 존재한다.

## 데이터 소스
- `upbit_agent_v6/logs/trades.jsonl`: 진입 이벤트(특징 일부 포함)
- `Monitoring_agent/logs/monitor_events.jsonl`: 청산 이벤트, `net_pnl_krw_est` 포함
- `upbit_agent_v6/logs/decisions.jsonl`: skip/fail/success 및 confirm 조건 로그
- `upbit_agent_v6/logs/spikes.jsonl`: 신호 단계 상세 지표

## 데이터마트 설계
- 엔티티: `entry_id = (market, entry_ts)`
- 라벨 윈도우: 각 진입 시점부터 "같은 마켓 다음 진입 전"까지의 청산 이벤트 집계
- 핵심 라벨:
  - `label_win` (KRW 순손익 > 0)
  - `label_net_pnl_krw` (합산)
  - `label_first_exit_pnl_pct` (fallback)
- 핵심 피처:
  - 진입 시점: `rvi, pa, obp, best_share, spread_pct, entry_trigger`
  - 근접 신호: `trade_imbalance, chase_pct, cond_*` (decision/spike 조인)
  - 시장 상태: `input_state`, stale 관련 플래그

## 모델링 전략
- Phase 1 (권장): Entry Quality Classifier
  - 입력: 진입 피처
  - 출력: `P(win)` 또는 "진입 허용 점수"
  - 배포 방식: 기존 진입 후 AI 점수 임계치 미달이면 skip
- Phase 2: PnL Regression + Size Policy
  - 출력: 기대 KRW 수익
  - 포지션 크기/추격 허용치 동적 조절
- Phase 3: Exit Assist
  - pullback 러너 유지/축소 타이밍 추천

## 오프라인 검증 원칙
- 시간순 분할(과거 train, 최근 test)만 허용
- 지표:
  - AUC/정확도는 참고
  - 주지표: test 구간 KRW 순손익, 최대낙폭, 거래당 기대값
- 운영 안정성:
  - 최소 체결 수(표본) 제약
  - 과차단 방지(coverage floor)

## 온라인 적용 계획
1. Shadow 모드
   - AI 점수만 로그로 기록, 실거래 차단 없음
2. Soft Gate
   - 매우 저점수만 차단
3. Hard Gate
   - 임계치 본격 적용 + 리밸런싱

## 실패 방지 가드레일
- AI 게이트 적용 후 30~60분 내 체결 0이면 자동 완화
- KRW 순손익 연속 음수 시 임계치 자동 상향/하향 룰
- 특정 마켓 손실 집중 시 마켓 cooldown 우선 적용

## 바로 실행할 파일
- 데이터셋 빌드: `scripts/build_ml_dataset.py`
- 베이스라인 학습: `scripts/train_entry_model.py`

## 권장 운영 루프
1. 2~4시간 로그 수집
2. 데이터마트 생성
3. 베이스라인 학습/평가
4. 점수 임계치 제안
5. shadow 적용 후 실거래 반영
