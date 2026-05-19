# Upbit 자동매매 에이전트 프로세스/구조 정리

## 1) 목적

이 문서는 현재 `Risk_Taking_agent_Upbit_ver1` 코드베이스 기준으로, 업비트 자동매매 에이전트의 전체 동작 흐름과 모듈 구조를 한 번에 이해할 수 있도록 정리한 문서다.

- 대상: `main.py`로 실행되는 메인 매수 에이전트 + `Monitoring_agent/monitor.py` 모니터링 에이전트
- 핵심 전략: RVI / PA / OBP / Trade Imbalance + Spike Arm/Confirm 상태기계
- 운영 목표: 실시간성, 안정성(재연결/재시도), 안전장치(리스크 필터/포지션 제한), 로그 기반 튜닝

---

## 2) 실행 진입점

### 메인 에이전트

- 파일: `main.py`
- 기본 실행: `python main.py`
- 기본 프로파일:
  - 실거래(`dry_run=False`) 중심
  - 잔고 확인/할당/프로메테우스/콘솔 디버그 출력 포함
  - CLI로 임계치 및 스파이크 파라미터 오버라이드 가능

### 모니터링 에이전트

- 파일: `Monitoring_agent/monitor.py`
- 실행: `python Monitoring_agent/monitor.py`
- 역할:
  - 보유 포지션을 주기적으로 조회(기본 0.5초)
  - 익절/손절/트레일링 기반 청산 전담
  - `no_authorization_ip` 오류 시 안내 후 재시도

---

## 3) 디렉터리 구조 (핵심)

- `upbit_agent_v6/config/settings.py`
  - 전략/실행/로깅/안전 파라미터 정의
- `upbit_agent_v6/core/streamer.py`
  - 업비트 WebSocket 연결/구독/재연결
  - `ticker`, `orderbook`, `trade` 채널 수신
- `upbit_agent_v6/core/calculator.py`
  - RVI, PA, OBP, 스프레드, 체결불균형 계산
- `upbit_agent_v6/repositories/upbit_rest.py`
  - REST 호출, 인증 JWT 헤더, 재시도, 에러 매핑
- `upbit_agent_v6/services/market_data_service.py`
  - 실시간 큐 소비 후 종목별 상태(`MarketState`) 갱신
- `upbit_agent_v6/services/signal_service.py`
  - 시그널 계산 및 `entry_reason` 판정
- `upbit_agent_v6/services/risk_service.py`
  - BTC 상관 필터, 킬스위치 등 위험 통제
- `upbit_agent_v6/services/execution_service.py`
  - 주문 실행 오케스트레이션, 슬리피지/포지션 제한 반영
- `upbit_agent_v6/execution/order_manager.py`
  - 주문/취소/조회, IOC 유사 처리, 주문 안전장치
- `upbit_agent_v6/execution/position.py`
  - 포지션 상태/평단/피크 추적
- `upbit_agent_v6/main_agent.py`
  - 전체 TaskGroup/루프 orchestration

---

## 4) 메인 에이전트 처리 흐름

## 단계 A. 초기화

1. 설정 로드(`settings`)
2. REST/RateLimiter/OrderManager/PositionManager 초기화
3. 로그 파일 준비:
   - `logs/trades.jsonl`
   - `logs/errors.jsonl`
   - `logs/decisions.jsonl`
   - `logs/spikes.jsonl`
4. 계좌 인증/잔고 확인 및 배분금(`allocation_krw`) 계산
5. 기존 보유 포지션 복원(계좌 동기화)

## 단계 B. 비동기 태스크 시작(TaskGroup)

- WebSocket 수신 태스크
  - `streamer.run()`
- 데이터 소비 태스크
  - `run_ticker_consumer()`
  - `run_orderbook_consumer()`
  - `run_trade_consumer()`
- 주기성 유지보수 태스크
  - 활성 마켓 리프레시(상승률 랭킹 기반)
  - 1분 캔들 볼륨 갱신
  - 신규 편입 종목 백필(backfill)

## 단계 C. 메인 루프

루프마다 `markets` 전체를 순회하며 아래를 수행:

1. 데이터 신선도 검사(`data_gap`)
2. 시그널 계산:
   - `RVI`, `PA`, `OBP`, `best_share`, `spread`, `trade_imbalance`
3. Spike Arm/Confirm 상태기계:
   - Arm 조건 충족 시 armed 상태 진입
   - Confirm 조건(재돌파 + 필터 통과) 만족 시 진입 후보 확정
4. 리스크 필터:
   - BTC 하락 필터
   - 최대 포지션 수 제한
   - 슬리피지 제한
5. 주문 실행:
   - IOC 유사 주문(미체결 취소/재시도)
   - 성공/실패 사유를 `decisions.jsonl`에 기록
6. 메트릭/콘솔 출력:
   - 큐 크기, 처리 카운트, 최근 reason 요약
   - 최근 추가: `loops/scanned/unique_scanned/scan_top`
   - `scan_summary`를 `decisions.jsonl`에 주기 기록

---

## 5) 전략 구조 요약

## 5-1. 진입 필터 체인

- Zone 판정(가격 변화 구간)
- RVI 임계치
- PA 임계치
- OBP/Best Share/Spread 필터
- Trade Imbalance 필터
- Spike Arm/Confirm(선행 급등 감지 + 확인 진입)
- BTC 상관 위험 필터

모든 필터 통과 후에만 주문 라우팅 수행.

## 5-2. 청산 구조

- 메인 에이전트 내부 청산은 `internal_exit_enabled`로 제어
- 권장 운영: 메인은 진입, 모니터링 에이전트는 청산 전담
  - 동시 청산 충돌(`insufficient_funds_ask`) 방지 목적

---

## 6) 모니터링 에이전트 구조

- 루프 주기: 기본 0.5초
- 계좌 포지션 조회 후 종목별 현재가/손익률/피크/드로우다운 계산
- 규칙 기반 청산:
  - take-profit
  - stop-loss
  - trailing-stop
- 로그:
  - `Monitoring_agent/logs/monitor_events.jsonl` (절대경로 기준)
- 콘솔:
  - 5초 간격 포지션 요약 출력(`pnl/peak/drawdown/current`)

---

## 7) 랭킹/구독/동시 모니터링 방식

- 구독 대상은 KRW 마켓 중 조건 필터 후 **전일대비 상승률 우선**으로 정렬
- `dynamic_market_limit` 범위 내 종목을 구독
- `KRW-BTC`는 리스크 필터용으로 항상 포함
- 메인 루프는 `for market in markets` 구조로 **구독 종목 전체를 순회**하며 동시 모니터링
- 최근에는 확인 편의를 위해 아래 진단값도 출력/기록:
  - `loops`, `scanned`, `unique_scanned`, `scan_top`

---

## 8) 로그 파일 의미

- `logs/trades.jsonl`
  - 체결 성공 중심 이벤트
- `logs/decisions.jsonl`
  - skip/fail/success 이유, 스캔 요약(`scan_summary`) 포함
- `logs/spikes.jsonl`
  - spike arm/candidate/entry_ok 관련 관찰 로그
- `logs/errors.jsonl`
  - 예외, 루프 지연, 메트릭 경고, 시장 랭킹 스냅샷

로그 기반으로 병목/과필터링/미체결 원인을 역추적해 파라미터를 튜닝한다.

---

## 9) 안전장치

- REST Rate Limit(Token Bucket)
- API 재시도(429/5xx/네트워크 에러)
- WS stale 감지 후 재연결
- Fat-finger/최소주문금액/슬리피지 제한
- 최대 동시 포지션 제한(`max_open_positions`)
- BTC 급락 시 진입 차단 및 킬스위치

---

## 10) 운영 체크리스트

1. `.env`에 업비트 키 설정 확인
2. 업비트 API 키 권한 및 IP 화이트리스트 확인
3. `python main.py` 실행 후 아래 확인:
   - WebSocket stream active 3종(ticker/orderbook/trade)
   - `rank_by_change` 출력
   - `scan_summary` 증가
4. 별도 터미널에서 `python Monitoring_agent/monitor.py` 실행
5. `decisions/spikes/trades/errors` 로그를 기반으로 일일 튜닝

---

## 11) 현재 구조의 강점/주의점

### 강점

- 비동기 기반 저지연 처리
- 전략/실행/리스크/데이터 계층 분리
- 관측 가능성(콘솔+JSONL+메트릭) 확보

### 주의점

- 과도한 필터링 시 신호 수 급감
- 진입과 청산 로직 동시 활성화 시 충돌 위험
- 레짐 변화(횡보/급락장)에 따라 고정 임계치 성능 저하

---

## 12) 향후 개선 방향(요약)

- 고정 TP/SL 대신 변동성 기반 동적 청산
- Spike 직후 추격보다 재돌파 확인 진입 강화
- 체결대금 기반 품질 필터(가짜 스파이크 제거)
- 레짐별 파라미터 프로파일(공격/중립/방어) 자동 전환

