#!/usr/bin/env python3
"""
실거래 집계 스크립트 (summarize_trades.py)
- monitor_events.jsonl에서 sell_sent 이벤트를 읽어 에이전트 실거래 P&L을 집계
- entry_trigger=unknown(에이전트가 매수하지 않은 기존 보유 코인)은 제외
- 날짜별 / 전체 집계 출력
- 이상 케이스(|pnl_pct| > 3%) 경고 출력
"""
import json
import datetime
import argparse
import os
import sys
from pathlib import Path
from collections import defaultdict

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_LOG_PATH = ROOT_DIR / "Monitoring_agent" / "logs" / "monitor_events.jsonl"
ALT_LOG_PATH = Path("/Volumes/One Touch/upbit_agent_logs/monitor_events.jsonl")

ANOMALY_THRESHOLD = 0.03  # |pnl_pct| > 3% → 이상 케이스


def load_sell_events(log_path: str) -> list[dict]:
    events = []
    with open(log_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                if ev.get("status") == "sell_sent":
                    events.append(ev)
            except json.JSONDecodeError:
                continue
    return events


def ts_to_kst(ts: float) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(
        ts, tz=datetime.timezone(datetime.timedelta(hours=9))
    )


def summarize(events: list[dict], include_unknown: bool = False) -> None:
    filtered = [
        ev for ev in events
        if include_unknown or ev.get("entry_trigger", "unknown") != "unknown"
    ]
    excluded = [ev for ev in events if ev.get("entry_trigger", "unknown") == "unknown"]

    if excluded:
        print(f"\n{'='*60}")
        print(f"[제외] entry_trigger=unknown 포지션 {len(excluded)}건 (에이전트 미매수 코인)")
        for ev in excluded:
            ts_str = ts_to_kst(float(ev["ts"])).strftime("%m/%d %H:%M:%S")
            qty = ev.get("sold_qty") or 0
            entry = ev.get("entry") or 0
            invest = float(qty) * float(entry)
            net = ev.get("net_pnl_krw_est") or 0
            pnl_pct = (ev.get("pnl_pct") or 0) * 100
            print(
                f"  [{ts_str}] {ev.get('market','?'):10} "
                f"entry={entry} qty={qty:.2f} 투자≈{invest:,.0f}원 "
                f"net={net:+,.0f}원 ({pnl_pct:+.2f}%)"
            )
        excl_sum = sum(ev.get("net_pnl_krw_est", 0) for ev in excluded)
        print(f"  제외 합산 손익: {excl_sum:+,.0f}원")

    if not filtered:
        print("\n[집계 대상 거래 없음]")
        return

    # 날짜별 집계
    daily: dict[str, list[dict]] = defaultdict(list)
    for ev in filtered:
        date_str = ts_to_kst(float(ev["ts"])).strftime("%Y-%m-%d")
        daily[date_str].append(ev)

    print(f"\n{'='*60}")
    print("날짜별 집계 (entry_trigger=unknown 제외)")
    print(f"{'='*60}")
    print(f"{'날짜':<12} {'건수':>4} {'승':>4} {'패':>4} {'승률':>7} {'총손익':>14} {'평균수익':>10} {'평균손실':>10}")
    print(f"{'-'*80}")

    total_wins = 0
    total_losses = 0
    total_net = 0.0
    total_count = 0

    for date_str in sorted(daily.keys()):
        day_evs = daily[date_str]
        wins = [ev for ev in day_evs if (ev.get("pnl_pct") or 0) > 0]
        losses = [ev for ev in day_evs if (ev.get("pnl_pct") or 0) <= 0]
        day_net = sum(ev.get("net_pnl_krw_est", 0) for ev in day_evs)
        win_rate = len(wins) / len(day_evs) * 100 if day_evs else 0
        avg_win = (
            sum(ev.get("net_pnl_krw_est", 0) for ev in wins) / len(wins)
            if wins else 0
        )
        avg_loss = (
            sum(ev.get("net_pnl_krw_est", 0) for ev in losses) / len(losses)
            if losses else 0
        )
        print(
            f"{date_str:<12} {len(day_evs):>4} {len(wins):>4} {len(losses):>4} "
            f"{win_rate:>6.1f}% {day_net:>+14,.0f}원 {avg_win:>+10,.0f}원 {avg_loss:>+10,.0f}원"
        )
        total_wins += len(wins)
        total_losses += len(losses)
        total_net += day_net
        total_count += len(day_evs)

    overall_win_rate = total_wins / total_count * 100 if total_count else 0
    total_avg_win = (
        sum(ev.get("net_pnl_krw_est", 0) for ev in filtered if (ev.get("pnl_pct") or 0) > 0)
        / total_wins if total_wins else 0
    )
    total_avg_loss = (
        sum(ev.get("net_pnl_krw_est", 0) for ev in filtered if (ev.get("pnl_pct") or 0) <= 0)
        / total_losses if total_losses else 0
    )

    print(f"{'─'*80}")
    print(
        f"{'전체합계':<12} {total_count:>4} {total_wins:>4} {total_losses:>4} "
        f"{overall_win_rate:>6.1f}% {total_net:>+14,.0f}원 {total_avg_win:>+10,.0f}원 {total_avg_loss:>+10,.0f}원"
    )

    # 상세 거래 목록
    print(f"\n{'='*60}")
    print("거래 상세 (에이전트 거래만)")
    print(f"{'='*60}")
    print(f"{'시각':<17} {'종목':<10} {'trigger':<10} {'진입가':>8} {'청산가':>8} {'수익률':>8} {'실손익':>10} {'사유'}")
    print(f"{'-'*90}")
    for ev in sorted(filtered, key=lambda e: float(e["ts"])):
        ts_str = ts_to_kst(float(ev["ts"])).strftime("%m/%d %H:%M:%S")
        pnl_pct = (ev.get("pnl_pct") or 0) * 100
        net = ev.get("net_pnl_krw_est") or 0
        trigger = ev.get("entry_trigger", "?")[:9]
        reason = ev.get("reason", "?")[:10]
        entry = ev.get("entry") or 0
        price = ev.get("price") or 0
        print(
            f"{ts_str:<17} {ev.get('market','?'):<10} {trigger:<10} "
            f"{entry:>8.3f} {price:>8.3f} {pnl_pct:>+7.2f}% {net:>+10,.0f}원 {reason}"
        )

    # 이상 케이스 경고
    anomalies = [ev for ev in filtered if abs(ev.get("pnl_pct") or 0) > ANOMALY_THRESHOLD]
    if anomalies:
        print(f"\n{'='*60}")
        print(f"[경고] 이상 케이스 (|손익| > {ANOMALY_THRESHOLD*100:.0f}%) — {len(anomalies)}건")
        print(f"{'='*60}")
        for ev in anomalies:
            ts_str = ts_to_kst(float(ev["ts"])).strftime("%m/%d %H:%M:%S")
            pnl_pct = (ev.get("pnl_pct") or 0) * 100
            net = ev.get("net_pnl_krw_est") or 0
            qty = ev.get("sold_qty") or 0
            entry = ev.get("entry") or 0
            invest = float(qty) * float(entry)
            print(
                f"  [{ts_str}] {ev.get('market','?'):10} "
                f"trigger={ev.get('entry_trigger','?')} "
                f"entry={entry} price={ev.get('price')} "
                f"qty={qty:.2f} 투자≈{invest:,.0f}원 "
                f"pnl={pnl_pct:+.2f}% net={net:+,.0f}원 reason={ev.get('reason','?')}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="실거래 P&L 집계 (에이전트 거래만)")
    parser.add_argument(
        "--log", type=str, default=None,
        help="monitor_events.jsonl 경로 (기본: 자동 탐색)"
    )
    parser.add_argument(
        "--include-unknown", action="store_true",
        help="unknown trigger 포지션도 포함 (디버그용)"
    )
    parser.add_argument(
        "--from-date", type=str, default=None,
        help="집계 시작일 (YYYY-MM-DD, KST)"
    )
    parser.add_argument(
        "--to-date", type=str, default=None,
        help="집계 종료일 (YYYY-MM-DD, KST)"
    )
    args = parser.parse_args()

    # 로그 파일 경로 결정
    if args.log:
        log_path = args.log
    elif ALT_LOG_PATH.exists():
        log_path = str(ALT_LOG_PATH)
    elif DEFAULT_LOG_PATH.exists():
        log_path = str(DEFAULT_LOG_PATH)
    else:
        print(f"[오류] monitor_events.jsonl을 찾을 수 없습니다.")
        print(f"  탐색 경로: {DEFAULT_LOG_PATH}, {ALT_LOG_PATH}")
        sys.exit(1)

    print(f"[로그 경로] {log_path}")
    events = load_sell_events(log_path)
    print(f"[전체 sell_sent] {len(events)}건")

    # 날짜 필터
    if args.from_date or args.to_date:
        tz = datetime.timezone(datetime.timedelta(hours=9))
        from_ts = (
            datetime.datetime.strptime(args.from_date, "%Y-%m-%d")
            .replace(tzinfo=tz).timestamp()
            if args.from_date else 0.0
        )
        to_ts = (
            (datetime.datetime.strptime(args.to_date, "%Y-%m-%d")
             .replace(tzinfo=tz) + datetime.timedelta(days=1)).timestamp()
            if args.to_date else float("inf")
        )
        events = [ev for ev in events if from_ts <= float(ev["ts"]) <= to_ts]
        print(f"[날짜 필터 적용 후] {len(events)}건")

    summarize(events, include_unknown=args.include_unknown)


if __name__ == "__main__":
    main()
