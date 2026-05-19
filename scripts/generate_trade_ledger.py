#!/usr/bin/env python3
"""
generate_trade_ledger.py  —  전문 거래원장 자동 생성
=====================================================
사용법:
    python scripts/generate_trade_ledger.py                # 어제 날짜 처리
    python scripts/generate_trade_ledger.py --date 2026-04-13
    python scripts/generate_trade_ledger.py --rebuild      # 전체 재생성
    python scripts/generate_trade_ledger.py --from-date 2026-04-01  # 특정 날짜부터 재생성

출력:
    docs/trade_ledger/trade_ledger.csv  (날짜 내림차순 누적 CSV)

컬럼 섹션:
  1. 식별/시간  2. 종목  3. 진입  4. 진입지표  5. 청산
  6. 손익(P&L)  7. 리스크  8. 당일누적  + DAILY_SUMMARY 행
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ── 경로 ─────────────────────────────────────────────────────────────────────
ROOT_DIR = Path(__file__).resolve().parents[1]
LOGS_DIR = ROOT_DIR / "upbit_agent_v6" / "logs"
MON_LOGS_DIRS = [
    ROOT_DIR / "Monitoring_agent" / "logs",
    Path("/Volumes/One Touch/upbit_agent_logs"),
]
OUTPUT_DIR = ROOT_DIR / "docs" / "trade_ledger"
OUTPUT_CSV = OUTPUT_DIR / "trade_ledger.csv"

KST = timezone(timedelta(hours=9))
FEE_RATE = 0.0005  # Upbit 수수료 0.05%
MAX_HOLD_SEC = 14400  # 매수↔매도 최대 매칭 간격 (4시간)

# ── CSV 컬럼 순서 ─────────────────────────────────────────────────────────────
COLUMNS = [
    # 섹션 1: 식별/시간
    "row_type", "trade_date", "trade_id", "order_uuid",
    # 섹션 2: 종목
    "market", "coin", "coin_price_tier",
    # 섹션 3: 진입
    "entry_time_kst", "entry_price", "entry_qty", "entry_amount_krw",
    "entry_trigger", "pullback_type", "scenario_id", "zone",
    # 섹션 4: 진입 시점 지표
    "entry_rvi", "entry_pct_60s", "entry_cvd_10s", "entry_cvd_slope_30s",
    "entry_obp", "entry_trade_imbalance", "entry_pullback_ratio",
    "entry_rule_score", "entry_segment_score",
    # 섹션 5: 청산
    "exit_time_kst", "exit_price", "exit_reason", "hold_duration_min",
    "exit_order_mode",
    # 섹션 6: 손익
    "gross_pnl_krw", "fee_krw", "net_pnl_krw", "pnl_pct", "win_loss",
    # 섹션 7: 리스크
    "peak_pnl_pct", "drawdown_pct", "tp_pct", "sl_pct",
    "risk_reward_ratio", "atr",
    # 섹션 8: 당일 누적
    "daily_trade_num", "daily_cumulative_pnl_krw",
    "daily_win_count", "daily_loss_count",
    # DAILY_SUMMARY 전용 컬럼 (TRADE 행에서는 빈 값)
    "summary_total_trades", "summary_win_rate_pct",
    "summary_net_pnl_krw", "summary_gross_pnl_krw", "summary_fee_krw",
    "summary_avg_hold_min", "summary_best_pnl_pct", "summary_worst_pnl_pct",
    "summary_max_drawdown_pct", "summary_avg_rule_score",
    "summary_wins", "summary_losses",
    # 섹션 9: 필터 차단 통계 (DAILY_SUMMARY 전용)
    "filter_total_skip", "filter_entry_ratio_pct",
    "filter_cvd_slope_low_pct", "filter_cvd10_low_pct",
    "filter_imbalance_low_pct", "filter_not_ready_pct",
    "filter_spread_high_pct", "filter_ratio_shallow_pct",
    "filter_loss_cooldown_cnt", "filter_btc_block_cnt",
    "filter_btc_block_trend_cnt",
    # COLUMN_GUIDE 전용 컬럼 (TRADE/DAILY_SUMMARY 행에서는 빈 값)
    "col_name", "col_description",
]


# ── 컬럼 설명 사전 ────────────────────────────────────────────────────────────
# (section, type, description, example, interpretation_guide)
COLUMN_DESCRIPTIONS: list[tuple[str, str, str, str, str]] = [
    # 섹션 1: 식별/시간
    ("식별/시간", "row_type",          "str",   "행 유형: TRADE=개별거래 / DAILY_SUMMARY=일별요약 / COLUMN_GUIDE=컬럼설명",         "TRADE",         ""),
    ("식별/시간", "trade_date",         "date",  "거래 기준 날짜 (KST)",                                                              "2026-04-13",    ""),
    ("식별/시간", "trade_id",           "str",   "당일 순번 ID (T001~)",                                                              "T003",          ""),
    ("식별/시간", "order_uuid",         "str",   "Upbit 주문 UUID — 원장 대사용",                                                     "",              ""),
    # 섹션 2: 종목
    ("종목",     "market",             "str",   "거래쌍 (KRW-XXX 형식)",                                                             "KRW-ORDER",     ""),
    ("종목",     "coin",               "str",   "코인 티커",                                                                          "ORDER",         ""),
    ("종목",     "coin_price_tier",    "str",   "가격 구간: LOW(<300원) / MID(<1000원) / HIGH(1000원+)",                             "LOW",           "저가 코인은 1틱 노이즈 영향 큼"),
    # 섹션 3: 진입
    ("진입",     "entry_time_kst",     "time",  "진입 체결 시각 (KST HH:MM:SS)",                                                    "09:52:08",      ""),
    ("진입",     "entry_price",        "float", "진입 체결가 (원)",                                                                   "91.90",         ""),
    ("진입",     "entry_qty",          "float", "진입 수량",                                                                          "596.75",        ""),
    ("진입",     "entry_amount_krw",   "float", "진입 금액 (원) = entry_price × entry_qty",                                          "54882.33",      ""),
    ("진입",     "entry_trigger",      "str",   "진입 트리거: pullback / breakout",                                                  "pullback",      ""),
    ("진입",     "pullback_type",      "str",   "눌림목 유형: SWING=고점 대비 낙폭 / AH-HA=바닥 반등 확인 / CLASSIC=스파이크 기반", "SWING",         "유형별 승률 비교 핵심 지표"),
    ("진입",     "scenario_id",        "str",   "ML 시나리오 분류 ID",                                                               "S4_LOW_MOMO",   ""),
    ("진입",     "zone",               "str",   "호가 구간 레이블 (ZONE1 등)",                                                        "NONE",          ""),
    # 섹션 4: 진입 지표
    ("진입지표",  "entry_rvi",          "float", "RVI(상대거래량지수): 현재 거래량 ÷ 과거 평균. 1.0 기준, 높을수록 강한 모멘텀",     "1.36",          ">2.0 = 강한 신호"),
    ("진입지표",  "entry_pct_60s",      "float", "진입 직전 60초 가격 변화율 (소수점). 눌림목 반등 모멘텀 측정",                     "0.005470",      "0.004~0.014 = 이상적"),
    ("진입지표",  "entry_cvd_10s",      "float", "10초 누적 거래량 차이 (매수-매도). 양수=매수 우위",                                "103881.78",     "양수이고 클수록 강한 매수세"),
    ("진입지표",  "entry_cvd_slope_30s","float", "30초 CVD 기울기. 음→양 전환이 AH-HA 핵심 신호",                                   "15359.28",      "양수 = 매수 압력 증가 중"),
    ("진입지표",  "entry_obp",          "float", "호가창 매수 압력 (Order Book Pressure). 1.0 = 균형",                              "1.67",          ">1.0 = 매수 우위"),
    ("진입지표",  "entry_trade_imbalance","float","체결 불균형 비율 (매수 체결 ÷ 전체 체결)",                                         "5.01",          ">0.5 = 매수 체결 우세"),
    ("진입지표",  "entry_pullback_ratio","float","스파이크 대비 눌림 비율 (0~1). 스파이크 크기 대비 얼마나 눌렸는지",               "0.4556",        "0.30~0.60 = 이상적 구간"),
    ("진입지표",  "entry_rule_score",   "float", "규칙 기반 진입 점수 (0~100). 각 지표 가중합산",                                    "75.04",         ">60 = 양질의 진입"),
    ("진입지표",  "entry_segment_score","float", "ML 세그먼트 모델 점수 (0~1). 현재 시장 상황 유사도",                              "0.6834",        ">0.5 = 긍정적"),
    # 섹션 5: 청산
    ("청산",     "exit_time_kst",      "time",  "청산 체결 시각 (KST HH:MM:SS)",                                                   "09:55:00",      ""),
    ("청산",     "exit_price",         "float", "청산 체결가 (원)",                                                                   "90.80",         ""),
    ("청산",     "exit_reason",        "str",   "청산 사유: take_profit / stop_loss / partial_take_full_close / time_stop / manual", "stop_loss",     "손절 비중이 높으면 진입 타이밍 검토 필요"),
    ("청산",     "hold_duration_min",  "float", "보유 시간 (분). 짧은 SL은 진입 직후 역방향 의미",                                  "2.9",           "<1분 SL = 즉시 역방향 신호"),
    ("청산",     "exit_order_mode",    "str",   "청산 주문 방식: market / limit",                                                    "market",        ""),
    # 섹션 6: 손익
    ("손익",     "gross_pnl_krw",      "float", "세전 손익 (원) = (청산가-진입가) × 수량",                                           "885.44",        ""),
    ("손익",     "fee_krw",            "float", "수수료 합계 (원) = 진입+청산 각 0.05%",                                             "58.12",         ""),
    ("손익",     "net_pnl_krw",        "float", "순손익 (원) = gross_pnl - fee",                                                     "827.31",        ""),
    ("손익",     "pnl_pct",            "float", "순손익률 (%): (청산가-진입가)/진입가 × 100. 수수료 포함",                           "1.5351",        "양수=수익 음수=손실"),
    ("손익",     "win_loss",           "str",   "승패 구분: WIN / LOSS / BREAKEVEN",                                                 "WIN",           ""),
    # 섹션 7: 리스크
    ("리스크",   "peak_pnl_pct",       "float", "보유 중 최고 수익률 (%). peak에서 못 나왔으면 TP 설정 검토",                       "1.5351",        ""),
    ("리스크",   "drawdown_pct",       "float", "peak → exit 낙폭 (%). 클수록 수익을 많이 반납한 것",                               "0.0000",        ">peak의 50% = TP 하향 고려"),
    ("리스크",   "tp_pct",             "float", "목표 수익률 설정값 (%)",                                                             "1.5000",        ""),
    ("리스크",   "sl_pct",             "float", "손절 설정값 (%)",                                                                    "0.8000",        ""),
    ("리스크",   "risk_reward_ratio",  "float", "TP÷SL 비율. 손익분기 승률 = SL/(TP+SL)",                                          "1.88",          "R/R=1.88이면 손익분기 승률 34.8%"),
    ("리스크",   "atr",                "float", "ATR(평균진폭): 최근 변동성 측정치",                                                  "13.64",         ""),
    # 섹션 8: 당일 누적
    ("당일누적",  "daily_trade_num",    "int",   "당일 누적 거래 번호",                                                               "3",             ""),
    ("당일누적",  "daily_cumulative_pnl_krw","float","당일 누적 순손익 (원). 당일 자금 흐름 파악",                                   "-117.28",       ""),
    ("당일누적",  "daily_win_count",    "int",   "당일 누적 승리 건수",                                                               "1",             ""),
    ("당일누적",  "daily_loss_count",   "int",   "당일 누적 패배 건수",                                                               "2",             ""),
    # DAILY_SUMMARY 전용
    ("일별요약",  "summary_total_trades","int",  "당일 총 거래 건수",                                                                  "8",             ""),
    ("일별요약",  "summary_win_rate_pct","float","당일 승률 (%)",                                                                     "25.00",         ">35% = 손익분기 이상 (R/R=1.88 기준)"),
    ("일별요약",  "summary_net_pnl_krw","float", "당일 순손익 합계 (원)",                                                             "-2362.29",      ""),
    ("일별요약",  "summary_gross_pnl_krw","float","당일 세전 손익 합계 (원)",                                                          "-1906.87",      ""),
    ("일별요약",  "summary_fee_krw",    "float", "당일 수수료 합계 (원)",                                                              "455.39",        ""),
    ("일별요약",  "summary_avg_hold_min","float","당일 평균 보유시간 (분)",                                                            "29.3",          "<2분 SL 비중 높으면 진입 타이밍 불량"),
    ("일별요약",  "summary_best_pnl_pct","float","당일 최고 수익률 (%)",                                                              "1.5351",        ""),
    ("일별요약",  "summary_worst_pnl_pct","float","당일 최저 수익률 (%)",                                                             "-1.5171",       ""),
    ("일별요약",  "summary_max_drawdown_pct","float","당일 최대 낙폭 (%)",                                                            "2.0408",        ""),
    ("일별요약",  "summary_avg_rule_score","float","당일 평균 진입 점수 (0~100)",                                                     "71.49",         ">60 = 양질 진입 유지"),
    ("일별요약",  "summary_wins",       "int",   "당일 승리 건수",                                                                    "2",             ""),
    ("일별요약",  "summary_losses",     "int",   "당일 패배 건수",                                                                    "6",             ""),
    # 섹션 9: 필터 차단 통계
    ("필터통계",  "filter_total_skip",  "int",   "당일 총 진입 차단(skip) 건수. 전체 신호 중 필터에 걸린 횟수",                      "158223",        ""),
    ("필터통계",  "filter_entry_ratio_pct","float","진입 전환율 (%): 진입건수÷(진입+차단) × 100",                                    "0.02",          "<0.1% = 시장 환경 불리 / 필터 과도"),
    ("필터통계",  "filter_cvd_slope_low_pct","float","CVD slope 낮아 차단된 비율 (%). 시장 전반 매도 압력 지표",                     "73.3",          ">60% = 약세장 또는 cvd_slope_min 완화 검토"),
    ("필터통계",  "filter_cvd10_low_pct","float","CVD 10초 낮아 차단 비율 (%). 단기 매수세 부재 신호",                               "14.9",          ">30% = 단기 매수세 부족"),
    ("필터통계",  "filter_imbalance_low_pct","float","체결 불균형 낮아 차단 비율 (%). 매도 체결 우세",                               "11.8",          ">20% = 매도 체결 우세 구간"),
    ("필터통계",  "filter_not_ready_pct","float","PULLBACK_WAIT 미달 차단 비율 (%). 눌림목 형성 안 됨",                              "37.0",          ">40% = 눌림목 자체가 적게 발생"),
    ("필터통계",  "filter_spread_high_pct","float","스프레드 높아 차단 비율 (%). 유동성 부족 신호",                                   "3.7",           ">20% = 시장 유동성 저하"),
    ("필터통계",  "filter_ratio_shallow_pct","float","눌림목 너무 얕아 차단 비율 (%). min_drop 기준 관련",                           "15.0",          "높으면 min_drop_pct 완화 검토"),
    ("필터통계",  "filter_loss_cooldown_cnt","int","손실 쿨다운으로 차단된 건수. 동일 종목 재진입 억제 작동 횟수",                   "12",            "클수록 연속 손실 후 재진입 억제 작동 중"),
    ("필터통계",  "filter_btc_block_cnt","int",  "BTC 1분 급락으로 차단된 건수",                                                      "5",             "클수록 BTC 단기 급락 발생"),
    ("필터통계",  "filter_btc_block_trend_cnt","int","BTC 중기 하락 레짐으로 차단된 건수. 하락장 자동 방어 작동",                    "45",            "클수록 BTC 하락장 방어 작동 중"),
    # COLUMN_GUIDE 전용
    ("메타",     "col_name",           "str",   "COLUMN_GUIDE 행 전용: 이 행이 설명하는 컬럼명",                                     "entry_rvi",     ""),
    ("메타",     "col_description",    "str",   "COLUMN_GUIDE 행 전용: 해당 컬럼의 의미·해석 가이드",                               "RVI 지수...",   ""),
]


# ══════════════════════════════════════════════════════════════════════════════
#  유틸
# ══════════════════════════════════════════════════════════════════════════════

def ts_to_kst(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=KST)


def ts_to_date_kst(ts: float) -> str:
    return ts_to_kst(ts).strftime("%Y-%m-%d")


def ts_to_time_kst(ts: float) -> str:
    return ts_to_kst(ts).strftime("%H:%M:%S")


def price_tier(price: float) -> str:
    if price < 300:
        return "LOW"
    elif price < 1000:
        return "MID"
    return "HIGH"


def pullback_type_from_event(ev: dict) -> str:
    """trades.jsonl 매수 이벤트에서 pullback_type 판별"""
    trigger = ev.get("entry_trigger", "")
    if trigger != "pullback":
        return "N/A"
    is_swing = ev.get("is_swing_pullback", False)
    price_bottom = ev.get("price_bottom_ok", False)
    if is_swing and price_bottom:
        return "AH-HA"
    elif is_swing:
        return "SWING"
    return "CLASSIC"


def fmt_float(v: Any, decimals: int = 4) -> str:
    if v is None:
        return ""
    try:
        return f"{float(v):.{decimals}f}"
    except (TypeError, ValueError):
        return ""


def fmt_krw(v: Any) -> str:
    if v is None:
        return ""
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return ""


# ══════════════════════════════════════════════════════════════════════════════
#  데이터 로딩
# ══════════════════════════════════════════════════════════════════════════════

def _sorted_jsonl_files_newest_first(dirs: list[Path], glob_pattern: str) -> list[str]:
    """
    로그 파일을 최신 파일부터 반환.
    파일명 규칙: 'xxx.jsonl' (숫자 없음 = 현재/최신),
                'xxx N.jsonl' (N이 클수록 오래됨).
    수정 시각 내림차순 정렬로 처리.
    """
    files: list[tuple[float, str]] = []
    for d in dirs:
        for fp in glob.glob(str(d / glob_pattern)):
            try:
                mtime = os.path.getmtime(fp)
                files.append((mtime, fp))
            except OSError:
                pass
    files.sort(key=lambda x: x[0], reverse=True)  # 최신 mtime 우선
    return [fp for _, fp in files]


def load_sell_events(target_dates: list[str] | None = None) -> list[dict]:
    """
    monitor_events*.jsonl 에서 sell_sent 이벤트 로드.
    target_dates 지정 시: 해당 날짜 + 전후 1일 버퍼 범위 파일만 로드 (최신→구파일).
    rebuild=True (target_dates=None) 시: 전체 파일 로드.
    """
    sell_events: list[dict] = []
    files = _sorted_jsonl_files_newest_first(MON_LOGS_DIRS, "monitor_events*.jsonl")

    if target_dates:
        # 대상 날짜 범위: 가장 오래된 target_date - 1일 ~ 가장 최신 + 1일
        kst_dates = sorted(target_dates)
        cutoff_old = (
            datetime.strptime(kst_dates[0], "%Y-%m-%d") - timedelta(days=1)
        ).strftime("%Y-%m-%d")
        cutoff_new = (
            datetime.strptime(kst_dates[-1], "%Y-%m-%d") + timedelta(days=1)
        ).strftime("%Y-%m-%d")
        reached_old_enough = False

        for filepath in files:
            file_events: list[dict] = []
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                            if ev.get("status") == "sell_sent" and ev.get("ts"):
                                d = ts_to_date_kst(float(ev["ts"]))
                                if cutoff_old <= d <= cutoff_new:
                                    file_events.append(ev)
                                elif d < cutoff_old:
                                    reached_old_enough = True
                        except (json.JSONDecodeError, ValueError):
                            continue
            except OSError:
                continue
            sell_events.extend(file_events)
            if reached_old_enough:
                break
    else:
        # 전체 로드
        for filepath in files:
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                            if ev.get("status") == "sell_sent":
                                sell_events.append(ev)
                        except json.JSONDecodeError:
                            continue
            except OSError:
                continue

    return sell_events


def load_buy_events(target_dates: list[str] | None = None) -> list[dict]:
    """trades*.jsonl 에서 매수 이벤트 로드"""
    buy_events: list[dict] = []
    files = _sorted_jsonl_files_newest_first([LOGS_DIR], "trades*.jsonl")

    if target_dates:
        kst_dates = sorted(target_dates)
        cutoff_old = (
            datetime.strptime(kst_dates[0], "%Y-%m-%d") - timedelta(days=1)
        ).strftime("%Y-%m-%d")
        cutoff_new = (
            datetime.strptime(kst_dates[-1], "%Y-%m-%d") + timedelta(days=1)
        ).strftime("%Y-%m-%d")
        reached_old_enough = False

        for filepath in files:
            file_events: list[dict] = []
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                            if ev.get("ts") and ev.get("market"):
                                d = ts_to_date_kst(float(ev["ts"]))
                                if cutoff_old <= d <= cutoff_new:
                                    file_events.append(ev)
                                elif d < cutoff_old:
                                    reached_old_enough = True
                        except (json.JSONDecodeError, ValueError):
                            continue
            except OSError:
                continue
            buy_events.extend(file_events)
            if reached_old_enough:
                break
    else:
        for filepath in files:
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                            if ev.get("ts") and ev.get("market"):
                                buy_events.append(ev)
                        except json.JSONDecodeError:
                            continue
            except OSError:
                continue

    return buy_events


def _iter_jsonl_reversed(filepath: str, chunk_size: int = 65536):
    """JSONL 파일을 맨 끝에서 한 줄씩 역순으로 yield한다 (대용량 최적화).

    decisions.jsonl 처럼 시간 순 기록 파일에서 최신 날짜 데이터를
    빠르게 읽기 위해 파일 후미부터 청크 단위로 역방향 스캔한다.
    """
    with open(filepath, "rb") as f:
        f.seek(0, 2)  # 파일 끝으로 이동
        remaining = f.tell()
        buf = b""
        while remaining > 0:
            read_size = min(chunk_size, remaining)
            remaining -= read_size
            f.seek(remaining)
            data = f.read(read_size)
            buf = data + buf
            lines = buf.split(b"\n")
            buf = lines[0]  # 첫 조각은 다음 청크와 합쳐야 하므로 보관
            for line in reversed(lines[1:]):
                stripped = line.strip()
                if stripped:
                    yield stripped.decode("utf-8", errors="replace")
        if buf.strip():
            yield buf.strip().decode("utf-8", errors="replace")


def load_filter_stats(target_date: str) -> dict:
    """
    decisions*.jsonl에서 특정 날짜의 필터 차단 통계를 집계한다.

    파일이 시간 순으로 기록되므로 파일 후미부터 역방향 스캔하여
    대용량 파일(수백 MB)에서도 빠르게 당일 데이터만 수집한다.

    반환값:
        {
            "total_skip": int,          # 당일 전체 skip 건수
            "entry_count": int,         # 당일 buy_sent 건수
            "reasons": {reason: count}, # skip 사유별 건수
        }
    """
    files = _sorted_jsonl_files_newest_first([LOGS_DIR], "decisions*.jsonl")
    reasons: dict[str, int] = defaultdict(int)
    entry_count = 0
    total_skip = 0

    for filepath in files:
        found_target = False
        passed_target = False
        try:
            for raw_line in _iter_jsonl_reversed(filepath):
                try:
                    ev = json.loads(raw_line)
                    ts = ev.get("ts")
                    if not ts:
                        continue
                    date_str = ts_to_date_kst(float(ts))
                    if date_str == target_date:
                        found_target = True
                        status = ev.get("status", "")
                        if status == "skip":
                            reason = ev.get("reason", "other")
                            reasons[reason] += 1
                            total_skip += 1
                        elif status == "buy_sent":
                            entry_count += 1
                    elif date_str < target_date:
                        # target_date보다 오래된 날짜 진입 → 이 파일에서 더 읽을 필요 없음
                        if found_target:
                            passed_target = True
                            break
                        # 아직 target_date 데이터를 못 찾았으면 이전 파일에 있을 수 있음
                        break
                    # date_str > target_date: 아직 더 읽어야 함 (역방향이므로 최신 날짜가 먼저)
                except (json.JSONDecodeError, ValueError):
                    continue
        except OSError:
            continue
        # target 날짜 데이터를 충분히 수집했으면 다음 파일 불필요
        if found_target and passed_target:
            break

    return {
        "total_skip": total_skip,
        "entry_count": entry_count,
        "reasons": dict(reasons),
    }


def build_column_guide_rows() -> list[dict]:
    """COLUMN_GUIDE 행 목록 생성 (CSV 상단 고정)"""
    rows: list[dict] = []
    for section, col_name, col_type, description, example, note in COLUMN_DESCRIPTIONS:
        row: dict = {c: "" for c in COLUMNS}
        row["row_type"] = "COLUMN_GUIDE"
        row["trade_date"] = ""
        row["col_name"] = col_name
        guide_text = f"[{section}] [{col_type}] {description}"
        if example:
            guide_text += f"  예시:{example}"
        if note:
            guide_text += f"  ※{note}"
        row["col_description"] = guide_text
        rows.append(row)
    return rows


# ══════════════════════════════════════════════════════════════════════════════
#  조인 로직
# ══════════════════════════════════════════════════════════════════════════════

def build_buy_index(buy_events: list[dict]) -> dict[str, list[dict]]:
    """market → [buy_event, ...] 인덱스 (ts 오름차순)"""
    idx: dict[str, list[dict]] = defaultdict(list)
    for ev in buy_events:
        market = ev.get("market")
        if market and ev.get("ts"):
            idx[market].append(ev)
    for market in idx:
        idx[market].sort(key=lambda x: x["ts"])
    return idx


def match_buy(sell_ev: dict, buy_idx: dict[str, list[dict]]) -> dict | None:
    """sell 이벤트와 가장 최근 매칭되는 buy 이벤트 반환"""
    market = sell_ev.get("market")
    sell_ts = float(sell_ev.get("ts", 0))
    candidates = [
        b for b in buy_idx.get(market, [])
        if b["ts"] < sell_ts and (sell_ts - b["ts"]) < MAX_HOLD_SEC
    ]
    return max(candidates, key=lambda x: x["ts"]) if candidates else None


# ══════════════════════════════════════════════════════════════════════════════
#  거래 레코드 생성
# ══════════════════════════════════════════════════════════════════════════════

def build_trade_row(
    sell_ev: dict,
    buy_ev: dict | None,
    trade_date: str,
    trade_num: int,
    cum_pnl: float,
    win_count: int,
    loss_count: int,
) -> dict:
    """단일 TRADE 행 딕셔너리 생성"""
    row: dict[str, Any] = {col: "" for col in COLUMNS}

    # 섹션 1: 식별
    row["row_type"] = "TRADE"
    row["trade_date"] = trade_date
    row["trade_id"] = f"T{trade_num:03d}"
    row["order_uuid"] = sell_ev.get("order_uuid", "")

    # 매도 기준 기본값
    entry_price = float(sell_ev.get("entry", 0) or 0)
    exit_price = float(sell_ev.get("price", 0) or 0)
    sold_qty = float(sell_ev.get("sold_qty", 0) or 0)
    sell_ts = float(sell_ev.get("ts", 0))

    # 섹션 2: 종목
    market = sell_ev.get("market", "")
    coin = market.replace("KRW-", "") if market.startswith("KRW-") else market
    row["market"] = market
    row["coin"] = coin
    row["coin_price_tier"] = price_tier(entry_price) if entry_price else ""

    # 섹션 3: 진입
    if buy_ev:
        buy_ts = float(buy_ev.get("ts", sell_ts))
        row["entry_time_kst"] = ts_to_time_kst(buy_ts)
        buy_price = float(buy_ev.get("price", entry_price) or entry_price)
        row["entry_price"] = fmt_float(buy_price, 2)
        row["entry_qty"] = fmt_float(sold_qty, 4)
        row["entry_amount_krw"] = fmt_krw(buy_price * sold_qty)
        row["entry_trigger"] = buy_ev.get("entry_trigger", sell_ev.get("entry_trigger", ""))
        row["pullback_type"] = pullback_type_from_event(buy_ev)
        row["scenario_id"] = buy_ev.get("scenario_id", "")
        row["zone"] = buy_ev.get("zone", "")
    else:
        row["entry_time_kst"] = ""
        row["entry_price"] = fmt_float(entry_price, 2)
        row["entry_qty"] = fmt_float(sold_qty, 4)
        row["entry_amount_krw"] = fmt_krw(entry_price * sold_qty)
        row["entry_trigger"] = sell_ev.get("entry_trigger", "unknown")
        row["pullback_type"] = "N/A"
        row["scenario_id"] = ""
        row["zone"] = ""

    # 섹션 4: 진입 지표 (buy_ev에서)
    if buy_ev:
        row["entry_rvi"] = fmt_float(buy_ev.get("rvi"), 4)
        row["entry_pct_60s"] = fmt_float(buy_ev.get("pct_change_60s"), 6)
        row["entry_cvd_10s"] = fmt_float(buy_ev.get("cvd_10s"), 2)
        row["entry_cvd_slope_30s"] = fmt_float(buy_ev.get("cvd_slope_30s"), 2)
        row["entry_obp"] = fmt_float(buy_ev.get("obp"), 4)
        row["entry_trade_imbalance"] = fmt_float(buy_ev.get("trade_imbalance"), 4)
        row["entry_pullback_ratio"] = fmt_float(buy_ev.get("pullback_ratio"), 4)
        row["entry_rule_score"] = fmt_float(buy_ev.get("rule_score"), 2)
        row["entry_segment_score"] = fmt_float(buy_ev.get("segment_model_score"), 4)

    # 섹션 5: 청산
    row["exit_time_kst"] = ts_to_time_kst(sell_ts)
    row["exit_price"] = fmt_float(exit_price, 2)
    row["exit_reason"] = sell_ev.get("reason", "")
    # 보유 시간 (분)
    if buy_ev and buy_ev.get("ts"):
        hold_sec = sell_ts - float(buy_ev["ts"])
        row["hold_duration_min"] = fmt_float(hold_sec / 60.0, 1)
    row["exit_order_mode"] = sell_ev.get("exit_order_mode", "")

    # 섹션 6: 손익
    gross_pnl = float(sell_ev.get("gross_pnl_krw_est", 0) or 0)
    fee_krw = float(sell_ev.get("fee_krw_est", 0) or 0)
    net_pnl = float(sell_ev.get("net_pnl_krw_est", 0) or 0)
    pnl_pct = float(sell_ev.get("pnl_pct", 0) or 0)

    row["gross_pnl_krw"] = fmt_krw(gross_pnl)
    row["fee_krw"] = fmt_krw(fee_krw)
    row["net_pnl_krw"] = fmt_krw(net_pnl)
    row["pnl_pct"] = fmt_float(pnl_pct * 100, 4)  # % 단위로 저장
    if pnl_pct > 0.0001:
        row["win_loss"] = "WIN"
    elif pnl_pct < -0.0001:
        row["win_loss"] = "LOSS"
    else:
        row["win_loss"] = "BREAKEVEN"

    # 섹션 7: 리스크
    peak_pnl = float(sell_ev.get("peak", entry_price) or entry_price)
    if entry_price > 0:
        peak_pnl_pct = (peak_pnl - entry_price) / entry_price
    else:
        peak_pnl_pct = 0.0
    drawdown = float(sell_ev.get("drawdown_pct", 0) or 0)
    tp = float(sell_ev.get("tp_pct", 0) or 0)
    sl = float(sell_ev.get("dynamic_sl_pct") or sell_ev.get("sl_pct", 0) or 0)
    atr = float(sell_ev.get("atr", 0) or 0)

    row["peak_pnl_pct"] = fmt_float(peak_pnl_pct * 100, 4)
    row["drawdown_pct"] = fmt_float(drawdown * 100, 4)
    row["tp_pct"] = fmt_float(tp * 100, 4)
    row["sl_pct"] = fmt_float(sl * 100, 4)
    row["risk_reward_ratio"] = fmt_float(tp / sl, 2) if sl and sl > 0 else ""
    row["atr"] = fmt_float(atr, 4)

    # 섹션 8: 당일 누적
    new_cum = cum_pnl + net_pnl
    new_win = win_count + (1 if pnl_pct > 0.0001 else 0)
    new_loss = loss_count + (1 if pnl_pct < -0.0001 else 0)
    row["daily_trade_num"] = trade_num
    row["daily_cumulative_pnl_krw"] = fmt_krw(new_cum)
    row["daily_win_count"] = new_win
    row["daily_loss_count"] = new_loss

    return row, new_cum, new_win, new_loss


def build_daily_summary_row(
    trade_date: str,
    trades: list[dict],
    filter_stats: dict | None = None,
) -> dict:
    """DAILY_SUMMARY 행 생성"""
    row: dict[str, Any] = {col: "" for col in COLUMNS}
    row["row_type"] = "DAILY_SUMMARY"
    row["trade_date"] = trade_date

    if not trades:
        row["summary_total_trades"] = 0
        row["summary_win_rate_pct"] = ""
        row["summary_net_pnl_krw"] = "0.00"
        row["summary_wins"] = 0
        row["summary_losses"] = 0
        _fill_filter_stats(row, filter_stats)
        return row

    pnl_pcts = []
    net_pnls = []
    gross_pnls = []
    fees = []
    hold_mins = []
    rule_scores = []
    drawdowns = []
    wins = 0
    losses = 0

    for t in trades:
        try:
            pnl_pct_val = float(t.get("pnl_pct") or 0)
        except (TypeError, ValueError):
            pnl_pct_val = 0.0
        pnl_pcts.append(pnl_pct_val)

        def _fval(k: str) -> float:
            try:
                return float(t.get(k) or 0)
            except (TypeError, ValueError):
                return 0.0

        net_pnls.append(_fval("net_pnl_krw"))
        gross_pnls.append(_fval("gross_pnl_krw"))
        fees.append(_fval("fee_krw"))
        if t.get("hold_duration_min"):
            try:
                hold_mins.append(float(t["hold_duration_min"]))
            except (TypeError, ValueError):
                pass
        if t.get("entry_rule_score"):
            try:
                rule_scores.append(float(t["entry_rule_score"]))
            except (TypeError, ValueError):
                pass
        if t.get("drawdown_pct"):
            try:
                drawdowns.append(abs(float(t["drawdown_pct"])))
            except (TypeError, ValueError):
                pass
        wl = t.get("win_loss", "")
        if wl == "WIN":
            wins += 1
        elif wl == "LOSS":
            losses += 1

    total = len(trades)
    win_rate = (wins / total * 100) if total > 0 else 0.0
    total_net = sum(net_pnls)
    total_gross = sum(gross_pnls)
    total_fee = sum(fees)
    avg_hold = sum(hold_mins) / len(hold_mins) if hold_mins else 0.0
    avg_score = sum(rule_scores) / len(rule_scores) if rule_scores else 0.0
    max_dd = max(drawdowns) if drawdowns else 0.0
    best = max(pnl_pcts) if pnl_pcts else 0.0
    worst = min(pnl_pcts) if pnl_pcts else 0.0

    row["summary_total_trades"] = total
    row["summary_win_rate_pct"] = fmt_float(win_rate, 2)
    row["summary_net_pnl_krw"] = fmt_krw(total_net)
    row["summary_gross_pnl_krw"] = fmt_krw(total_gross)
    row["summary_fee_krw"] = fmt_krw(total_fee)
    row["summary_avg_hold_min"] = fmt_float(avg_hold, 1)
    row["summary_best_pnl_pct"] = fmt_float(best, 4)
    row["summary_worst_pnl_pct"] = fmt_float(worst, 4)
    row["summary_max_drawdown_pct"] = fmt_float(max_dd, 4)
    row["summary_avg_rule_score"] = fmt_float(avg_score, 2)
    row["summary_wins"] = wins
    row["summary_losses"] = losses
    _fill_filter_stats(row, filter_stats)
    return row


def _fill_filter_stats(row: dict, filter_stats: dict | None) -> None:
    """DAILY_SUMMARY 행에 필터 차단 통계 컬럼을 채운다."""
    if not filter_stats:
        return
    total_skip = filter_stats.get("total_skip", 0)
    entry_count = filter_stats.get("entry_count", 0)
    reasons = filter_stats.get("reasons", {})
    total_signals = total_skip + entry_count

    row["filter_total_skip"] = total_skip
    row["filter_entry_ratio_pct"] = (
        fmt_float(entry_count / total_signals * 100, 2)
        if total_signals > 0
        else "0.00"
    )

    def _pct(reason_key: str) -> str:
        if total_skip == 0:
            return ""
        return fmt_float(reasons.get(reason_key, 0) / total_skip * 100, 1)

    row["filter_cvd_slope_low_pct"]    = _pct("pullback_cvd_slope_low")
    row["filter_cvd10_low_pct"]        = _pct("pullback_cvd10_low")
    row["filter_imbalance_low_pct"]    = _pct("pullback_imbalance_low")
    row["filter_not_ready_pct"]        = _pct("pullback_not_ready")
    row["filter_spread_high_pct"]      = _pct("pullback_spread_high")
    row["filter_ratio_shallow_pct"]    = _pct("pullback_ratio_too_shallow")
    row["filter_loss_cooldown_cnt"]    = reasons.get("loss_cooldown", 0)
    row["filter_btc_block_cnt"]        = reasons.get("btc_block", 0)
    row["filter_btc_block_trend_cnt"]  = reasons.get("btc_block_trend", 0)


# ══════════════════════════════════════════════════════════════════════════════
#  이미 처리된 날짜 확인
# ══════════════════════════════════════════════════════════════════════════════

def get_processed_dates() -> set[str]:
    """CSV 파일에 이미 기록된 날짜 집합 반환"""
    if not OUTPUT_CSV.exists():
        return set()
    processed = set()
    try:
        with open(OUTPUT_CSV, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                d = row.get("trade_date", "")
                if d:
                    processed.add(d)
    except Exception:
        pass
    return processed


# ══════════════════════════════════════════════════════════════════════════════
#  날짜별 처리
# ══════════════════════════════════════════════════════════════════════════════

def process_date(
    target_date: str,
    sell_events: list[dict],
    buy_idx: dict[str, list[dict]],
) -> list[dict]:
    """특정 날짜의 TRADE 행 + DAILY_SUMMARY 행 리스트 반환"""
    # 해당 날짜의 sell_sent 이벤트만 필터 (KST 기준)
    day_sells = [
        ev for ev in sell_events
        if ts_to_date_kst(float(ev["ts"])) == target_date
    ]
    # ts 오름차순 정렬
    day_sells.sort(key=lambda x: float(x["ts"]))

    rows: list[dict] = []
    cum_pnl = 0.0
    win_count = 0
    loss_count = 0
    trade_rows_for_summary: list[dict] = []

    for i, sell_ev in enumerate(day_sells, start=1):
        buy_ev = match_buy(sell_ev, buy_idx)
        trade_row, cum_pnl, win_count, loss_count = build_trade_row(
            sell_ev=sell_ev,
            buy_ev=buy_ev,
            trade_date=target_date,
            trade_num=i,
            cum_pnl=cum_pnl,
            win_count=win_count,
            loss_count=loss_count,
        )
        rows.append(trade_row)
        trade_rows_for_summary.append(trade_row)

    # DAILY_SUMMARY 행 추가 (필터 차단 통계 포함)
    filter_stats = load_filter_stats(target_date)
    summary_row = build_daily_summary_row(target_date, trade_rows_for_summary, filter_stats)
    rows.append(summary_row)

    return rows


# ══════════════════════════════════════════════════════════════════════════════
#  CSV 쓰기
# ══════════════════════════════════════════════════════════════════════════════

def _build_sorted_data_rows(all_rows: list[dict]) -> list[dict]:
    """TRADE/DAILY_SUMMARY 행을 날짜 내림차순으로 정렬하여 반환."""
    from itertools import groupby

    # COLUMN_GUIDE 행은 제외하고 날짜 기준 정렬
    data_rows = [r for r in all_rows if r.get("row_type") != "COLUMN_GUIDE"]
    data_rows.sort(key=lambda r: r.get("trade_date", "0000-00-00"), reverse=True)

    final_rows: list[dict] = []
    for _dt, group in groupby(data_rows, key=lambda r: r.get("trade_date", "")):
        day_rows = list(group)
        trades_in_day = sorted(
            [r for r in day_rows if r.get("row_type") == "TRADE"],
            key=lambda r: r.get("trade_id", ""),
        )
        summaries_in_day = [r for r in day_rows if r.get("row_type") == "DAILY_SUMMARY"]
        final_rows.extend(trades_in_day)
        final_rows.extend(summaries_in_day)
    return final_rows


def write_rows_to_csv(new_rows: list[dict], rebuild: bool = False) -> None:
    """새 행들을 CSV에 추가 (rebuild=True 이면 기존 파일 덮어쓰기).

    파일 구조:
      1. COLUMN_GUIDE 행들 (헤더 직후 고정, 1회만 기록)
      2. 날짜 내림차순 TRADE / DAILY_SUMMARY 행들
    """
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    guide_rows = build_column_guide_rows()

    if rebuild or not OUTPUT_CSV.exists():
        with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(guide_rows)
            writer.writerows(_build_sorted_data_rows(new_rows))
        return

    # 기존 파일 읽기
    existing_rows: list[dict] = []
    existing_dates: set[str] = set()
    try:
        with open(OUTPUT_CSV, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rt = row.get("row_type", "")
                # 기존 COLUMN_GUIDE 행은 새로 교체하므로 제외
                if rt == "COLUMN_GUIDE":
                    continue
                existing_rows.append(dict(row))
                if row.get("trade_date"):
                    existing_dates.add(row["trade_date"])
    except Exception:
        pass

    # 새 날짜만 필터 (idempotent: 이미 있는 날짜는 건너뜀)
    new_dates_added = set(r["trade_date"] for r in new_rows if r.get("trade_date"))
    truly_new = [r for r in new_rows if r.get("trade_date") not in existing_dates]

    if not truly_new:
        print(f"  [SKIP] 이미 처리된 날짜 — 추가 없음 ({sorted(new_dates_added)})")
        return

    all_rows = truly_new + existing_rows
    final_rows = _build_sorted_data_rows(all_rows)

    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(guide_rows)   # COLUMN_GUIDE 항상 맨 위 (최신 버전으로 교체)
        writer.writerows(final_rows)

    print(f"  [OK] {len(truly_new)}행 추가 (날짜: {sorted(new_dates_added)})")


# ══════════════════════════════════════════════════════════════════════════════
#  메인
# ══════════════════════════════════════════════════════════════════════════════

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="거래원장 CSV 자동 생성 (daily trade ledger generator)"
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="처리할 날짜 YYYY-MM-DD (기본값: 어제)",
    )
    parser.add_argument(
        "--from-date",
        type=str,
        default=None,
        help="이 날짜부터 오늘까지 전체 재처리",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="전체 로그를 재처리하여 CSV 새로 생성",
    )
    parser.add_argument(
        "--include-unknown",
        action="store_true",
        help="entry_trigger=unknown 포지션도 포함 (기본: 포함)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    print("=" * 60)
    print("  거래원장 생성 시작")
    print("=" * 60)

    # [1단계] 처리할 날짜 목록 먼저 결정 (데이터 로드 최적화를 위해)
    processed_dates = set() if args.rebuild else get_processed_dates()
    today = datetime.now(KST).date()

    if args.rebuild:
        # rebuild: 전체 로드 후 날짜 결정
        prelim_target_dates = None  # 전체 로드 신호
        print("[1/4] REBUILD 모드: 전체 로그 로드 중...")
    elif args.from_date:
        from_dt = datetime.strptime(args.from_date, "%Y-%m-%d").date()
        prelim_target_dates = [
            (today - timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range((today - from_dt).days + 1)
        ]
        prelim_target_dates = [d for d in prelim_target_dates if d not in processed_dates]
        print(f"[1/4] {args.from_date}부터 {len(prelim_target_dates)}일 로드 중...")
    elif args.date:
        prelim_target_dates = [args.date]
        print(f"[1/4] 지정 날짜 {args.date} 로드 중...")
    else:
        yesterday = (today - timedelta(days=1)).strftime("%Y-%m-%d")
        if yesterday in processed_dates:
            print(f"  [INFO] {yesterday} 이미 처리됨. 종료.")
            return
        prelim_target_dates = [yesterday]
        print(f"[1/4] 어제({yesterday}) 로드 중...")

    if prelim_target_dates is not None and not prelim_target_dates:
        print("  [INFO] 처리할 날짜 없음 (이미 모두 처리됨)")
        return

    # [2단계] 데이터 로드 (날짜 범위로 최적화)
    sell_events = load_sell_events(target_dates=prelim_target_dates)
    print(f"      sell_sent 이벤트 {len(sell_events)}건 로드 완료")

    print("[2/4] 매수 이벤트 로드 중...")
    buy_events = load_buy_events(target_dates=prelim_target_dates)
    buy_idx = build_buy_index(buy_events)
    print(f"      buy 이벤트 {len(buy_events)}건 ({len(buy_idx)}개 종목) 로드 완료")

    # [3단계] 처리할 날짜 확정
    if args.rebuild:
        target_dates = sorted(
            {ts_to_date_kst(float(ev["ts"])) for ev in sell_events},
            reverse=True,
        )
        print(f"[3/4] REBUILD: 전체 {len(target_dates)}일 처리")
    else:
        target_dates = prelim_target_dates  # type: ignore[assignment]
        print(f"[3/4] 처리 날짜: {target_dates}")

    if not target_dates:
        print("  [INFO] 처리할 날짜 없음")
        return

    # [4단계] 날짜별 처리
    all_new_rows: list[dict] = []
    for target_date in target_dates:
        rows = process_date(target_date, sell_events, buy_idx)
        trade_count = sum(1 for r in rows if r.get("row_type") == "TRADE")
        print(f"  {target_date}: {trade_count}건 거래")
        all_new_rows.extend(rows)

    # CSV 쓰기
    print("[5/5] CSV 파일 기록 중...")
    write_rows_to_csv(all_new_rows, rebuild=args.rebuild)

    print(f"\n완료: {OUTPUT_CSV}")
    print("=" * 60)


if __name__ == "__main__":
    main()
