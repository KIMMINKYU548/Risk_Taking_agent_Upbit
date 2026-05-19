# Upbit Auto Trading Agent (v6)

Upbit 전용 자동매매 에이전트입니다. 기존 KIS 관련 코드는 제거되었고, Upbit API 기반의 비동기 에이전트만 남겨둔 상태입니다.

## 폴더 구조

```
Risk_Taking_agent_Upbit_ver1/
 ├─ upbit_agent_v6/         # 비동기 Upbit 에이전트 (v6)
 ├─ docs/                  # Upbit API 문서 스냅샷
 ├─ scripts/               # Upbit 문서 크롤러
 ├─ requirements.txt       # 의존성 목록
 ├─ main.py                # 실행 진입점
 └─ README.md
```

## 준비 사항

1. Upbit API Key를 준비하고 아래 환경변수를 설정합니다.
   - `UPBIT_ACCESS_KEY`
   - `UPBIT_SECRET_KEY`
2. 가상환경을 만들고 필요한 패키지를 설치합니다.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 실행 방법

```bash
python main.py --run
```

기본 실행은 `dry_run=True`입니다. 실제 주문을 하려면 `upbit_agent_v6/config/settings.py`의 `dry_run`을 `False`로 변경하세요.

## 로그/메트릭

- 거래 로그: `upbit_agent_v6/logs/trades.jsonl`
- 에러/메트릭: `upbit_agent_v6/logs/errors.jsonl`
- 스파이크 로그: `upbit_agent_v6/logs/spikes.jsonl`
- Prometheus: `http://localhost:8000/metrics`

## 모니터링 에이전트 (독립 실행)

매수된 포지션을 0.5초 주기로 감시하여 익절/손절/트레일링 스탑 기준으로 매도합니다.

```bash
python Monitoring_agent/monitor.py
```

환경변수(선택):
- `UPBIT_MONITOR_INTERVAL_SEC` (기본 0.5)
- `UPBIT_MONITOR_TP_PCT` (기본 0.015 = +1.5%)
- `UPBIT_MONITOR_SL_PCT` (기본 0.01 = -1.0%)
- `UPBIT_MONITOR_TRAIL_START_PCT` (기본 0.02)
- `UPBIT_MONITOR_TRAIL_STOP_PCT` (기본 0.01)
- `UPBIT_MONITOR_DRY_RUN` (기본 false)

로그:
- `Monitoring_agent/logs/monitor_events.jsonl`

## 주의 사항

- API Key는 외부 노출 금지. 유출 시 즉시 폐기/재발급하세요.
- 실거래 전 반드시 `dry_run`으로 충분히 검증하세요.
