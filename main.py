from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

from dotenv import load_dotenv


CURRENT_DIR = Path(__file__).resolve().parent
if str(CURRENT_DIR) not in sys.path:
    sys.path.insert(0, str(CURRENT_DIR))


def _cleanup_old_logs(log_dir: str) -> None:
    """에이전트 시작 시 오래된 로그/데이터 파일을 자동 정리.

    삭제 대상 (날짜/번호 붙은 누적 스냅샷):
      - segment_feature_store_YYYYMMDD_*.csv  → 최신 3개 보존
      - ml_entry_weak_dataset_*.csv           → 최신 3개 보존
      - ml_entry_merged_weak_*.csv            → 최신 3개 보존
      - ml_sc14_dataset_*.csv                 → 최신 3개 보존
      - ml_entry_model_YYYYMMDD_*.pkl         → 최신 2개 보존
      - ml_entry_model_backup_*.pkl           → 전체 삭제
      - ml_entry_candidate_rejected_*.json    → 전체 삭제
      - shadow_entry_dataset N.csv/jsonl      → 번호 붙은 것 전체 삭제
      - *.jsonl N.prev / *.jsonl.prev         → 전체 삭제

    현재 운영 파일(trades.jsonl, decisions.jsonl 등)은 건드리지 않음.
    decisions/spikes/errors.jsonl 이 500MB 초과 시 최근 20000줄로 트림.
    """
    import glob as _glob
    import shutil

    p = Path(log_dir)
    if not p.exists():
        return

    freed = 0

    def _delete(path: Path) -> None:
        nonlocal freed
        try:
            freed += path.stat().st_size
            path.unlink()
        except Exception:
            pass

    def _keep_newest(pattern: str, keep: int = 3) -> None:
        files = sorted(p.glob(pattern), key=lambda f: f.stat().st_mtime, reverse=True)
        for f in files[keep:]:
            _delete(f)

    # 날짜 붙은 스냅샷 — 최신 N개만 보존
    _keep_newest("segment_feature_store_*.csv", keep=3)
    _keep_newest("ml_entry_weak_dataset_*.csv", keep=3)
    _keep_newest("ml_entry_merged_weak_*.csv", keep=3)
    _keep_newest("ml_sc14_dataset_*.csv", keep=3)
    _keep_newest("ml_entry_model_2*.pkl", keep=2)

    # 전체 삭제 대상
    for pat in (
        "ml_entry_model_backup_*.pkl",
        "ml_entry_candidate_rejected_*.json",
        "shadow_entry_dataset *.csv",
        "shadow_entry_dataset *.jsonl",
        "spikes *.jsonl",
        "decisions *.jsonl",
        "errors *.jsonl",
        "segment_feature_insights *.json",
        "*.jsonl.prev",
        "*.prev.jsonl",
    ):
        for f in p.glob(pat):
            _delete(f)
    # "decisions.jsonl 2.prev" 형식 (공백 포함)
    for f in p.iterdir():
        if f.is_file() and ".prev" in f.name:
            _delete(f)

    # 번호 붙은 pullback 모델 (예: "ml_entry_model_pullback 2.pkl")
    for f in p.glob("ml_entry_model_pullback *.pkl"):
        _delete(f)

    # 대용량 운영 로그 트림 (500MB 초과 시 최근 20000줄 유지)
    _TRIM_LIMIT_BYTES = 500 * 1024 * 1024
    _TRIM_LINES = 20_000
    for log_name in ("decisions.jsonl", "spikes.jsonl", "errors.jsonl", "shadow_entry_dataset.jsonl"):
        lf = p / log_name
        if lf.exists() and lf.stat().st_size > _TRIM_LIMIT_BYTES:
            try:
                lines = lf.read_bytes().splitlines()
                trimmed = b"\n".join(lines[-_TRIM_LINES:]) + b"\n"
                freed += lf.stat().st_size - len(trimmed)
                lf.write_bytes(trimmed)
                print(f"[LogCleanup] {log_name} 트림 완료 ({_TRIM_LINES}줄 보존)", flush=True)
            except Exception as e:
                print(f"[LogCleanup] {log_name} 트림 실패: {e}", flush=True)

    if freed > 0:
        print(f"[LogCleanup] 자동 정리 완료 — {freed / 1024 / 1024:.1f} MB 확보", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Upbit Auto Trading Agent (v6)")
    parser.add_argument(
        "--run",
        action="store_true",
        help="업비트 자동매매 에이전트 실행",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="실주문 모드 (기본: dry-run)",
    )
    parser.add_argument(
        "--markets",
        type=str,
        default="",
        help="고정 구독 마켓 (쉼표 구분, 예: KRW-BTC,KRW-ETH)",
    )
    parser.add_argument(
        "--market-limit",
        type=int,
        default=None,
        help="거래대금 상위 구독 개수 (기본 설정 사용)",
    )
    parser.add_argument(
        "--min-volume",
        type=float,
        default=None,
        help="24h 거래대금 최소값 (KRW 기준)",
    )
    parser.add_argument(
        "--log-dir",
        type=str,
        default=None,
        help="로그 저장 경로 (기본: 외부하드 자동 감지 → fallback upbit_agent_v6/logs)",
    )
    parser.add_argument(
        "--log-rotate-mb",
        type=float,
        default=None,
        help="로그 파일 로테이션 크기 (MB, 기본: 50)",
    )
    parser.add_argument(
        "--min-change-rate",
        type=float,
        default=None,
        help="전일대비 상승률 최소값(예: 0.01 = +1%)",
    )
    parser.add_argument(
        "--console-log-sec",
        type=float,
        default=None,
        help="콘솔 진행 로그 주기(초)",
    )
    parser.add_argument(
        "--debug-log-sec",
        type=float,
        default=None,
        help="디버그 로그 주기(초)",
    )
    parser.add_argument(
        "--debug-signal-every",
        type=int,
        default=None,
        help="신호 디버그 출력 간격(루프 카운트)",
    )
    parser.add_argument(
        "--order-timeout-sec",
        type=float,
        default=None,
        help="IOC-like 모사 주문 대기 후 취소 시간(초)",
    )
    parser.add_argument(
        "--max-orders-per-minute",
        type=int,
        default=None,
        help="분당 최대 주문 시도 횟수",
    )
    parser.add_argument(
        "--force-resubscribe-sec",
        type=float,
        default=None,
        help="마켓 재구독 강제 주기(초)",
    )
    parser.add_argument(
        "--ws-stale-timeout-sec",
        type=float,
        default=None,
        help="웹소켓 stale 판정 기준 시간(초)",
    )
    parser.add_argument(
        "--data-gap-sec",
        type=float,
        default=None,
        help="데이터 갭 판정 기준 시간(초)",
    )
    parser.add_argument(
        "--data-gap-reconnect-ratio",
        type=float,
        default=None,
        help="전체 종목 중 data_gap 비율이 이 값 이상이면 재연결",
    )
    parser.add_argument(
        "--partial-stale-reconnect-ratio",
        type=float,
        default=None,
        help="부분 stale 비율이 이 값 이상이면 재연결",
    )
    parser.add_argument(
        "--top-rank-stale-resubscribe-n",
        type=int,
        default=None,
        help="상위 N개 종목 stale 시 즉시 재구독 대상",
    )
    parser.add_argument(
        "--top-rank-stale-resubscribe-cooldown-sec",
        type=float,
        default=None,
        help="상위 랭크 stale 즉시 재구독 쿨다운(초)",
    )
    parser.add_argument(
        "--top-rank-data-gap-n",
        type=int,
        default=None,
        help="data_gap 판정 완화 적용 상위 랭크 종목 수",
    )
    parser.add_argument(
        "--top-rank-data-gap-sec-mult",
        type=float,
        default=None,
        help="상위 랭크 종목 data_gap 허용시간 배수",
    )
    parser.add_argument(
        "--max-open-positions",
        type=int,
        default=None,
        help="동시 보유 최대 포지션 수",
    )
    parser.add_argument(
        "--market-entry-cooldown-sec",
        type=float,
        default=None,
        help="동일 종목 재진입 시도 쿨다운(초)",
    )
    parser.add_argument(
        "--ioc-retry-count",
        type=int,
        default=None,
        help="ioc_like 진입 시 가격 상향 재시도 횟수",
    )
    parser.add_argument(
        "--pullback-ioc-retry-count",
        type=int,
        default=None,
        help="pullback 진입 시 ioc_like 가격 상향 재시도 횟수",
    )
    parser.add_argument(
        "--ioc-fail-block-count",
        type=int,
        default=None,
        help="동일 종목 ioc_not_filled 연속 횟수 기준 블록 트리거",
    )
    parser.add_argument(
        "--ioc-fail-block-sec",
        type=float,
        default=None,
        help="동일 종목 ioc_not_filled 연속 발생 시 블록 유지 시간(초)",
    )
    parser.add_argument(
        "--insufficient-funds-block-sec",
        type=float,
        default=None,
        help="insufficient_funds_bid 발생 시 신규 진입 블록 유지 시간(초)",
    )
    parser.add_argument(
        "--allocation-krw",
        type=float,
        default=None,
        help="1회 주문 상한 금액(KRW)",
    )
    parser.add_argument(
        "--allocation-ratio",
        type=float,
        default=None,
        help="KRW 잔고 대비 주문 비율 (예: 0.1)",
    )
    parser.add_argument(
        "--allocation-reserve-ratio",
        type=float,
        default=None,
        help="잔고 배분 시 남겨둘 비율(예: 0.999=99.9% 사용)",
    )
    parser.add_argument(
        "--show-balance",
        action="store_true",
        help="시작 시 KRW 잔고 출력",
    )
    parser.add_argument(
        "--prometheus",
        action="store_true",
        help="Prometheus 활성화(기본: 설정값)",
    )
    parser.add_argument(
        "--no-prometheus",
        action="store_true",
        help="Prometheus 비활성화",
    )
    parser.add_argument(
        "--prometheus-port",
        type=int,
        default=None,
        help="Prometheus 포트 지정",
    )
    parser.add_argument(
        "--prompt-keys",
        action="store_true",
        help="API 키를 실행 시 입력받음(.env 미사용)",
    )
    parser.add_argument(
        "--rvi-window-minutes",
        type=int,
        default=None,
        help="RVI 분모 평균에 사용할 과거 1분봉 개수 (예: 1=직전 1분봉)",
    )
    parser.add_argument(
        "--rvi-threshold",
        type=float,
        default=None,
        help="RVI 최소값",
    )
    parser.add_argument(
        "--pa-min",
        type=float,
        default=None,
        help="PA 최소값",
    )
    parser.add_argument(
        "--obp-threshold",
        type=float,
        default=None,
        help="OBP 최소값",
    )
    parser.add_argument(
        "--obp-best-share-min",
        type=float,
        default=None,
        help="상위 호가 비중 최소값",
    )
    parser.add_argument(
        "--max-spread-pct",
        type=float,
        default=None,
        help="최대 허용 스프레드 비율",
    )
    parser.add_argument(
        "--max-slippage-pct",
        type=float,
        default=None,
        help="최대 허용 슬리피지 비율",
    )
    parser.add_argument(
        "--trade-imbalance-threshold",
        type=float,
        default=None,
        help="체결 불균형 최소값(bid/ask)",
    )
    parser.add_argument(
        "--trade-imbalance-cap",
        type=float,
        default=None,
        help="체결 불균형 상한값(과대값 보정)",
    )
    parser.add_argument(
        "--zone1-min-pct",
        type=float,
        default=None,
        help="ZONE1 최소 60초 상승률",
    )
    parser.add_argument(
        "--zone1-max-pct",
        type=float,
        default=None,
        help="ZONE1 최대 60초 상승률",
    )
    parser.add_argument(
        "--zone2-min-pct",
        type=float,
        default=None,
        help="ZONE2 최소 60초 상승률",
    )
    parser.add_argument(
        "--zone2-max-pct",
        type=float,
        default=None,
        help="ZONE2 최대 60초 상승률",
    )
    parser.add_argument(
        "--zone3-block-pct",
        type=float,
        default=None,
        help="진입 차단 60초 상승률",
    )
    parser.add_argument(
        "--spike-arm",
        action="store_true",
        help="스파이크 arm->확인 진입 상태머신 활성화",
    )
    parser.add_argument(
        "--no-spike-arm",
        action="store_true",
        help="스파이크 arm 상태머신 비활성화",
    )
    parser.add_argument(
        "--spike-arm-rvi-min",
        type=float,
        default=None,
        help="arm 단계 최소 RVI",
    )
    parser.add_argument(
        "--spike-arm-change-min-pct",
        type=float,
        default=None,
        help="arm 단계 최소 60초 상승률",
    )
    parser.add_argument(
        "--spike-arm-imbalance-min",
        type=float,
        default=None,
        help="arm 단계 최소 체결 불균형",
    )
    parser.add_argument(
        "--spike-arm-expire-sec",
        type=float,
        default=None,
        help="arm 유효시간(초)",
    )
    # Intra-Minute RVI 조기 감지 파라미터
    parser.add_argument(
        "--spike-arm-intra-rvi",
        action="store_true",
        help="Intra-Minute RVI 조기 ARM 활성화",
    )
    parser.add_argument(
        "--no-spike-arm-intra-rvi",
        action="store_true",
        help="Intra-Minute RVI 조기 ARM 비활성화",
    )
    parser.add_argument(
        "--spike-arm-intra-rvi-min",
        type=float,
        default=None,
        help="Intra-Minute RVI 조기 ARM 임계값 (projected RVI)",
    )
    parser.add_argument(
        "--spike-arm-intra-rvi-elapsed-min-sec",
        type=float,
        default=None,
        help="Intra-Minute RVI 계산 최소 경과 시간(초, 잡음 방지)",
    )
    parser.add_argument(
        "--spike-confirm-intra-rvi-min",
        type=float,
        default=None,
        help="Intra-Minute RVI confirm 가속 임계값 (이상이면 RVI 요건 20% 완화)",
    )
    parser.add_argument(
        "--rvi-ladder",
        action="store_true",
        help="RVI ladder 필터 활성화 (초기 10x + 1~5분 유지)",
    )
    parser.add_argument(
        "--no-rvi-ladder",
        action="store_true",
        help="RVI ladder 필터 비활성화",
    )
    parser.add_argument("--rvi-ladder-trigger-mult", type=float, default=None)
    parser.add_argument("--rvi-ladder-step1-mult", type=float, default=None)
    parser.add_argument("--rvi-ladder-step2-mult", type=float, default=None)
    parser.add_argument("--rvi-ladder-step3-mult", type=float, default=None)
    parser.add_argument("--rvi-ladder-step4-mult", type=float, default=None)
    parser.add_argument("--rvi-ladder-step5-mult", type=float, default=None)
    parser.add_argument("--rvi-ladder-min-elapsed-sec", type=float, default=None)
    parser.add_argument(
        "--spike-confirm-breakout-lookback-sec",
        type=float,
        default=None,
        help="확인 단계 재돌파 기준 고점 조회 구간(초)",
    )
    parser.add_argument(
        "--spike-confirm-breakout-buffer-pct",
        type=float,
        default=None,
        help="확인 단계 재돌파 버퍼 비율",
    )
    parser.add_argument(
        "--spike-confirm-rvi-min",
        type=float,
        default=None,
        help="확인 단계 최소 RVI",
    )
    parser.add_argument(
        "--spike-confirm-rvi-max",
        type=float,
        default=None,
        help="확인 단계 최대 RVI(과열 구간 차단)",
    )
    parser.add_argument(
        "--spike-confirm-rvi-dynamic",
        action="store_true",
        help="확인 단계 RVI 기준을 60초 변동률 기반으로 동적화",
    )
    parser.add_argument(
        "--no-spike-confirm-rvi-dynamic",
        action="store_true",
        help="확인 단계 동적 RVI 기준 비활성화",
    )
    parser.add_argument(
        "--spike-confirm-rvi-dyn-low-vol-pct",
        type=float,
        default=None,
        help="동적 RVI 저변동 구간 기준 60초 변동률",
    )
    parser.add_argument(
        "--spike-confirm-rvi-dyn-high-vol-pct",
        type=float,
        default=None,
        help="동적 RVI 고변동 구간 기준 60초 변동률",
    )
    parser.add_argument(
        "--spike-confirm-rvi-dyn-low-mult",
        type=float,
        default=None,
        help="저변동 구간 RVI 배수(기준값 대비)",
    )
    parser.add_argument(
        "--spike-confirm-rvi-dyn-high-mult",
        type=float,
        default=None,
        help="고변동 구간 RVI 배수(기준값 대비)",
    )
    parser.add_argument(
        "--spike-confirm-obp-min",
        type=float,
        default=None,
        help="확인 단계 최소 OBP",
    )
    parser.add_argument(
        "--spike-confirm-pa-min",
        type=float,
        default=None,
        help="확인 단계 최소 PA",
    )
    parser.add_argument(
        "--spike-confirm-pct-change-min",
        type=float,
        default=None,
        help="확인 단계 최소 60초 상승률",
    )
    parser.add_argument(
        "--spike-confirm-pct-change-max",
        type=float,
        default=None,
        help="확인 단계 최대 60초 상승률(과열 차단)",
    )
    parser.add_argument(
        "--spike-confirm-max-chase-pct",
        type=float,
        default=None,
        help="확인 단계 돌파선 대비 최대 추격 허용 비율",
    )
    parser.add_argument(
        "--spike-confirm-buy-share-min",
        type=float,
        default=None,
        help="확인 단계 최소 매수 체결 비중(0~1)",
    )
    parser.add_argument(
        "--spike-confirm-buy-share-max",
        type=float,
        default=None,
        help="확인 단계 최대 매수 체결 비중(0~1, 과열 차단)",
    )
    parser.add_argument(
        "--spike-confirm-hold-ticks",
        type=int,
        default=None,
        help="확인 단계 조건 연속 유지 최소 틱 수",
    )
    parser.add_argument(
        "--spike-confirm-trace-top-n",
        type=int,
        default=None,
        help="상승률 상위 N개 종목의 confirm 디버그 추적 로그 활성화",
    )
    parser.add_argument(
        "--fast-lane",
        action="store_true",
        help="상승률 상위 종목에 한해 진입 전 필터를 선택 완화",
    )
    parser.add_argument(
        "--no-fast-lane",
        action="store_true",
        help="상승률 상위 종목 선택 완화 비활성화",
    )
    parser.add_argument(
        "--fast-lane-top-n",
        type=int,
        default=None,
        help="패스트 레인 적용 상위 랭크 종목 수",
    )
    parser.add_argument(
        "--fast-lane-rvi-mult",
        type=float,
        default=None,
        help="패스트 레인 RVI 완화 배수(기본 임계치 x 배수)",
    )
    parser.add_argument(
        "--fast-lane-obp-mult",
        type=float,
        default=None,
        help="패스트 레인 OBP 완화 배수(기본 임계치 x 배수)",
    )
    parser.add_argument(
        "--fast-lane-imbalance-mult",
        type=float,
        default=None,
        help="패스트 레인 체결 불균형 완화 배수(기본 임계치 x 배수)",
    )
    parser.add_argument(
        "--fast-lane-pct-change-min",
        type=float,
        default=None,
        help="패스트 레인 최소 60초 상승률",
    )
    parser.add_argument(
        "--fast-lane-max-spread-pct",
        type=float,
        default=None,
        help="패스트 레인 최대 허용 스프레드",
    )
    parser.add_argument(
        "--stale-trade-fallback",
        action="store_true",
        help="trade 스트림 stale 시 제한적 폴백 활성화",
    )
    parser.add_argument(
        "--no-stale-trade-fallback",
        action="store_true",
        help="trade 스트림 stale 폴백 비활성화",
    )
    parser.add_argument(
        "--spike-confirm-stale-trade-grace-ticks",
        type=int,
        default=None,
        help="trade stale 시 확인 streak 감쇠 유예 틱 수",
    )
    parser.add_argument(
        "--stale-confirm-relax",
        action="store_true",
        help="stale 구간 상위 랭크 confirm 조건 완화 활성화",
    )
    parser.add_argument(
        "--no-stale-confirm-relax",
        action="store_true",
        help="stale 구간 confirm 완화 비활성화",
    )
    parser.add_argument(
        "--stale-confirm-relax-top-n",
        type=int,
        default=None,
        help="stale confirm 완화 적용 상위 랭크 종목 수",
    )
    parser.add_argument(
        "--stale-confirm-relax-rvi-mult",
        type=float,
        default=None,
        help="stale confirm RVI 요구치 배수",
    )
    parser.add_argument(
        "--stale-confirm-relax-obp-mult",
        type=float,
        default=None,
        help="stale confirm OBP 요구치 배수",
    )
    parser.add_argument(
        "--stale-confirm-relax-pct-mult",
        type=float,
        default=None,
        help="stale confirm pct_change 최소 요구치 배수",
    )
    parser.add_argument(
        "--breakout-block-on-stale-trade",
        action="store_true",
        help="trade stale 구간에서는 breakout 진입을 차단",
    )
    parser.add_argument(
        "--no-breakout-block-on-stale-trade",
        action="store_true",
        help="trade stale 구간 breakout 진입 차단 비활성화",
    )
    parser.add_argument(
        "--breakout-score-gate",
        action="store_true",
        help="breakout 점수 게이트 활성화",
    )
    parser.add_argument(
        "--no-breakout-score-gate",
        action="store_true",
        help="breakout 점수 게이트 비활성화",
    )
    parser.add_argument(
        "--breakout-score-min",
        type=float,
        default=None,
        help="breakout 점수 게이트 최소 점수",
    )
    parser.add_argument(
        "--loss-cooldown",
        action="store_true",
        help="연속 손실 종목 진입 쿨다운 활성화",
    )
    parser.add_argument(
        "--no-loss-cooldown",
        action="store_true",
        help="연속 손실 종목 진입 쿨다운 비활성화",
    )
    parser.add_argument(
        "--loss-cooldown-loss-streak",
        type=int,
        default=None,
        help="쿨다운 발동 연속 손실 횟수",
    )
    parser.add_argument(
        "--loss-cooldown-sec",
        type=float,
        default=None,
        help="연속 손실 종목 진입 차단 시간(초)",
    )
    parser.add_argument(
        "--loss-cooldown-max-win-reset",
        type=float,
        default=None,
        help="이 값 이상 수익 청산 시 연속 손실 카운터 초기화",
    )
    parser.add_argument(
        "--ai-gate",
        action="store_true",
        help="AI 진입 게이트 활성화",
    )
    parser.add_argument(
        "--no-ai-gate",
        action="store_true",
        help="AI 진입 게이트 비활성화",
    )
    parser.add_argument(
        "--ai-gate-shadow-only",
        action="store_true",
        help="AI 게이트 점수는 기록만 하고 실제 차단은 하지 않음",
    )
    parser.add_argument(
        "--no-ai-gate-shadow-only",
        action="store_true",
        help="AI 게이트를 실제 차단 모드로 사용",
    )
    parser.add_argument(
        "--ai-gate-model-path",
        type=str,
        default=None,
        help="AI 게이트 모델(.pkl) 경로",
    )
    parser.add_argument(
        "--ai-gate-threshold",
        type=float,
        default=None,
        help="AI 게이트 최소 통과 점수",
    )
    parser.add_argument(
        "--ai-gate-allowed-triggers",
        type=str,
        default=None,
        help="AI 게이트 적용 트리거 CSV (예: breakout,pullback)",
    )
    parser.add_argument(
        "--ai-gate-context-adjust",
        action="store_true",
        help="컨텍스트(고스프레드/저모멘텀)에서 AI 임계값 가산",
    )
    parser.add_argument(
        "--no-ai-gate-context-adjust",
        action="store_true",
        help="컨텍스트 기반 AI 임계값 가산 비활성화",
    )
    parser.add_argument(
        "--ai-gate-context-spread-high-pct",
        type=float,
        default=None,
        help="컨텍스트 가산 기준 스프레드 하한",
    )
    parser.add_argument(
        "--ai-gate-context-pct-change-low",
        type=float,
        default=None,
        help="컨텍스트 가산 기준 60초 상승률 상한",
    )
    parser.add_argument(
        "--ai-gate-context-threshold-add",
        type=float,
        default=None,
        help="컨텍스트 조건 1개당 AI 임계값 가산치",
    )
    parser.add_argument(
        "--ai-gate-context-threshold-max",
        type=float,
        default=None,
        help="컨텍스트 가산 후 AI 임계값 상한",
    )
    parser.add_argument(
        "--segment-model-gate",
        action="store_true",
        help="세그먼트 모델 기반 진입 게이트 활성화",
    )
    parser.add_argument(
        "--no-segment-model-gate",
        action="store_true",
        help="세그먼트 모델 기반 진입 게이트 비활성화",
    )
    parser.add_argument(
        "--segment-model-gate-shadow-only",
        action="store_true",
        help="세그먼트 모델 게이트는 기록만 하고 실제 차단하지 않음",
    )
    parser.add_argument(
        "--no-segment-model-gate-shadow-only",
        action="store_true",
        help="세그먼트 모델 게이트를 실제 차단 모드로 사용",
    )
    parser.add_argument(
        "--segment-model-path",
        type=str,
        default=None,
        help="세그먼트 모델(.pkl) 경로",
    )
    parser.add_argument(
        "--segment-model-threshold",
        type=float,
        default=None,
        help="세그먼트 모델 최소 통과 점수(확률)",
    )
    parser.add_argument(
        "--segment-model-allowed-triggers",
        type=str,
        default=None,
        help="세그먼트 모델 게이트 적용 트리거 CSV (예: pullback)",
    )
    parser.add_argument(
        "--segment-model-gate-mode",
        type=str,
        choices=("shadow", "soft", "hard"),
        default=None,
        help="세그먼트 모델 게이트 모드(shadow/soft/hard)",
    )
    parser.add_argument(
        "--segment-model-soft-block-threshold",
        type=float,
        default=None,
        help="soft 모드에서 이 점수 미만은 진입 차단",
    )
    parser.add_argument(
        "--segment-model-size-low-threshold",
        type=float,
        default=None,
        help="soft 모드 low 사이징 임계값",
    )
    parser.add_argument(
        "--segment-model-size-mid-threshold",
        type=float,
        default=None,
        help="soft 모드 mid 사이징 임계값",
    )
    parser.add_argument(
        "--segment-model-size-low-mult",
        type=float,
        default=None,
        help="soft 모드 low 구간 포지션 배수",
    )
    parser.add_argument(
        "--segment-model-size-mid-mult",
        type=float,
        default=None,
        help="soft 모드 mid 구간 포지션 배수",
    )
    parser.add_argument(
        "--segment-model-rollback",
        action="store_true",
        help="세그먼트 모델 자동 롤백(성능 악화 시 shadow 강등) 활성화",
    )
    parser.add_argument(
        "--no-segment-model-rollback",
        action="store_true",
        help="세그먼트 모델 자동 롤백 비활성화",
    )
    parser.add_argument(
        "--segment-insights",
        action="store_true",
        help="세그먼트 인사이트(JSON) 기반 rule-score 가중치 활성화",
    )
    parser.add_argument(
        "--no-segment-insights",
        action="store_true",
        help="세그먼트 인사이트 기반 가중치 비활성화",
    )
    parser.add_argument(
        "--segment-insights-path",
        type=str,
        default=None,
        help="세그먼트 인사이트 JSON 파일 경로",
    )
    parser.add_argument(
        "--segment-insights-max-boost",
        type=float,
        default=None,
        help="세그먼트 인사이트 가중치 최대 절대값",
    )
    parser.add_argument(
        "--spike-confirm-imbalance-min",
        type=float,
        default=None,
        help="확인 단계 최소 체결 불균형",
    )
    parser.add_argument(
        "--strategy-mode",
        type=str,
        choices=("breakout", "hybrid", "pullback_shadow", "pullback_only"),
        default=None,
        help="전략 모드 선택 (breakout/hybrid/pullback_shadow/pullback_only)",
    )
    parser.add_argument(
        "--pullback-min-ratio",
        type=float,
        default=None,
        help="Pullback 최소 되돌림 비율 (예: 0.30)",
    )
    parser.add_argument(
        "--pullback-spike-min-pct",
        type=float,
        default=None,
        help="Pullback arm 시작 최소 60초 상승률",
    )
    parser.add_argument(
        "--pullback-max-ratio",
        type=float,
        default=None,
        help="Pullback 최대 되돌림 비율 (예: 0.55)",
    )
    parser.add_argument(
        "--pullback-entry-min-ratio",
        type=float,
        default=None,
        help="Pullback 진입 시점 최소 되돌림 비율(<=0이면 pullback-min-ratio 사용)",
    )
    parser.add_argument(
        "--pullback-entry-max-ratio",
        type=float,
        default=None,
        help="Pullback 진입 시점 최대 되돌림 비율(<=0이면 pullback-max-ratio 사용)",
    )
    parser.add_argument(
        "--pullback-confirm-cvd10-min",
        type=float,
        default=None,
        help="Pullback 확인 단계 최소 CVD(10s)",
    )
    parser.add_argument(
        "--pullback-max-spread-pct",
        type=float,
        default=None,
        help="Pullback 진입 허용 최대 스프레드 비율",
    )
    parser.add_argument(
        "--pullback-imbalance-max",
        type=float,
        default=None,
        help="Pullback 진입 허용 최대 체결 불균형(과열 구간 차단, <=0 비활성)",
    )
    parser.add_argument(
        "--pullback-confirm-cvd-slope-min",
        type=float,
        default=None,
        help="Pullback 확인 단계 최소 CVD 기울기(30s)",
    )
    parser.add_argument(
        "--pullback-confirm-cvd-slope-max",
        type=float,
        default=None,
        help="Pullback 진입 최대 CVD slope 상한 (초과 시 과열 진입 차단, 0 또는 미설정 시 비활성)",
    )
    parser.add_argument(
        "--pullback-entry-pa-min",
        type=float,
        default=None,
        help="Pullback 진입 최소 PA",
    )
    parser.add_argument(
        "--pullback-entry-pct-change-min",
        type=float,
        default=None,
        help="Pullback 진입 최소 60초 상승률",
    )
    parser.add_argument(
        "--pullback-entry-pct-change-max",
        type=float,
        default=None,
        help="Pullback 진입 최대 60초 상승률 상한 (이 값 초과 시 고점 추격 진입 차단, 0 또는 미설정 시 비활성)",
    )
    parser.add_argument(
        "--pullback-entry-pct-change-floor",
        type=float,
        default=None,
        help="Pullback 진입 60초 급락 차단 하한 (음수로 설정, e.g., -0.015 = -1.5%% 이하 급락 시 차단, 0 또는 미설정 시 비활성)",
    )
    parser.add_argument(
        "--pullback-confirm-cvd10-mid-min",
        type=float,
        default=None,
        help="Pullback mid 티어 CVD10 극단 음수 차단 (음수로 설정, e.g., -10000, 0 또는 미설정 시 비활성)",
    )
    parser.add_argument(
        "--pullback-cvd10-deep-slope-exempt-min",
        type=float,
        default=None,
        help="deep 티어 cvd10<0 차단 시 slope≥이 값이면 면제 (0=비활성, e.g., 5000)",
    )
    parser.add_argument(
        "--pullback-momentum-quality-min",
        type=float,
        default=None,
        help="복합 모멘텀 품질 하한: slope 이 값 이상 OR cvd10>bypass 이어야 진입 허용 (0=비활성, e.g., 300)",
    )
    parser.add_argument(
        "--pullback-cvd-slope-miss-streak-max",
        type=int,
        default=None,
        help="[2026-04-27] cvd_slope_30s missing 연속 허용 최대 횟수 (0=비활성, e.g., 20). 이 횟수 이상 연속 missing 시 진입 보류.",
    )
    parser.add_argument(
        "--pullback-momentum-cvd10-bypass",
        type=float,
        default=None,
        help="cvd10이 이 값 이상이면 slope 품질 조건 면제 (0=비활성, e.g., 50000)",
    )
    parser.add_argument(
        "--pullback-entry-rvi-max",
        type=float,
        default=None,
        help="Pullback 진입 허용 최대 RVI(과열 차단, <=0 비활성)",
    )
    parser.add_argument(
        "--pullback-min-spike-drop-pct",
        type=float,
        default=None,
        help="진입 시 현재가가 spike_high 대비 이 비율 이상 하락하지 않으면 차단 (CFG형 고점 추격 방지, 0 비활성)",
    )
    parser.add_argument(
        "--pullback-entry-recent-high-lookback-sec",
        type=float,
        default=None,
        help="최근 N초 최고가 근접 차단 lookback 시간 (0 비활성)",
    )
    parser.add_argument(
        "--pullback-entry-max-pct-from-recent-high",
        type=float,
        default=None,
        help="현재가가 최근 N초 최고가의 (1-이 값) 이상이면 진입 차단 (0 비활성)",
    )
    parser.add_argument(
        "--pullback-max-wait-sec",
        type=float,
        default=None,
        help="Pullback 상태 최대 대기 시간(초)",
    )
    parser.add_argument(
        "--pullback-ready-ttl-sec",
        type=float,
        default=None,
        help="READY_TO_ENTER 유지 최대 시간(초). 초과 시 지연 진입 방지 위해 리셋",
    )
    parser.add_argument(
        "--pullback-block-scenarios",
        type=str,
        default=None,
        help="pullback 진입 차단 시나리오 CSV (예: S4_LOW_MOMO,S0_BASE)",
    )
    parser.add_argument(
        "--pullback-limit-offset-pct",
        type=float,
        default=None,
        help="풀백 진입 시 현재가 대비 이 비율 낮은 지정가 매수 (0이면 기존 market_buy, 예: 0.005)",
    )
    parser.add_argument(
        "--pullback-limit-timeout-sec",
        type=float,
        default=None,
        help="풀백 지정가 주문 미체결 취소 대기 시간 초 (기본 15)",
    )
    parser.add_argument(
        "--pullback-rvi-recovery-min-ratio",
        type=float,
        default=None,
        help="MTF 바닥 감지: N분 내 RVI 최솟값 대비 현재 RVI 회복 배율 기준 (기본 1.5)",
    )
    parser.add_argument(
        "--pullback-rvi-recovery-lookback-sec",
        type=float,
        default=None,
        help="MTF 바닥 감지: RVI 회복 비교 룩백 초 (기본 300 = 5분)",
    )
    parser.add_argument(
        "--breakout-max-arm-age-sec",
        type=float,
        default=None,
        help="breakout ARM 발생 후 이 초를 초과하면 진입 차단 (0이면 비활성, 기본 0)",
    )
    parser.add_argument(
        "--vol-ratio-rvi-min",
        type=float,
        default=None,
        help="거래량 폭발 감지: 과거 window 대비 RVI 배율 최솟값 (기본 3.0배)",
    )
    parser.add_argument(
        "--vol-ratio-rvi-window-sec",
        type=float,
        default=None,
        help="거래량 폭발 감지: 비교 기준 window (초, 기본 60.0)",
    )
    parser.add_argument(
        "--pullback-swing-arm",
        action="store_true",
        default=False,
        help="Swing High 기반 눌림목 감지 활성화 (1분봉 스파이크 없이도 눌림 인식)",
    )
    parser.add_argument(
        "--pullback-swing-lookback-sec",
        type=float,
        default=None,
        help="Swing High 탐색 룩백 초 (기본 600 = 10분)",
    )
    parser.add_argument(
        "--pullback-swing-min-drop-pct",
        type=float,
        default=None,
        help="Swing High 대비 최소 하락률 (기본 0.015 = 1.5%%)",
    )
    parser.add_argument(
        "--pullback-price-bottom",
        action="store_true",
        default=False,
        help="가격 바닥 반등(Ah-ha point) 감지 활성화",
    )
    parser.add_argument(
        "--pullback-price-bottom-lookback-sec",
        type=float,
        default=None,
        help="바닥 반등 감지 룩백 초 (기본 60.0)",
    )
    parser.add_argument(
        "--pullback-price-bottom-min-recovery-pct",
        type=float,
        default=None,
        help="바닥 대비 최소 반등률 (기본 0.003 = 0.3%%)",
    )
    # [P2] 가격 구간별 swing min_drop 티어
    parser.add_argument(
        "--pullback-swing-price-tier-low",
        type=float,
        default=None,
        help="저가 티어 가격 기준 (원, 기본 300.0)",
    )
    parser.add_argument(
        "--pullback-swing-price-tier-mid",
        type=float,
        default=None,
        help="중가 티어 가격 기준 (원, 기본 1000.0)",
    )
    parser.add_argument(
        "--pullback-swing-min-drop-tier-low",
        type=float,
        default=None,
        help="저가 티어 최소 낙폭 (기본 0.035 = 3.5%%, 0 = 비활성)",
    )
    parser.add_argument(
        "--pullback-swing-min-drop-tier-mid",
        type=float,
        default=None,
        help="중가 티어 최소 낙폭 (기본 0.025 = 2.5%%, 0 = 비활성)",
    )
    # [P3] 스파이크 비례 최소 되돌림 비율
    parser.add_argument(
        "--pullback-swing-spike-depth-ratio",
        type=float,
        default=None,
        help="스파이크 비례 최소 되돌림 비율 (기본 0.0 = 비활성, 예 0.45)",
    )
    # [P4] AH-HA recovery 가격 티어
    parser.add_argument(
        "--pullback-price-bottom-recovery-tier-low",
        type=float,
        default=None,
        help="AH-HA 저가 티어 최소 반등률 (기본 0.012 = 1.2%%, 0 = 비활성)",
    )
    parser.add_argument(
        "--pullback-price-bottom-recovery-tier-mid",
        type=float,
        default=None,
        help="AH-HA 중가 티어 최소 반등률 (기본 0.008 = 0.8%%, 0 = 비활성)",
    )
    # [P5] 분봉 누적 눌림목 검증
    parser.add_argument(
        "--pullback-swing-min-age-sec",
        type=float,
        default=None,
        help="고점 이후 최소 경과 시간 초 (기본 0.0 = 비활성, 예 120.0)",
    )
    parser.add_argument(
        "--pullback-swing-min-decline-steps",
        type=int,
        default=None,
        help="최소 하락 분봉 단계 수 (기본 0 = 비활성, 예 2)",
    )
    parser.add_argument(
        "--pullback-swing-rvi-min",
        type=float,
        default=None,
        help="SWING ARM 전용 RVI 하한 (기본 0.0 = rvi_threshold 공용, 예 0.70)",
    )
    parser.add_argument(
        "--pullback-swing-max-wait-sec",
        type=float,
        default=None,
        help="SWING 진입 전용 최대 대기 시간 초 (기본 0.0 = pullback_max_wait_sec 공용, 예 600.0)",
    )
    # 시장 레짐별 파라미터 완화 (top1 24h 변동률 기반)
    parser.add_argument(
        "--pullback-low-regime-threshold",
        type=float,
        default=None,
        help="일반(저변동) 레짐 판단 기준: top1 24h 변동률 (예 0.30 = 30%, 0 = 비활성)",
    )
    parser.add_argument(
        "--pullback-low-regime-swing-drop-low",
        type=float,
        default=None,
        help="일반 레짐 LOW-tier SWING 최소 낙폭 (예 0.015 = 1.5%, 0 = 비활성)",
    )
    parser.add_argument(
        "--pullback-low-regime-spike-arm-pct",
        type=float,
        default=None,
        help="일반 레짐 spike_arm_change_min_pct (예 0.006 = 0.6%, 0 = 비활성)",
    )
    parser.add_argument(
        "--pullback-low-regime-spike-min-pct",
        type=float,
        default=None,
        help="일반 레짐 pullback_spike_min_pct (예 0.006 = 0.6%, 0 = 비활성)",
    )
    # [2026-04-15] T6: 거래량 가속 + 가격 모멘텀 신호 파라미터
    parser.add_argument(
        "--vol-accel-window-sec",
        type=float,
        default=None,
        help="거래량 가속 감지 창 (0=비활성, 예: 180 → 3분 창에서 RVI 단조 증가 확인)",
    )
    parser.add_argument(
        "--price-mom-short-sec",
        type=float,
        default=None,
        help="가격 모멘텀 단기 창 (0=비활성, 예: 30 → 30초 전 가격)",
    )
    parser.add_argument(
        "--price-mom-long-sec",
        type=float,
        default=None,
        help="가격 모멘텀 장기 창 (예: 90 → 90초 전 가격, price-mom-short-sec와 함께 사용)",
    )
    # [2026-04-15] T4: SWING ARM RVI 조건 이중화
    parser.add_argument(
        "--pullback-swing-rvi-min-deep",
        type=float,
        default=None,
        help="SWING ARM 깊은 하락 시 낮은 RVI 임계값 (0=비활성, 예: 0.30)",
    )
    parser.add_argument(
        "--pullback-swing-deep-drop-threshold",
        type=float,
        default=None,
        help="깊은 하락 판정 기준 낙폭 (0=비활성, 예: 0.10 = 10%)",
    )
    # [2026-04-15] T1: 바닥 거래량 폭발 신호
    parser.add_argument(
        "--vol-exhaust-window-sec",
        type=float,
        default=None,
        help="거래량 폭발 감지 창 (0=비활성, 예: 180)",
    )
    parser.add_argument(
        "--vol-exhaust-min-peak-ratio",
        type=float,
        default=None,
        help="배경 RVI 대비 peak RVI 최소 배수 (예: 3.0)",
    )
    parser.add_argument(
        "--vol-exhaust-max-dist-pct",
        type=float,
        default=None,
        help="창 내 최저가 대비 현재가 최대 거리 (예: 0.015 = 1.5%)",
    )
    # [2026-04-15] T2: SWING 깊은 하락 전용 pct_change_60s 완화
    parser.add_argument(
        "--pullback-swing-entry-pct-min",
        type=float,
        default=None,
        help="SWING deep 전용 pct_change_60s 임계값 (예: -0.003 = -0.3%, 0=비활성)",
    )
    # [2026-04-16] 풀백 3단계 Depth Tier 시스템
    parser.add_argument(
        "--pullback-depth-shallow-max",
        type=float,
        default=None,
        help="Shallow tier 상한 낙폭 비율 (예: 0.08 = 8%, 기본 0.08)",
    )
    parser.add_argument(
        "--pullback-depth-mid-max",
        type=float,
        default=None,
        help="Mid tier 상한 낙폭 비율 (예: 0.18 = 18%, 기본 0.18)",
    )
    parser.add_argument(
        "--pullback-depth-shallow-budget-mult",
        type=float,
        default=None,
        help="Shallow tier 포지션 배수 (예: 0.6, 기본 0.6)",
    )
    parser.add_argument(
        "--pullback-depth-mid-budget-mult",
        type=float,
        default=None,
        help="Mid tier 포지션 배수 (기본 1.0)",
    )
    parser.add_argument(
        "--pullback-depth-deep-budget-mult",
        type=float,
        default=None,
        help="Deep tier 포지션 배수 (기본 1.0, TP/SL로 차별화)",
    )
    # [2026-05-02] Golden v3 — 5단계 티어 (Tiny/Mini/Shallow/Mid/Deep)
    parser.add_argument(
        "--pullback-depth-tiny-max",
        type=float,
        default=None,
        help="Tiny tier 상한 낙폭 (예: 0.025 = 2.5%%, 1.0~2.5%% 구간)",
    )
    parser.add_argument(
        "--pullback-depth-mini-max",
        type=float,
        default=None,
        help="Mini tier 상한 낙폭 (예: 0.04 = 4%%, 2.5~4%% 구간)",
    )
    parser.add_argument(
        "--pullback-tier-tiny-position-mult",
        type=float,
        default=None,
        help="Tiny tier 포지션 배수 (기본 0.3)",
    )
    parser.add_argument(
        "--pullback-tier-mini-position-mult",
        type=float,
        default=None,
        help="Mini tier 포지션 배수 (기본 0.5)",
    )
    # [2026-05-02 v3.5] Golden v3.5 — Armed-Window 진입 confirmation
    parser.add_argument(
        "--golden-v3-armed-enabled",
        dest="golden_v3_armed_enabled",
        action="store_true",
        help="v3 점수 통과 후 즉시 진입 대신 추가 하락→횡보→반등 전환 확인 후 진입",
    )
    parser.add_argument(
        "--no-golden-v3-armed-enabled",
        dest="golden_v3_armed_enabled",
        action="store_false",
        help="armed-window confirmation 비활성 (v3 통과 시 즉시 진입)",
    )
    parser.set_defaults(golden_v3_armed_enabled=None)
    parser.add_argument(
        "--golden-v3-armed-max-wait-sec",
        type=float,
        default=None,
        help="armed 상태 최대 대기 시간 (초과 시 disarm, 기본 180s)",
    )
    parser.add_argument(
        "--golden-v3-armed-required-drop-pct",
        type=float,
        default=None,
        help="armed 이후 진입에 필요한 최소 추가 하락률 (기본 0.003 = 0.3%%)",
    )
    parser.add_argument(
        "--golden-v3-armed-reject-drop-pct",
        type=float,
        default=None,
        help="armed 가격 대비 추가 하락이 이 값 이상이면 진입 취소 (기본 0.005 = 0.5%%)",
    )
    parser.add_argument(
        "--golden-v3-armed-uptrend-window-sec",
        type=float,
        default=None,
        help="직전 양봉 확인 윈도우 (기본 30s)",
    )
    # [2026-05-04 v4.0 Floor Detection Phase 2] V자 반등 + CVD turn + RVI 비과열
    parser.add_argument(
        "--golden-v3-armed-v-drop-pct",
        type=float,
        default=None,
        help="armed 대비 최저점 V자 드롭 임계 (기본 0.0010 = 0.10%%)",
    )
    parser.add_argument(
        "--golden-v3-armed-v-recovery-pct",
        type=float,
        default=None,
        help="V자 최저점 대비 현재가 회복 임계 (기본 0.0015 = 0.15%%)",
    )
    parser.add_argument(
        "--golden-v3-armed-cvd-turn-window-sec",
        type=float,
        default=None,
        help="CVD turn 분석 윈도우 (기본 30s, 확장 슬롯)",
    )
    parser.add_argument(
        "--golden-v3-armed-intra-rvi-max",
        type=float,
        default=None,
        help="intra_rvi_projected 상한 (기본 5.0, 이상이면 과열로 차단)",
    )
    # [v4.1] armed 시점 *이전* V자 검증 (직전 N초 시계열에서 V자 패턴 식별)
    parser.add_argument(
        "--golden-v3-armed-prior-window-sec",
        type=float,
        default=None,
        help="armed 시점에서 과거 시계열 분석 윈도우 (기본 60초)",
    )
    parser.add_argument(
        "--golden-v3-armed-prior-drop-min-pct",
        type=float,
        default=None,
        help="직전 윈도우 내 V자 최소 drop (기본 0.005 = -0.5%%)",
    )
    parser.add_argument(
        "--golden-v3-armed-recovery-min-pct",
        type=float,
        default=None,
        help="V자 최저점 대비 현재가 최소 회복률 (기본 0.002 = +0.2%%)",
    )
    parser.add_argument(
        "--golden-v3-armed-recovery-max-pct",
        type=float,
        default=None,
        help="V자 최저점 대비 현재가 최대 회복률 (기본 0.010 = +1.0%%, 이상이면 추격 차단)",
    )
    # [F2] 저가 코인 tick 슬리피지 가드
    parser.add_argument(
        "--golden-v3-min-tick-pct",
        type=float,
        default=None,
        help="진입 차단 임계: tick_size/price >= 임계면 진입 거부 (기본 0.003 = 0.3%%, 0=비활성)",
    )
    # [F5] gv3 D 차원 + intra_rvi_projected 최소 컨텍스트
    parser.add_argument(
        "--golden-v3-dim-d-min",
        type=float,
        default=None,
        help="gv3 D 차원(컨텍스트) 최소값 (기본 5.0, 0=비활성)",
    )
    parser.add_argument(
        "--golden-v3-intra-rvi-projected-min",
        type=float,
        default=None,
        help="intra_rvi_projected 최소값 — D 미달이어도 이 값 이상이면 통과 (기본 3.0, 0=비활성)",
    )
    # [2026-04-17] Tier 경계 차등화: 최소 낙폭(노이즈 차단) + Tier별 ratio/imb/cvd10 차등
    parser.add_argument(
        "--pullback-depth-min",
        type=float,
        default=None,
        help="풀백 진입 최소 낙폭 (예: 0.08 = 8% 미만은 진입 차단)",
    )
    parser.add_argument(
        "--pullback-tier-shallow-ratio-min",
        type=float,
        default=None,
        help="Shallow tier ratio(회복비율) 최소값 (예: 0.50)",
    )
    parser.add_argument(
        "--pullback-tier-mid-ratio-min",
        type=float,
        default=None,
        help="Mid tier ratio 최소값 (예: 0.45)",
    )
    parser.add_argument(
        "--pullback-tier-deep-ratio-min",
        type=float,
        default=None,
        help="Deep tier ratio 최소값 (예: 0.35)",
    )
    parser.add_argument(
        "--pullback-tier-shallow-imb-mult",
        type=float,
        default=None,
        help="Shallow tier imbalance 배수 (trade_imbalance_threshold에 곱함, 기본 1.0)",
    )
    parser.add_argument(
        "--pullback-tier-mid-imb-mult",
        type=float,
        default=None,
        help="Mid tier imbalance 배수 (예: 0.75)",
    )
    parser.add_argument(
        "--pullback-tier-deep-imb-mult",
        type=float,
        default=None,
        help="Deep tier imbalance 배수 (예: 0.60)",
    )
    parser.add_argument(
        "--pullback-tier-shallow-cvd10-mult",
        type=float,
        default=None,
        help="Shallow tier CVD10 배수 (pullback_confirm_cvd10_min에 곱함, 기본 1.0)",
    )
    parser.add_argument(
        "--pullback-tier-mid-cvd10-mult",
        type=float,
        default=None,
        help="Mid tier CVD10 배수 (예: 0.70)",
    )
    parser.add_argument(
        "--pullback-tier-deep-cvd10-mult",
        type=float,
        default=None,
        help="Deep tier CVD10 배수 (예: 0.50)",
    )
    # [2026-04-17] 시동 시 3시간 분봉 백필 — pullback_swing_lookback_sec=10800 워밍업 제거
    parser.add_argument(
        "--backfill-lookback-minutes",
        type=int,
        default=None,
        help="시동/신규 마켓 백필 시 가져올 과거 분봉 수 (기본 185 = 3시간+5분 버퍼)",
    )
    parser.add_argument(
        "--backfill-concurrency",
        type=int,
        default=None,
        help="마켓 백필 동시성 (기본 8, 업비트 10req/s 안전 마진)",
    )
    parser.add_argument(
        "--backfill-ticks-per-minute",
        type=int,
        default=None,
        help="분봉당 price_ticks 주입 포인트 수 (1=close만, 2=high+close, 3=high+close+low)",
    )
    # [2026-04-17] Coin Profile Adaptive Pullback (Hybrid 3축: Rank × ATR × Price)
    parser.add_argument(
        "--coin-profile-adaptive",
        action="store_true",
        help="코인 프로필 기반 adaptive 임계값 활성화 (Hybrid: 24h rank × 1h ATR × 가격대)",
    )
    parser.add_argument(
        "--no-coin-profile-adaptive",
        action="store_true",
        help="코인 프로필 비활성화 → 기존 글로벌 임계값 100% 복귀 (롤백 토글)",
    )
    parser.add_argument(
        "--coin-profile-cache-ttl-sec",
        type=float,
        default=None,
        help="CoinProfileResolver 마켓별 프로필 캐시 TTL (초, 기본 60)",
    )
    parser.add_argument(
        "--pullback-m-of-n-threshold",
        type=int,
        default=None,
        help="프로필 없음 fallback 시 M-of-N 보조필터 임계값 (2~4, 기본 3)",
    )
    parser.add_argument(
        "--pullback-tier-escalation-hold-max-sec",
        type=float,
        default=None,
        help="티어 진화(터닝포인트) 감지 hard-hold 최대 시간 (초, 기본 180)",
    )
    # CVD slope 반전 감지 (음→양 전환)
    parser.add_argument(
        "--pullback-cvd-slope-reversal",
        action="store_true",
        help="CVD slope 음→양 반전 감지 활성화 (AH-HA 보조 신호)",
    )
    parser.add_argument(
        "--no-pullback-cvd-slope-reversal",
        action="store_true",
        help="CVD slope 반전 감지 비활성화",
    )
    parser.add_argument(
        "--pullback-cvd-slope-reversal-window-sec",
        type=float,
        default=None,
        help="CVD slope 반전 감지 창 (초, 기본 60.0)",
    )
    # BTC 중기 하락 레짐 필터
    parser.add_argument(
        "--btc-trend-block-pct-5m",
        type=float,
        default=None,
        help="BTC 5분 변화율 하한 (예 -0.015 = -1.5%%, 0.0이면 비활성)",
    )
    parser.add_argument(
        "--btc-trend-block-pct-15m",
        type=float,
        default=None,
        help="BTC 15분 변화율 하한 (예 -0.025 = -2.5%%, 0.0이면 비활성)",
    )
    parser.add_argument(
        "--loss-regression-block",
        action="store_true",
        help="손실 회귀 기반 시나리오/시간대 블록 활성화",
    )
    parser.add_argument(
        "--no-loss-regression-block",
        action="store_true",
        help="손실 회귀 기반 블록 비활성화",
    )
    parser.add_argument(
        "--loss-regression-block-path",
        type=str,
        default=None,
        help="손실 회귀 블록 json 경로",
    )
    parser.add_argument(
        "--pullback-rule-score-gate",
        action="store_true",
        help="Pullback rule-score 소프트 게이트 활성화",
    )
    parser.add_argument(
        "--no-pullback-rule-score-gate",
        action="store_true",
        help="Pullback rule-score 소프트 게이트 비활성화",
    )
    parser.add_argument(
        "--pullback-rule-score-min",
        type=float,
        default=None,
        help="Pullback rule-score 최소 통과 점수(0~100)",
    )
    parser.add_argument(
        "--pullback-deep-rule-score-min",
        type=float,
        default=None,
        help="Deep 티어 전용 rule-score 최소값 (0=비활성, deep 진입에만 추가 적용)",
    )
    # ── 황금 진입점 복합 게이트 ────────────────────────────────────────────
    parser.add_argument(
        "--golden-score-min",
        type=int,
        default=None,
        help="황금 진입점 복합 게이트 최소 별점 (0=비활성, 4=4성이상 진입허용)",
    )
    parser.add_argument(
        "--golden-score-rvi-min",
        type=float,
        default=None,
        help="★1 RVI 하한 (기본 2.0)",
    )
    parser.add_argument(
        "--golden-score-cvd-krw-min",
        type=float,
        default=None,
        help="★2 CVD KRW 하한 (0=비활성, 단위: KRW)",
    )
    parser.add_argument(
        "--golden-score-depth-min",
        type=float,
        default=None,
        help="★3 pullback_depth 하한 (기본 0.09 = 9%%)",
    )
    parser.add_argument(
        "--golden-score-rule-min",
        type=float,
        default=None,
        help="★4 rule_score 하한 (기본 60.0)",
    )
    parser.add_argument(
        "--golden-score-pct-floor",
        type=float,
        default=None,
        help="★5 pct_change 하한 (기본 -0.003 = -0.3%%)",
    )
    parser.add_argument(
        "--golden-score-intra-rvi-max",
        type=float,
        default=None,
        help="★5 intra_rvi 이상값 상한 (기본 50.0, 초과 시 노이즈 차단)",
    )
    parser.add_argument(
        "--golden-score-depth-hard-min",
        type=float,
        default=None,
        help="depth 선행 하드 게이트: 이 값 미만 시 golden_score 계산 전 즉시 차단 (0=비활성, 예: 0.08 = 8%%)",
    )
    parser.add_argument(
        "--golden-score-ratio-penalty",
        action="store_true",
        default=None,
        help="pullback_ratio >= 1.0 시 golden_score -1점 패널티 활성화",
    )
    # ── 9성 확장 게이트 신규 인자 ────────────────────────────────────────────
    parser.add_argument(
        "--golden-score-pct-min",
        type=float,
        default=None,
        help="★5 pct_change30s 하한 (0.0=양수 필수, 기존 pct_floor 대체)",
    )
    parser.add_argument(
        "--golden-score-pa-min",
        type=float,
        default=None,
        help="★7 pa(가격 가속도) 하한 (0.0=pa>0 양수 필수, -1=비활성)",
    )
    parser.add_argument(
        "--golden-score-cvd-slope-min",
        type=float,
        default=None,
        help="★8 cvd_slope_30s 하한 (-1=비활성, 예: 1000)",
    )
    parser.add_argument(
        "--golden-score-segment-min",
        type=float,
        default=None,
        help="★9 segment_model_score 하한 (0=비활성, 예: 0.80)",
    )
    parser.add_argument(
        "--golden-score-ratio-threshold",
        type=float,
        default=None,
        help="ratio 패널티 임계값 (기본 1.0, 강화: 0.99)",
    )
    # ── 필수 별점 인자 ─────────────────────────────────────────────────────────
    parser.add_argument(
        "--golden-score-pa-mandatory",
        action="store_true",
        default=False,
        help="★7 pa 필수화: pa <= pa_min 이면 즉시 차단 (golden_mandatory_fail)",
    )
    parser.add_argument(
        "--golden-score-cvd-slope-mandatory",
        action="store_true",
        default=False,
        help="★8 cvd_slope 필수화: cvd_slope < slope_min 이면 즉시 차단 (golden_mandatory_fail)",
    )
    # [2026-04-30] 적응형 지표 인자
    parser.add_argument(
        "--golden-score-rvi-max", type=float, default=None,
        help="★1 RVI 상한 (global; CoinProfile이 있으면 override됨, 예: 2.0)",
    )
    parser.add_argument(
        "--golden-score-rvi-percentile-min", type=float, default=None,
        help="★1 RVI 백분위 하한 (0.0=비활성, 예: 0.70)",
    )
    parser.add_argument(
        "--golden-score-cvd-relative-min", type=float, default=None,
        help="★2 CVD relative ratio 하한 (0.0=비활성, 예: 1.5 = 코인 평균 1.5배)",
    )
    parser.add_argument(
        "--golden-score-pa-relative-min", type=float, default=None,
        help="★7 PA relative ratio 하한 (0.0=비활성, 예: 1.0)",
    )
    parser.add_argument(
        "--golden-score-slope-relative-min", type=float, default=None,
        help="★8 CVD slope relative ratio 하한 (0.0=비활성, 예: 1.5)",
    )
    # [2026-04-30] 연속 SL 쿨다운 인자
    parser.add_argument(
        "--market-sl-streak-cooldown", action="store_true", default=False,
        help="동일 코인 연속 SL 쿨다운 활성화",
    )
    parser.add_argument(
        "--market-sl-streak-count", type=int, default=None,
        help="연속 SL 기준 횟수 (예: 2)",
    )
    parser.add_argument(
        "--market-sl-streak-cooldown-sec", type=float, default=None,
        help="연속 SL 쿨다운 시간(초) (예: 14400 = 4시간)",
    )
    # [2026-04-30] 24h 급락 코인 필터 인자
    parser.add_argument(
        "--market-crash-coin-24h-pct", type=float, default=None,
        help="24h 급락 코인 필터 임계값 (예: -0.10 = -10%% 이하 시 발동, 0.0=비활성)",
    )
    parser.add_argument(
        "--market-crash-coin-golden-bump", type=int, default=None,
        help="급락 코인 발동 시 처리: 0=차단, 1=golden_min+1",
    )
    # [2026-04-30] price_bottom CVD 확인 인자
    parser.add_argument(
        "--pullback-price-bottom-cvd-confirm-min", type=float, default=None,
        help="price_bottom_ok CVD 확인 최소값 (0=비활성, 예: 25000)",
    )
    # ── 행동 제어 인자 ────────────────────────────────────────────────────────
    parser.add_argument(
        "--market-reentry-cooldown-sec",
        type=float,
        default=None,
        help="동일 종목 청산 후 재진입 쿨다운 초 (0=비활성, 권장: 1800)",
    )
    parser.add_argument(
        "--market-daily-entry-limit",
        type=int,
        default=None,
        help="당일 동일 종목 최대 진입 수 (0=비활성, 예: 3)",
    )
    parser.add_argument(
        "--market-daily-limit-golden-bump",
        type=int,
        default=None,
        help="당일 진입 초과 시 golden_score_min 증가량 (기본 1)",
    )
    parser.add_argument(
        "--market-hotcoin-24h-pct",
        type=float,
        default=None,
        help="급등 종목 임계값 24h 변동률 (0=비활성, 예: 0.30 = +30%%)",
    )
    parser.add_argument(
        "--market-hotcoin-golden-bump",
        type=int,
        default=None,
        help="급등 종목 시 golden_score_min 증가량 (기본 1)",
    )
    # ── SC10 MTF 추세 진입 채널 ────────────────────────────────────────────
    parser.add_argument(
        "--sc10",
        action="store_true",
        help="SC10 MTF 추세 진입 채널 활성화",
    )
    parser.add_argument(
        "--no-sc10",
        action="store_true",
        help="SC10 MTF 추세 진입 채널 비활성화",
    )
    parser.add_argument(
        "--sc10-pct-1h-min",
        type=float,
        default=None,
        help="SC10: 1h 등락률 최소값 (기본 0.006)",
    )
    parser.add_argument(
        "--sc10-rvi-min",
        type=float,
        default=None,
        help="SC10: RVI 최소값 (기본 0.96)",
    )
    parser.add_argument(
        "--sc10-max-spread-pct",
        type=float,
        default=None,
        help="SC10: 최대 스프레드 (기본 0.005)",
    )
    parser.add_argument(
        "--sc10-cooldown-sec",
        type=float,
        default=None,
        help="SC10: 동일 종목 재진입 쿨다운 초 (기본 300)",
    )
    parser.add_argument(
        "--sc10-max-hold-sec",
        type=float,
        default=None,
        help="SC10: 최대 보유 시간 초 (기본 900)",
    )
    parser.add_argument(
        "--sc10-allowed-hours",
        type=str,
        default=None,
        help="SC10: 허용 시간대 KST (쉼표 구분, 예: 1,2,4,6,9,10,11,14,15,16,18)",
    )
    parser.add_argument(
        "--sc10-ai-gate-threshold",
        type=float,
        default=None,
        help="SC10: AI Gate threshold (기본 0.40)",
    )
    parser.add_argument(
        "--sc10-ai-gate",
        action="store_true",
        help="SC10 채널에서 AI Gate 활성화",
    )
    parser.add_argument(
        "--no-sc10-ai-gate",
        action="store_true",
        help="SC10 채널에서 AI Gate 비활성화",
    )
    parser.add_argument(
        "--sc10-mtf-refresh-interval-sec",
        type=float,
        default=None,
        help="SC10 MTF 캐시 갱신 주기 초 (기본 60)",
    )

    parser.add_argument(
        "--entry-order-mode",
        type=str,
        choices=("ioc_like", "maker_first", "market_buy"),
        default=None,
        help="진입 주문 방식 선택",
    )
    parser.add_argument(
        "--maker-first-ttl-sec",
        type=float,
        default=None,
        help="maker_first 모드 지정가 대기 시간(초)",
    )
    parser.add_argument(
        "--maker-first-requote-count",
        type=int,
        default=None,
        help="maker_first 모드 지정가 재호가 횟수",
    )
    parser.add_argument(
        "--maker-first-fallback",
        action="store_true",
        help="maker_first 미체결 시 ioc_like 폴백 활성화",
    )
    parser.add_argument(
        "--no-maker-first-fallback",
        action="store_true",
        help="maker_first 미체결 시 ioc_like 폴백 비활성화",
    )
    parser.add_argument(
        "--maker-first-fallback-max-spread-pct",
        type=float,
        default=None,
        help="maker_first 폴백 허용 최대 스프레드",
    )
    parser.add_argument(
        "--bid-fee-buffer-pct",
        type=float,
        default=None,
        help="매수 주문 금액 버퍼 비율 (수수료/가격변동 완충)",
    )
    parser.add_argument(
        "--sector-pair",
        action="store_true",
        help="섹터 짝꿍(leader-laggard) 전략 활성화",
    )
    parser.add_argument(
        "--no-sector-pair",
        action="store_true",
        help="섹터 짝꿍 전략 비활성화",
    )
    parser.add_argument(
        "--sector-pair-live",
        action="store_true",
        help="섹터 짝꿍 신호를 shadow가 아닌 실진입 경로로 연결",
    )
    parser.add_argument(
        "--sector-leader-min-pct-60s",
        type=float,
        default=None,
        help="섹터 리더 최소 60초 상승률",
    )
    parser.add_argument(
        "--sector-laggard-max-pct-60s",
        type=float,
        default=None,
        help="섹터 후발주자 최대 60초 상승률",
    )
    parser.add_argument(
        "--sector-pair-cvd10-min",
        type=float,
        default=None,
        help="섹터 짝꿍 진입 최소 CVD(10s)",
    )
    parser.add_argument(
        "--sector-map-path",
        type=str,
        default=None,
        help="섹터 맵 JSON 경로",
    )
    parser.add_argument(
        "--internal-exit",
        action="store_true",
        help="메인 에이전트 내부 청산 로직 활성화(기본 비활성)",
    )
    parser.add_argument(
        "--no-internal-exit",
        action="store_true",
        help="메인 에이전트 내부 청산 로직 비활성화",
    )
    return parser.parse_args()


def run_upbit_agent(args: argparse.Namespace) -> None:
    try:
        load_dotenv(dotenv_path=CURRENT_DIR / ".env")
    except PermissionError:
        # In restricted environments (e.g., sandbox), .env access may be blocked.
        # Fallback to existing process env vars.
        pass
    if args.prompt_keys:
        if not os.getenv("UPBIT_ACCESS_KEY"):
            os.environ["UPBIT_ACCESS_KEY"] = getpass.getpass("UPBIT_ACCESS_KEY: ").strip()
        if not os.getenv("UPBIT_SECRET_KEY"):
            os.environ["UPBIT_SECRET_KEY"] = getpass.getpass("UPBIT_SECRET_KEY: ").strip()
    from upbit_agent_v6.main_agent import run_agent

    overrides: dict = {}
    if args.live:
        overrides["dry_run"] = False
    if args.markets:
        overrides["ticker_markets"] = tuple(
            m.strip() for m in args.markets.split(",") if m.strip()
        )
    if args.market_limit is not None:
        overrides["dynamic_market_limit"] = args.market_limit
    if args.min_volume is not None:
        overrides["min_krw_volume_24h"] = args.min_volume
    if args.min_change_rate is not None:
        overrides["min_change_rate"] = args.min_change_rate
    if args.console_log_sec is not None:
        overrides["console_log_sec"] = args.console_log_sec
    if args.debug_log_sec is not None:
        overrides["debug_log_sec"] = args.debug_log_sec
    if args.debug_signal_every is not None:
        overrides["debug_signal_every"] = args.debug_signal_every
    if args.order_timeout_sec is not None:
        overrides["order_timeout_sec"] = args.order_timeout_sec
    if args.max_orders_per_minute is not None:
        overrides["max_orders_per_minute"] = args.max_orders_per_minute
    if args.force_resubscribe_sec is not None:
        overrides["force_resubscribe_sec"] = max(1.0, args.force_resubscribe_sec)
    if args.ws_stale_timeout_sec is not None:
        overrides["ws_stale_timeout_sec"] = max(1.0, args.ws_stale_timeout_sec)
    if args.data_gap_sec is not None:
        overrides["data_gap_sec"] = max(1.0, args.data_gap_sec)
    if args.data_gap_reconnect_ratio is not None:
        overrides["data_gap_reconnect_ratio"] = max(0.0, min(1.0, args.data_gap_reconnect_ratio))
    if args.partial_stale_reconnect_ratio is not None:
        overrides["partial_stale_reconnect_ratio"] = max(
            0.0, min(1.0, args.partial_stale_reconnect_ratio)
        )
    if args.top_rank_stale_resubscribe_n is not None:
        overrides["top_rank_stale_resubscribe_n"] = max(0, args.top_rank_stale_resubscribe_n)
    if args.top_rank_stale_resubscribe_cooldown_sec is not None:
        overrides["top_rank_stale_resubscribe_cooldown_sec"] = max(
            0.2, args.top_rank_stale_resubscribe_cooldown_sec
        )
    if args.top_rank_data_gap_n is not None:
        overrides["top_rank_data_gap_n"] = max(0, args.top_rank_data_gap_n)
    if args.top_rank_data_gap_sec_mult is not None:
        overrides["top_rank_data_gap_sec_mult"] = max(1.0, args.top_rank_data_gap_sec_mult)
    if args.max_open_positions is not None:
        overrides["max_open_positions"] = args.max_open_positions
    if args.market_entry_cooldown_sec is not None:
        overrides["market_entry_cooldown_sec"] = args.market_entry_cooldown_sec
    if args.ioc_retry_count is not None:
        overrides["ioc_retry_count"] = args.ioc_retry_count
    if args.pullback_ioc_retry_count is not None:
        overrides["pullback_ioc_retry_count"] = args.pullback_ioc_retry_count
    if args.ioc_fail_block_count is not None:
        overrides["ioc_fail_block_count"] = args.ioc_fail_block_count
    if args.ioc_fail_block_sec is not None:
        overrides["ioc_fail_block_sec"] = args.ioc_fail_block_sec
    if args.insufficient_funds_block_sec is not None:
        overrides["insufficient_funds_block_sec"] = args.insufficient_funds_block_sec
    if args.prometheus:
        overrides["prometheus_enabled"] = True
    if args.no_prometheus:
        overrides["prometheus_enabled"] = False
    if args.prometheus_port is not None:
        overrides["prometheus_port"] = args.prometheus_port
    if args.allocation_krw is not None:
        overrides["allocation_krw"] = args.allocation_krw
    if args.allocation_ratio is not None:
        overrides["allocation_ratio"] = args.allocation_ratio
    if args.allocation_reserve_ratio is not None:
        overrides["allocation_reserve_ratio"] = max(
            0.90, min(1.0, float(args.allocation_reserve_ratio))
        )
    if args.show_balance:
        overrides["show_balance"] = True
    if args.rvi_window_minutes is not None:
        overrides["rvi_window_minutes"] = args.rvi_window_minutes
    if args.rvi_threshold is not None:
        overrides["rvi_threshold"] = args.rvi_threshold
    if args.pa_min is not None:
        overrides["pa_min"] = args.pa_min
    if args.obp_threshold is not None:
        overrides["obp_threshold"] = args.obp_threshold
    if args.obp_best_share_min is not None:
        overrides["obp_best_share_min"] = args.obp_best_share_min
    if args.max_spread_pct is not None:
        overrides["max_spread_pct"] = args.max_spread_pct
    if args.max_slippage_pct is not None:
        overrides["max_slippage_pct"] = args.max_slippage_pct
    if args.trade_imbalance_threshold is not None:
        overrides["trade_imbalance_threshold"] = args.trade_imbalance_threshold
    if args.trade_imbalance_cap is not None:
        overrides["trade_imbalance_cap"] = args.trade_imbalance_cap
    if args.zone1_min_pct is not None:
        overrides["zone1_min_pct"] = args.zone1_min_pct
    if args.zone1_max_pct is not None:
        overrides["zone1_max_pct"] = args.zone1_max_pct
    if args.zone2_min_pct is not None:
        overrides["zone2_min_pct"] = args.zone2_min_pct
    if args.zone2_max_pct is not None:
        overrides["zone2_max_pct"] = args.zone2_max_pct
    if args.zone3_block_pct is not None:
        overrides["zone3_block_pct"] = args.zone3_block_pct
    if args.spike_arm:
        overrides["spike_arm_enabled"] = True
    if args.no_spike_arm:
        overrides["spike_arm_enabled"] = False
    if args.spike_arm_rvi_min is not None:
        overrides["spike_arm_rvi_min"] = args.spike_arm_rvi_min
    if args.spike_arm_change_min_pct is not None:
        overrides["spike_arm_change_min_pct"] = args.spike_arm_change_min_pct
    if args.spike_arm_imbalance_min is not None:
        overrides["spike_arm_trade_imbalance_min"] = args.spike_arm_imbalance_min
    if args.spike_arm_expire_sec is not None:
        overrides["spike_arm_expire_sec"] = args.spike_arm_expire_sec
    if args.spike_arm_intra_rvi:
        overrides["spike_arm_intra_rvi_enabled"] = True
    if args.no_spike_arm_intra_rvi:
        overrides["spike_arm_intra_rvi_enabled"] = False
    if args.spike_arm_intra_rvi_min is not None:
        overrides["spike_arm_intra_rvi_min"] = args.spike_arm_intra_rvi_min
    if args.spike_arm_intra_rvi_elapsed_min_sec is not None:
        overrides["spike_arm_intra_rvi_elapsed_min_sec"] = args.spike_arm_intra_rvi_elapsed_min_sec
    if args.spike_confirm_intra_rvi_min is not None:
        overrides["spike_confirm_intra_rvi_min"] = args.spike_confirm_intra_rvi_min
    if args.rvi_ladder:
        overrides["rvi_ladder_enabled"] = True
    if args.no_rvi_ladder:
        overrides["rvi_ladder_enabled"] = False
    if args.rvi_ladder_trigger_mult is not None:
        overrides["rvi_ladder_trigger_mult"] = args.rvi_ladder_trigger_mult
    if args.rvi_ladder_step1_mult is not None:
        overrides["rvi_ladder_step1_mult"] = args.rvi_ladder_step1_mult
    if args.rvi_ladder_step2_mult is not None:
        overrides["rvi_ladder_step2_mult"] = args.rvi_ladder_step2_mult
    if args.rvi_ladder_step3_mult is not None:
        overrides["rvi_ladder_step3_mult"] = args.rvi_ladder_step3_mult
    if args.rvi_ladder_step4_mult is not None:
        overrides["rvi_ladder_step4_mult"] = args.rvi_ladder_step4_mult
    if args.rvi_ladder_step5_mult is not None:
        overrides["rvi_ladder_step5_mult"] = args.rvi_ladder_step5_mult
    if args.rvi_ladder_min_elapsed_sec is not None:
        overrides["rvi_ladder_min_elapsed_sec"] = args.rvi_ladder_min_elapsed_sec
    if args.spike_confirm_breakout_lookback_sec is not None:
        overrides["spike_confirm_breakout_lookback_sec"] = args.spike_confirm_breakout_lookback_sec
    if args.spike_confirm_breakout_buffer_pct is not None:
        overrides["spike_confirm_breakout_buffer_pct"] = args.spike_confirm_breakout_buffer_pct
    if args.spike_confirm_rvi_min is not None:
        overrides["spike_confirm_rvi_min"] = args.spike_confirm_rvi_min
    if args.spike_confirm_rvi_max is not None:
        overrides["spike_confirm_rvi_max"] = args.spike_confirm_rvi_max
    if args.spike_confirm_rvi_dynamic:
        overrides["spike_confirm_rvi_dynamic_enabled"] = True
    if args.no_spike_confirm_rvi_dynamic:
        overrides["spike_confirm_rvi_dynamic_enabled"] = False
    if args.spike_confirm_rvi_dyn_low_vol_pct is not None:
        overrides["spike_confirm_rvi_dynamic_low_vol_pct"] = args.spike_confirm_rvi_dyn_low_vol_pct
    if args.spike_confirm_rvi_dyn_high_vol_pct is not None:
        overrides["spike_confirm_rvi_dynamic_high_vol_pct"] = args.spike_confirm_rvi_dyn_high_vol_pct
    if args.spike_confirm_rvi_dyn_low_mult is not None:
        overrides["spike_confirm_rvi_dynamic_low_mult"] = args.spike_confirm_rvi_dyn_low_mult
    if args.spike_confirm_rvi_dyn_high_mult is not None:
        overrides["spike_confirm_rvi_dynamic_high_mult"] = args.spike_confirm_rvi_dyn_high_mult
    if args.spike_confirm_obp_min is not None:
        overrides["spike_confirm_obp_min"] = args.spike_confirm_obp_min
    if args.spike_confirm_pa_min is not None:
        overrides["spike_confirm_pa_min"] = args.spike_confirm_pa_min
    if args.spike_confirm_pct_change_min is not None:
        overrides["spike_confirm_pct_change_60s_min"] = args.spike_confirm_pct_change_min
    if args.spike_confirm_pct_change_max is not None:
        overrides["spike_confirm_pct_change_60s_max"] = args.spike_confirm_pct_change_max
    if args.spike_confirm_max_chase_pct is not None:
        overrides["spike_confirm_max_chase_pct"] = args.spike_confirm_max_chase_pct
    if args.spike_confirm_buy_share_min is not None:
        overrides["spike_confirm_buy_share_min"] = args.spike_confirm_buy_share_min
    if args.spike_confirm_buy_share_max is not None:
        overrides["spike_confirm_buy_share_max"] = args.spike_confirm_buy_share_max
    if args.spike_confirm_hold_ticks is not None:
        overrides["spike_confirm_hold_ticks"] = args.spike_confirm_hold_ticks
    if args.spike_confirm_trace_top_n is not None:
        overrides["spike_confirm_trace_top_n"] = max(0, args.spike_confirm_trace_top_n)
    if args.fast_lane:
        overrides["fast_lane_enabled"] = True
    if args.no_fast_lane:
        overrides["fast_lane_enabled"] = False
    if args.fast_lane_top_n is not None:
        overrides["fast_lane_top_n"] = max(0, args.fast_lane_top_n)
    if args.fast_lane_rvi_mult is not None:
        overrides["fast_lane_rvi_mult"] = max(0.1, args.fast_lane_rvi_mult)
    if args.fast_lane_obp_mult is not None:
        overrides["fast_lane_obp_mult"] = max(0.1, args.fast_lane_obp_mult)
    if args.fast_lane_imbalance_mult is not None:
        overrides["fast_lane_imbalance_mult"] = max(0.1, args.fast_lane_imbalance_mult)
    if args.fast_lane_pct_change_min is not None:
        overrides["fast_lane_pct_change_min"] = args.fast_lane_pct_change_min
    if args.fast_lane_max_spread_pct is not None:
        overrides["fast_lane_max_spread_pct"] = max(0.0, args.fast_lane_max_spread_pct)
    if args.stale_trade_fallback:
        overrides["stale_trade_fallback_enabled"] = True
    if args.no_stale_trade_fallback:
        overrides["stale_trade_fallback_enabled"] = False
    if args.spike_confirm_stale_trade_grace_ticks is not None:
        overrides["spike_confirm_stale_trade_grace_ticks"] = args.spike_confirm_stale_trade_grace_ticks
    if args.stale_confirm_relax:
        overrides["stale_confirm_relax_enabled"] = True
    if args.no_stale_confirm_relax:
        overrides["stale_confirm_relax_enabled"] = False
    if args.stale_confirm_relax_top_n is not None:
        overrides["stale_confirm_relax_top_n"] = max(0, args.stale_confirm_relax_top_n)
    if args.stale_confirm_relax_rvi_mult is not None:
        overrides["stale_confirm_relax_rvi_mult"] = max(0.1, args.stale_confirm_relax_rvi_mult)
    if args.stale_confirm_relax_obp_mult is not None:
        overrides["stale_confirm_relax_obp_mult"] = max(0.1, args.stale_confirm_relax_obp_mult)
    if args.stale_confirm_relax_pct_mult is not None:
        overrides["stale_confirm_relax_pct_mult"] = max(0.1, args.stale_confirm_relax_pct_mult)
    if args.breakout_block_on_stale_trade:
        overrides["breakout_block_on_stale_trade"] = True
    if args.no_breakout_block_on_stale_trade:
        overrides["breakout_block_on_stale_trade"] = False
    if args.breakout_score_gate:
        overrides["breakout_score_gate_enabled"] = True
    if args.no_breakout_score_gate:
        overrides["breakout_score_gate_enabled"] = False
    if args.breakout_score_min is not None:
        overrides["breakout_score_min"] = max(0.0, args.breakout_score_min)
    if args.loss_cooldown:
        overrides["loss_cooldown_enabled"] = True
    if args.no_loss_cooldown:
        overrides["loss_cooldown_enabled"] = False
    if args.loss_cooldown_loss_streak is not None:
        overrides["loss_cooldown_loss_streak"] = max(1, args.loss_cooldown_loss_streak)
    if args.loss_cooldown_sec is not None:
        overrides["loss_cooldown_sec"] = max(0.0, args.loss_cooldown_sec)
    if args.loss_cooldown_max_win_reset is not None:
        overrides["loss_cooldown_max_win_reset"] = args.loss_cooldown_max_win_reset
    if args.ai_gate:
        overrides["ai_gate_enabled"] = True
    if args.no_ai_gate:
        overrides["ai_gate_enabled"] = False
    if args.ai_gate_shadow_only:
        overrides["ai_gate_shadow_only"] = True
    if args.no_ai_gate_shadow_only:
        overrides["ai_gate_shadow_only"] = False
    if args.ai_gate_model_path is not None:
        overrides["ai_gate_model_path"] = args.ai_gate_model_path
    if args.ai_gate_threshold is not None:
        overrides["ai_gate_threshold"] = max(0.0, min(1.0, args.ai_gate_threshold))
    if args.ai_gate_allowed_triggers is not None:
        overrides["ai_gate_allowed_triggers"] = args.ai_gate_allowed_triggers
    if args.ai_gate_context_adjust:
        overrides["ai_gate_context_adjust_enabled"] = True
    if args.no_ai_gate_context_adjust:
        overrides["ai_gate_context_adjust_enabled"] = False
    if args.ai_gate_context_spread_high_pct is not None:
        overrides["ai_gate_context_spread_high_pct"] = max(
            0.0, args.ai_gate_context_spread_high_pct
        )
    if args.ai_gate_context_pct_change_low is not None:
        overrides["ai_gate_context_pct_change_low"] = max(
            0.0, args.ai_gate_context_pct_change_low
        )
    if args.ai_gate_context_threshold_add is not None:
        overrides["ai_gate_context_threshold_add"] = max(
            0.0, args.ai_gate_context_threshold_add
        )
    if args.ai_gate_context_threshold_max is not None:
        overrides["ai_gate_context_threshold_max"] = max(
            0.0, min(1.0, args.ai_gate_context_threshold_max)
        )
    if args.segment_model_gate:
        overrides["segment_model_gate_enabled"] = True
    if args.no_segment_model_gate:
        overrides["segment_model_gate_enabled"] = False
    if args.segment_model_gate_shadow_only:
        overrides["segment_model_gate_shadow_only"] = True
    if args.no_segment_model_gate_shadow_only:
        overrides["segment_model_gate_shadow_only"] = False
    if args.segment_model_path is not None:
        overrides["segment_model_path"] = args.segment_model_path
    if args.segment_model_threshold is not None:
        overrides["segment_model_threshold"] = max(0.0, min(1.0, args.segment_model_threshold))
    if args.segment_model_allowed_triggers is not None:
        overrides["segment_model_allowed_triggers"] = args.segment_model_allowed_triggers
    if args.segment_model_gate_mode is not None:
        overrides["segment_model_gate_mode"] = args.segment_model_gate_mode
    if args.segment_model_soft_block_threshold is not None:
        overrides["segment_model_soft_block_threshold"] = max(
            0.0, min(1.0, args.segment_model_soft_block_threshold)
        )
    if args.segment_model_size_low_threshold is not None:
        overrides["segment_model_size_low_threshold"] = max(
            0.0, min(1.0, args.segment_model_size_low_threshold)
        )
    if args.segment_model_size_mid_threshold is not None:
        overrides["segment_model_size_mid_threshold"] = max(
            0.0, min(1.0, args.segment_model_size_mid_threshold)
        )
    if args.segment_model_size_low_mult is not None:
        overrides["segment_model_size_low_mult"] = max(0.05, min(1.0, args.segment_model_size_low_mult))
    if args.segment_model_size_mid_mult is not None:
        overrides["segment_model_size_mid_mult"] = max(0.05, min(1.0, args.segment_model_size_mid_mult))
    if args.segment_model_rollback:
        overrides["segment_model_rollback_enabled"] = True
    if args.no_segment_model_rollback:
        overrides["segment_model_rollback_enabled"] = False
    if args.segment_insights:
        overrides["segment_insights_enabled"] = True
    if args.no_segment_insights:
        overrides["segment_insights_enabled"] = False
    if args.segment_insights_path is not None:
        overrides["segment_insights_path"] = args.segment_insights_path
    if args.segment_insights_max_boost is not None:
        overrides["segment_insights_max_boost"] = max(0.0, args.segment_insights_max_boost)
    if args.spike_confirm_imbalance_min is not None:
        overrides["spike_confirm_trade_imbalance_min"] = args.spike_confirm_imbalance_min
    if args.strategy_mode is not None:
        overrides["strategy_mode"] = args.strategy_mode
    if args.pullback_min_ratio is not None:
        overrides["pullback_min_ratio"] = args.pullback_min_ratio
    if args.pullback_spike_min_pct is not None:
        overrides["pullback_spike_min_pct"] = args.pullback_spike_min_pct
    if args.pullback_max_ratio is not None:
        overrides["pullback_max_ratio"] = args.pullback_max_ratio
    if args.pullback_entry_min_ratio is not None:
        overrides["pullback_entry_min_ratio"] = args.pullback_entry_min_ratio
    if args.pullback_entry_max_ratio is not None:
        overrides["pullback_entry_max_ratio"] = args.pullback_entry_max_ratio
    if args.pullback_confirm_cvd10_min is not None:
        overrides["pullback_confirm_cvd10_min"] = args.pullback_confirm_cvd10_min
    if args.pullback_max_spread_pct is not None:
        overrides["pullback_max_spread_pct"] = args.pullback_max_spread_pct
    if args.pullback_imbalance_max is not None:
        overrides["pullback_trade_imbalance_max"] = args.pullback_imbalance_max
    if args.pullback_confirm_cvd_slope_min is not None:
        overrides["pullback_confirm_cvd_slope_min"] = args.pullback_confirm_cvd_slope_min
    if args.pullback_confirm_cvd_slope_max is not None:
        overrides["pullback_confirm_cvd_slope_max"] = args.pullback_confirm_cvd_slope_max
    if args.pullback_entry_pa_min is not None:
        overrides["pullback_entry_pa_min"] = args.pullback_entry_pa_min
    if args.pullback_entry_pct_change_min is not None:
        overrides["pullback_entry_pct_change_60s_min"] = args.pullback_entry_pct_change_min
    if args.pullback_entry_pct_change_max is not None:
        overrides["pullback_entry_pct_change_60s_max"] = args.pullback_entry_pct_change_max
    if args.pullback_entry_pct_change_floor is not None:
        overrides["pullback_entry_pct_change_60s_floor"] = args.pullback_entry_pct_change_floor
    if args.pullback_confirm_cvd10_mid_min is not None:
        overrides["pullback_confirm_cvd10_mid_min"] = args.pullback_confirm_cvd10_mid_min
    if args.pullback_cvd10_deep_slope_exempt_min is not None:
        overrides["pullback_cvd10_deep_slope_exempt_min"] = args.pullback_cvd10_deep_slope_exempt_min
    if args.pullback_momentum_quality_min is not None:
        overrides["pullback_momentum_quality_min"] = args.pullback_momentum_quality_min
    if args.pullback_cvd_slope_miss_streak_max is not None:
        overrides["pullback_cvd_slope_miss_streak_max"] = max(0, args.pullback_cvd_slope_miss_streak_max)
    if args.pullback_momentum_cvd10_bypass is not None:
        overrides["pullback_momentum_cvd10_bypass"] = args.pullback_momentum_cvd10_bypass
    if args.pullback_entry_rvi_max is not None:
        overrides["pullback_entry_rvi_max"] = max(0.0, args.pullback_entry_rvi_max)
    if args.pullback_min_spike_drop_pct is not None:
        overrides["pullback_min_spike_drop_pct"] = max(0.0, args.pullback_min_spike_drop_pct)
    if args.pullback_entry_recent_high_lookback_sec is not None:
        overrides["pullback_entry_recent_high_lookback_sec"] = max(0.0, args.pullback_entry_recent_high_lookback_sec)
    if args.pullback_entry_max_pct_from_recent_high is not None:
        overrides["pullback_entry_max_pct_from_recent_high"] = max(0.0, args.pullback_entry_max_pct_from_recent_high)
    if args.pullback_max_wait_sec is not None:
        overrides["pullback_max_wait_sec"] = args.pullback_max_wait_sec
    if args.pullback_ready_ttl_sec is not None:
        overrides["pullback_ready_ttl_sec"] = max(0.0, args.pullback_ready_ttl_sec)
    if args.pullback_block_scenarios is not None:
        overrides["pullback_block_scenarios"] = args.pullback_block_scenarios
    if args.pullback_limit_offset_pct is not None:
        overrides["pullback_limit_offset_pct"] = max(0.0, args.pullback_limit_offset_pct)
    if args.pullback_limit_timeout_sec is not None:
        overrides["pullback_limit_timeout_sec"] = max(1.0, args.pullback_limit_timeout_sec)
    if args.pullback_rvi_recovery_min_ratio is not None:
        overrides["pullback_rvi_recovery_min_ratio"] = max(1.0, args.pullback_rvi_recovery_min_ratio)
    if args.pullback_rvi_recovery_lookback_sec is not None:
        overrides["pullback_rvi_recovery_lookback_sec"] = max(60.0, args.pullback_rvi_recovery_lookback_sec)
    if args.breakout_max_arm_age_sec is not None:
        overrides["breakout_max_arm_age_sec"] = max(0.0, args.breakout_max_arm_age_sec)
    if args.vol_ratio_rvi_min is not None:
        overrides["vol_ratio_rvi_min"] = max(1.0, args.vol_ratio_rvi_min)
    if args.vol_ratio_rvi_window_sec is not None:
        overrides["vol_ratio_rvi_window_sec"] = max(10.0, args.vol_ratio_rvi_window_sec)
    if args.pullback_swing_arm:
        overrides["pullback_swing_arm_enabled"] = True
    if args.pullback_swing_lookback_sec is not None:
        overrides["pullback_swing_lookback_sec"] = max(60.0, args.pullback_swing_lookback_sec)
    if args.pullback_swing_min_drop_pct is not None:
        overrides["pullback_swing_min_drop_pct"] = max(0.005, args.pullback_swing_min_drop_pct)
    if args.pullback_price_bottom:
        overrides["pullback_price_bottom_enabled"] = True
    if args.pullback_price_bottom_lookback_sec is not None:
        overrides["pullback_price_bottom_lookback_sec"] = max(10.0, args.pullback_price_bottom_lookback_sec)
    if args.pullback_price_bottom_min_recovery_pct is not None:
        overrides["pullback_price_bottom_min_recovery_pct"] = max(0.001, args.pullback_price_bottom_min_recovery_pct)
    # [P2] 가격 구간별 swing min_drop 티어
    if args.pullback_swing_price_tier_low is not None:
        overrides["pullback_swing_price_tier_low"] = max(1.0, args.pullback_swing_price_tier_low)
    if args.pullback_swing_price_tier_mid is not None:
        overrides["pullback_swing_price_tier_mid"] = max(1.0, args.pullback_swing_price_tier_mid)
    if args.pullback_swing_min_drop_tier_low is not None:
        overrides["pullback_swing_min_drop_tier_low"] = max(0.0, args.pullback_swing_min_drop_tier_low)
    if args.pullback_swing_min_drop_tier_mid is not None:
        overrides["pullback_swing_min_drop_tier_mid"] = max(0.0, args.pullback_swing_min_drop_tier_mid)
    # [P3] 스파이크 비례 최소 되돌림 비율
    if args.pullback_swing_spike_depth_ratio is not None:
        overrides["pullback_swing_spike_depth_ratio"] = max(0.0, args.pullback_swing_spike_depth_ratio)
    # [P4] AH-HA recovery 가격 티어
    if args.pullback_price_bottom_recovery_tier_low is not None:
        overrides["pullback_price_bottom_recovery_tier_low"] = max(0.0, args.pullback_price_bottom_recovery_tier_low)
    if args.pullback_price_bottom_recovery_tier_mid is not None:
        overrides["pullback_price_bottom_recovery_tier_mid"] = max(0.0, args.pullback_price_bottom_recovery_tier_mid)
    # [P5] 분봉 누적 눌림목 검증
    if args.pullback_swing_min_age_sec is not None:
        overrides["pullback_swing_min_age_sec"] = max(0.0, args.pullback_swing_min_age_sec)
    if args.pullback_swing_min_decline_steps is not None:
        overrides["pullback_swing_min_decline_steps"] = max(0, args.pullback_swing_min_decline_steps)
    # SWING ARM 전용 RVI 하한 / 대기 시간
    if args.pullback_swing_rvi_min is not None:
        overrides["pullback_swing_rvi_min"] = max(0.0, args.pullback_swing_rvi_min)
    if args.pullback_swing_max_wait_sec is not None:
        overrides["pullback_swing_max_wait_sec"] = max(0.0, args.pullback_swing_max_wait_sec)
    # CVD slope 반전 감지
    if args.pullback_cvd_slope_reversal:
        overrides["pullback_cvd_slope_reversal_enabled"] = True
    if args.no_pullback_cvd_slope_reversal:
        overrides["pullback_cvd_slope_reversal_enabled"] = False
    if args.pullback_cvd_slope_reversal_window_sec is not None:
        overrides["pullback_cvd_slope_reversal_window_sec"] = max(10.0, args.pullback_cvd_slope_reversal_window_sec)
    # BTC 중기 하락 레짐 필터
    if args.btc_trend_block_pct_5m is not None:
        overrides["btc_trend_block_pct_5m"] = min(0.0, args.btc_trend_block_pct_5m)
    if args.btc_trend_block_pct_15m is not None:
        overrides["btc_trend_block_pct_15m"] = min(0.0, args.btc_trend_block_pct_15m)
    # 시장 레짐별 완화 파라미터
    if args.pullback_low_regime_threshold is not None:
        overrides["pullback_low_regime_threshold"] = max(0.0, args.pullback_low_regime_threshold)
    if args.pullback_low_regime_swing_drop_low is not None:
        overrides["pullback_low_regime_swing_drop_low"] = max(0.0, args.pullback_low_regime_swing_drop_low)
    if args.pullback_low_regime_spike_arm_pct is not None:
        overrides["pullback_low_regime_spike_arm_pct"] = max(0.0, args.pullback_low_regime_spike_arm_pct)
    if args.pullback_low_regime_spike_min_pct is not None:
        overrides["pullback_low_regime_spike_min_pct"] = max(0.0, args.pullback_low_regime_spike_min_pct)
    # [2026-04-15] T6: 거래량 가속 + 가격 모멘텀 신호 overrides
    if args.vol_accel_window_sec is not None:
        overrides["vol_accel_window_sec"] = max(0.0, args.vol_accel_window_sec)
    if args.price_mom_short_sec is not None:
        overrides["price_mom_short_sec"] = max(0.0, args.price_mom_short_sec)
    if args.price_mom_long_sec is not None:
        overrides["price_mom_long_sec"] = max(0.0, args.price_mom_long_sec)
    # [2026-04-15] T4: SWING ARM RVI 조건 이중화
    if args.pullback_swing_rvi_min_deep is not None:
        overrides["pullback_swing_rvi_min_deep"] = max(0.0, args.pullback_swing_rvi_min_deep)
    if args.pullback_swing_deep_drop_threshold is not None:
        overrides["pullback_swing_deep_drop_threshold"] = max(0.0, args.pullback_swing_deep_drop_threshold)
    # [2026-04-15] T1: 바닥 거래량 폭발 신호
    if args.vol_exhaust_window_sec is not None:
        overrides["vol_exhaust_window_sec"] = max(0.0, args.vol_exhaust_window_sec)
    if args.vol_exhaust_min_peak_ratio is not None:
        overrides["vol_exhaust_min_peak_ratio"] = max(0.0, args.vol_exhaust_min_peak_ratio)
    if args.vol_exhaust_max_dist_pct is not None:
        overrides["vol_exhaust_max_dist_pct"] = max(0.0, args.vol_exhaust_max_dist_pct)
    # [2026-04-15] T2: SWING 깊은 하락 전용 pct_change_60s 완화
    if args.pullback_swing_entry_pct_min is not None:
        overrides["pullback_swing_entry_pct_min"] = args.pullback_swing_entry_pct_min  # 음수 허용
    # [2026-04-16] 풀백 3단계 Depth Tier 시스템
    if args.pullback_depth_shallow_max is not None:
        overrides["pullback_depth_shallow_max"] = max(0.0, args.pullback_depth_shallow_max)
    if args.pullback_depth_mid_max is not None:
        overrides["pullback_depth_mid_max"] = max(0.0, args.pullback_depth_mid_max)
    if args.pullback_depth_shallow_budget_mult is not None:
        overrides["pullback_depth_shallow_budget_mult"] = max(0.0, min(2.0, args.pullback_depth_shallow_budget_mult))
    if args.pullback_depth_mid_budget_mult is not None:
        overrides["pullback_depth_mid_budget_mult"] = max(0.0, min(2.0, args.pullback_depth_mid_budget_mult))
    if args.pullback_depth_deep_budget_mult is not None:
        overrides["pullback_depth_deep_budget_mult"] = max(0.0, min(2.0, args.pullback_depth_deep_budget_mult))
    # [2026-05-02] Golden v3 5단계 티어
    if args.pullback_depth_tiny_max is not None:
        overrides["pullback_depth_tiny_max"] = max(0.0, args.pullback_depth_tiny_max)
    if args.pullback_depth_mini_max is not None:
        overrides["pullback_depth_mini_max"] = max(0.0, args.pullback_depth_mini_max)
    if args.pullback_tier_tiny_position_mult is not None:
        overrides["pullback_tier_tiny_position_mult"] = max(0.0, min(2.0, args.pullback_tier_tiny_position_mult))
    if args.pullback_tier_mini_position_mult is not None:
        overrides["pullback_tier_mini_position_mult"] = max(0.0, min(2.0, args.pullback_tier_mini_position_mult))
    # [2026-05-02 v3.5] Golden v3.5 — Armed-Window 진입 confirmation
    if args.golden_v3_armed_enabled is not None:
        overrides["golden_v3_armed_enabled"] = bool(args.golden_v3_armed_enabled)
    if args.golden_v3_armed_max_wait_sec is not None:
        overrides["golden_v3_armed_max_wait_sec"] = max(1.0, float(args.golden_v3_armed_max_wait_sec))
    if args.golden_v3_armed_required_drop_pct is not None:
        overrides["golden_v3_armed_required_drop_pct"] = max(0.0, min(0.05, float(args.golden_v3_armed_required_drop_pct)))
    if args.golden_v3_armed_reject_drop_pct is not None:
        overrides["golden_v3_armed_reject_drop_pct"] = max(0.0, min(0.05, float(args.golden_v3_armed_reject_drop_pct)))
    if args.golden_v3_armed_uptrend_window_sec is not None:
        overrides["golden_v3_armed_uptrend_window_sec"] = max(1.0, float(args.golden_v3_armed_uptrend_window_sec))
    if args.golden_v3_armed_v_drop_pct is not None:
        overrides["golden_v3_armed_v_drop_pct"] = max(0.0, min(0.05, float(args.golden_v3_armed_v_drop_pct)))
    if args.golden_v3_armed_v_recovery_pct is not None:
        overrides["golden_v3_armed_v_recovery_pct"] = max(0.0, min(0.05, float(args.golden_v3_armed_v_recovery_pct)))
    if args.golden_v3_armed_cvd_turn_window_sec is not None:
        overrides["golden_v3_armed_cvd_turn_window_sec"] = max(1.0, float(args.golden_v3_armed_cvd_turn_window_sec))
    if args.golden_v3_armed_intra_rvi_max is not None:
        overrides["golden_v3_armed_intra_rvi_max"] = max(0.0, float(args.golden_v3_armed_intra_rvi_max))
    if args.golden_v3_armed_prior_window_sec is not None:
        overrides["golden_v3_armed_prior_window_sec"] = max(5.0, float(args.golden_v3_armed_prior_window_sec))
    if args.golden_v3_armed_prior_drop_min_pct is not None:
        overrides["golden_v3_armed_prior_drop_min_pct"] = max(0.0, min(0.10, float(args.golden_v3_armed_prior_drop_min_pct)))
    if args.golden_v3_armed_recovery_min_pct is not None:
        overrides["golden_v3_armed_recovery_min_pct"] = max(0.0, min(0.10, float(args.golden_v3_armed_recovery_min_pct)))
    if args.golden_v3_armed_recovery_max_pct is not None:
        overrides["golden_v3_armed_recovery_max_pct"] = max(0.0, min(0.10, float(args.golden_v3_armed_recovery_max_pct)))
    # [F2] 저가 코인 tick 슬리피지 가드
    if args.golden_v3_min_tick_pct is not None:
        overrides["golden_v3_min_tick_pct"] = max(0.0, min(0.05, float(args.golden_v3_min_tick_pct)))
    # [F5] gv3 D 차원 + intra_rvi_projected 최소 컨텍스트
    if args.golden_v3_dim_d_min is not None:
        overrides["golden_v3_dim_d_min"] = max(0.0, min(30.0, float(args.golden_v3_dim_d_min)))
    if args.golden_v3_intra_rvi_projected_min is not None:
        overrides["golden_v3_intra_rvi_projected_min"] = max(0.0, min(50.0, float(args.golden_v3_intra_rvi_projected_min)))
    # [2026-04-17] Tier 경계 차등화
    if args.pullback_depth_min is not None:
        overrides["pullback_depth_min"] = max(0.0, args.pullback_depth_min)
    if args.pullback_tier_shallow_ratio_min is not None:
        overrides["pullback_tier_shallow_ratio_min"] = max(0.0, min(1.0, args.pullback_tier_shallow_ratio_min))
    if args.pullback_tier_mid_ratio_min is not None:
        overrides["pullback_tier_mid_ratio_min"] = max(0.0, min(1.0, args.pullback_tier_mid_ratio_min))
    if args.pullback_tier_deep_ratio_min is not None:
        overrides["pullback_tier_deep_ratio_min"] = max(0.0, min(1.0, args.pullback_tier_deep_ratio_min))
    if args.pullback_tier_shallow_imb_mult is not None:
        overrides["pullback_tier_shallow_imb_mult"] = max(0.0, args.pullback_tier_shallow_imb_mult)
    if args.pullback_tier_mid_imb_mult is not None:
        overrides["pullback_tier_mid_imb_mult"] = max(0.0, args.pullback_tier_mid_imb_mult)
    if args.pullback_tier_deep_imb_mult is not None:
        overrides["pullback_tier_deep_imb_mult"] = max(0.0, args.pullback_tier_deep_imb_mult)
    if args.pullback_tier_shallow_cvd10_mult is not None:
        overrides["pullback_tier_shallow_cvd10_mult"] = max(0.0, args.pullback_tier_shallow_cvd10_mult)
    if args.pullback_tier_mid_cvd10_mult is not None:
        overrides["pullback_tier_mid_cvd10_mult"] = max(0.0, args.pullback_tier_mid_cvd10_mult)
    if args.pullback_tier_deep_cvd10_mult is not None:
        overrides["pullback_tier_deep_cvd10_mult"] = max(0.0, args.pullback_tier_deep_cvd10_mult)
    # [2026-04-17] 시동 시 3시간 분봉 백필 override
    if args.backfill_lookback_minutes is not None:
        overrides["backfill_lookback_minutes"] = max(1, int(args.backfill_lookback_minutes))
    if args.backfill_concurrency is not None:
        overrides["backfill_concurrency"] = max(1, int(args.backfill_concurrency))
    if args.backfill_ticks_per_minute is not None:
        overrides["backfill_ticks_per_minute"] = max(1, min(3, int(args.backfill_ticks_per_minute)))
    # [2026-04-17] Coin Profile Adaptive 토글 (플래그 우선 적용)
    if getattr(args, "no_coin_profile_adaptive", False):
        overrides["coin_profile_adaptive_enabled"] = False
    elif getattr(args, "coin_profile_adaptive", False):
        overrides["coin_profile_adaptive_enabled"] = True
    if args.coin_profile_cache_ttl_sec is not None:
        overrides["coin_profile_cache_ttl_sec"] = max(5.0, float(args.coin_profile_cache_ttl_sec))
    if args.pullback_m_of_n_threshold is not None:
        overrides["pullback_m_of_n_threshold"] = max(1, min(4, int(args.pullback_m_of_n_threshold)))
    if args.pullback_tier_escalation_hold_max_sec is not None:
        overrides["pullback_tier_escalation_hold_max_sec"] = max(30.0, float(args.pullback_tier_escalation_hold_max_sec))
    if args.loss_regression_block:
        overrides["loss_regression_block_enabled"] = True
    if args.no_loss_regression_block:
        overrides["loss_regression_block_enabled"] = False
    if args.loss_regression_block_path is not None:
        overrides["loss_regression_block_path"] = args.loss_regression_block_path
    if args.pullback_rule_score_gate:
        overrides["pullback_rule_score_gate_enabled"] = True
    if args.no_pullback_rule_score_gate:
        overrides["pullback_rule_score_gate_enabled"] = False
    if args.pullback_rule_score_min is not None:
        overrides["pullback_rule_score_min"] = max(0.0, min(100.0, args.pullback_rule_score_min))
    if args.pullback_deep_rule_score_min is not None:
        overrides["pullback_deep_rule_score_min"] = max(0.0, min(100.0, args.pullback_deep_rule_score_min))
    # 황금 진입점 복합 게이트 overrides
    if args.golden_score_min is not None:
        overrides["golden_score_min"] = max(0, args.golden_score_min)
    if args.golden_score_rvi_min is not None:
        overrides["golden_score_rvi_min"] = args.golden_score_rvi_min
    if args.golden_score_cvd_krw_min is not None:
        overrides["golden_score_cvd_krw_min"] = max(0.0, args.golden_score_cvd_krw_min)
    if args.golden_score_depth_min is not None:
        overrides["golden_score_depth_min"] = max(0.0, args.golden_score_depth_min)
    if args.golden_score_rule_min is not None:
        overrides["golden_score_rule_min"] = max(0.0, min(100.0, args.golden_score_rule_min))
    if args.golden_score_pct_floor is not None:
        overrides["golden_score_pct_floor"] = args.golden_score_pct_floor
    if args.golden_score_intra_rvi_max is not None:
        overrides["golden_score_intra_rvi_max"] = max(0.0, args.golden_score_intra_rvi_max)
    if args.golden_score_depth_hard_min is not None:
        overrides["golden_score_depth_hard_min"] = max(0.0, args.golden_score_depth_hard_min)
    if args.golden_score_ratio_penalty:
        overrides["golden_score_ratio_penalty_enabled"] = True
    # 9성 확장 게이트 overrides
    if args.golden_score_pct_min is not None:
        overrides["golden_score_pct_min"] = args.golden_score_pct_min
    if args.golden_score_pa_min is not None:
        overrides["golden_score_pa_min"] = args.golden_score_pa_min
    if args.golden_score_cvd_slope_min is not None:
        overrides["golden_score_cvd_slope_min"] = args.golden_score_cvd_slope_min
    if args.golden_score_segment_min is not None:
        overrides["golden_score_segment_min"] = max(0.0, args.golden_score_segment_min)
    if args.golden_score_ratio_threshold is not None:
        overrides["golden_score_ratio_penalty_threshold"] = max(0.0, args.golden_score_ratio_threshold)
    # 필수 별점 overrides
    if args.golden_score_pa_mandatory:
        overrides["golden_score_pa_mandatory"] = True
    if args.golden_score_cvd_slope_mandatory:
        overrides["golden_score_cvd_slope_mandatory"] = True
    # [2026-04-30] 적응형 지표 overrides
    if args.golden_score_rvi_max is not None:
        overrides["golden_score_rvi_max"] = max(0.0, args.golden_score_rvi_max)
    if args.golden_score_rvi_percentile_min is not None:
        overrides["golden_score_rvi_percentile_min"] = max(0.0, min(1.0, args.golden_score_rvi_percentile_min))
    if args.golden_score_cvd_relative_min is not None:
        overrides["golden_score_cvd_relative_min"] = max(0.0, args.golden_score_cvd_relative_min)
    if args.golden_score_pa_relative_min is not None:
        overrides["golden_score_pa_relative_min"] = max(0.0, args.golden_score_pa_relative_min)
    if args.golden_score_slope_relative_min is not None:
        overrides["golden_score_slope_relative_min"] = max(0.0, args.golden_score_slope_relative_min)
    # [2026-04-30] 연속 SL 쿨다운 overrides
    if args.market_sl_streak_cooldown:
        overrides["market_sl_streak_cooldown_enabled"] = True
    if args.market_sl_streak_count is not None:
        overrides["market_sl_streak_count"] = max(1, args.market_sl_streak_count)
    if args.market_sl_streak_cooldown_sec is not None:
        overrides["market_sl_streak_cooldown_sec"] = max(0.0, args.market_sl_streak_cooldown_sec)
    # [2026-04-30] 24h 급락 코인 필터 overrides
    if args.market_crash_coin_24h_pct is not None:
        overrides["market_crash_coin_24h_pct"] = args.market_crash_coin_24h_pct
    if args.market_crash_coin_golden_bump is not None:
        overrides["market_crash_coin_golden_bump"] = max(0, args.market_crash_coin_golden_bump)
    # [2026-04-30] price_bottom CVD 확인 overrides
    if args.pullback_price_bottom_cvd_confirm_min is not None:
        overrides["pullback_price_bottom_cvd_confirm_min"] = max(0.0, args.pullback_price_bottom_cvd_confirm_min)
    # 행동 제어 overrides
    if args.market_reentry_cooldown_sec is not None:
        overrides["market_reentry_cooldown_sec"] = max(0.0, args.market_reentry_cooldown_sec)
    if args.market_daily_entry_limit is not None:
        overrides["market_daily_entry_limit"] = max(0, args.market_daily_entry_limit)
    if args.market_daily_limit_golden_bump is not None:
        overrides["market_daily_limit_golden_bump"] = max(0, args.market_daily_limit_golden_bump)
    if args.market_hotcoin_24h_pct is not None:
        overrides["market_hotcoin_24h_pct"] = max(0.0, args.market_hotcoin_24h_pct)
    if args.market_hotcoin_golden_bump is not None:
        overrides["market_hotcoin_golden_bump"] = max(0, args.market_hotcoin_golden_bump)
    # SC10 MTF 추세 진입 채널 overrides
    if args.sc10:
        overrides["sc10_enabled"] = True
    if args.no_sc10:
        overrides["sc10_enabled"] = False
    if args.sc10_pct_1h_min is not None:
        overrides["sc10_pct_1h_min"] = args.sc10_pct_1h_min
    if args.sc10_rvi_min is not None:
        overrides["sc10_rvi_min"] = args.sc10_rvi_min
    if args.sc10_max_spread_pct is not None:
        overrides["sc10_max_spread_pct"] = args.sc10_max_spread_pct
    if args.sc10_cooldown_sec is not None:
        overrides["sc10_cooldown_sec"] = args.sc10_cooldown_sec
    if args.sc10_max_hold_sec is not None:
        overrides["sc10_max_hold_sec"] = args.sc10_max_hold_sec
    if args.sc10_allowed_hours is not None:
        overrides["sc10_allowed_hours"] = args.sc10_allowed_hours
    if args.sc10_ai_gate_threshold is not None:
        overrides["sc10_ai_gate_threshold"] = args.sc10_ai_gate_threshold
    if args.sc10_ai_gate:
        overrides["sc10_ai_gate_enabled"] = True
    if args.no_sc10_ai_gate:
        overrides["sc10_ai_gate_enabled"] = False
    if args.sc10_mtf_refresh_interval_sec is not None:
        overrides["sc10_mtf_refresh_interval_sec"] = args.sc10_mtf_refresh_interval_sec

    if args.sector_pair:
        overrides["sector_pair_enabled"] = True
    if args.no_sector_pair:
        overrides["sector_pair_enabled"] = False
    if args.sector_pair_live:
        overrides["sector_pair_shadow_only"] = False
    if args.sector_leader_min_pct_60s is not None:
        overrides["sector_leader_min_pct_60s"] = args.sector_leader_min_pct_60s
    if args.sector_laggard_max_pct_60s is not None:
        overrides["sector_laggard_max_pct_60s"] = args.sector_laggard_max_pct_60s
    if args.sector_pair_cvd10_min is not None:
        overrides["sector_pair_cvd10_min"] = args.sector_pair_cvd10_min
    if args.sector_map_path is not None:
        overrides["sector_map_path"] = args.sector_map_path
    if args.entry_order_mode is not None:
        overrides["entry_order_mode"] = args.entry_order_mode
    if args.maker_first_ttl_sec is not None:
        overrides["maker_first_ttl_sec"] = args.maker_first_ttl_sec
    if args.maker_first_requote_count is not None:
        overrides["maker_first_requote_count"] = args.maker_first_requote_count
    if args.maker_first_fallback:
        overrides["maker_first_fallback_enabled"] = True
    if args.no_maker_first_fallback:
        overrides["maker_first_fallback_enabled"] = False
    if args.maker_first_fallback_max_spread_pct is not None:
        overrides["maker_first_fallback_max_spread_pct"] = args.maker_first_fallback_max_spread_pct
    if args.bid_fee_buffer_pct is not None:
        overrides["bid_fee_buffer_pct"] = args.bid_fee_buffer_pct
    if args.internal_exit:
        overrides["internal_exit_enabled"] = True
    if args.no_internal_exit:
        overrides["internal_exit_enabled"] = False

    # [2026-04-15] 명시적 --log-dir 처리
    if getattr(args, "log_dir", None):
        overrides["log_dir"] = args.log_dir

    # [2026-04-15] 로그 로테이션 크기 오버라이드
    if getattr(args, "log_rotate_mb", None) is not None:
        import upbit_agent_v6.main_agent as _ma
        _ma._LOG_ROTATE_BYTES = int(args.log_rotate_mb * 1024 * 1024)

    # [2026-04-15] 외부하드 자동 log_dir 전환
    # /Volumes/One Touch/upbit_agent_logs 가 존재하고 쓰기 가능하면 외부하드 사용
    # 연결 해제 시 기본값(upbit_agent_v6/logs) fallback
    _ext_hdd_log = "/Volumes/One Touch/upbit_agent_logs"
    _default_log = "upbit_agent_v6/logs"
    if "log_dir" not in overrides:
        if os.path.isdir(_ext_hdd_log) and os.access(_ext_hdd_log, os.W_OK):
            overrides["log_dir"] = _ext_hdd_log
            print(f"[LogDir] 외부하드 감지 → {_ext_hdd_log}", flush=True)
        else:
            print(f"[LogDir] 외부하드 미연결 → fallback {_default_log}", flush=True)

    # [2026-04-30] 에이전트 시작 시 자동 로그 정리 (디스크 폭발 방지)
    _cleanup_old_logs(overrides.get("log_dir", _default_log))

    asyncio.run(run_agent(overrides=overrides))


def main() -> None:
    args = parse_args()
    if len(sys.argv) == 1:
        args.run = True
        args.live = True
        args.show_balance = True
        args.prometheus = True
        args.no_prometheus = False
        args.prometheus_port = 9101
        args.allocation_ratio = 1.0
        args.console_log_sec = 2.0
        args.debug_log_sec = 2.0
        args.debug_signal_every = 10
        print(
            "[UpbitAgent] default profile: --run --live --show-balance --allocation-ratio 1.0 "
            "--prometheus --prometheus-port 9101 --console-log-sec 2 --debug-log-sec 2 --debug-signal-every 10",
            flush=True,
        )
        run_upbit_agent(args)
        return
    if args.run:
        # If allocation is not explicitly provided, default to full-balance mode.
        if args.allocation_krw is None and args.allocation_ratio is None:
            args.allocation_ratio = 1.0
        if args.allocation_reserve_ratio is None:
            args.allocation_reserve_ratio = 1.0
        if args.bid_fee_buffer_pct is None:
            args.bid_fee_buffer_pct = 0.0
        args.show_balance = True
        run_upbit_agent(args)
        return

    print("Unknown option. Use --run to start the Upbit agent.")


if __name__ == "__main__":
    main()

