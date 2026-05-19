#!/usr/bin/env python3
"""
실거래 라벨링 파이프라인 (label_trades.py)
- monitor_events.jsonl (sell_sent)에서 청산 이벤트를 읽는다.
- trades.jsonl (entry 이벤트)와 시간·종목 기준으로 매칭한다.
- 매칭된 진입 특징 + 청산 결과를 하나의 CSV 라벨 파일로 출력한다.
- 출력 CSV는 train_entry_model.py에 --dataset 또는 --extra-dataset 으로 직접 사용 가능.

label_win:  pnl_pct > 0 이면 1, 아니면 0
held_sec:   청산까지 보유 시간(초)
label_net_pnl_krw: 실손익(원, 추정치)
"""
import json
import csv
import datetime
import argparse
import sys
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parents[1]

DEFAULT_TRADES_LOG = ROOT_DIR / "upbit_agent_v6" / "logs" / "trades.jsonl"
ALT_TRADES_LOG = Path("/Volumes/One Touch/upbit_agent_logs/trades.jsonl")
DEFAULT_MONITOR_LOG = ROOT_DIR / "Monitoring_agent" / "logs" / "monitor_events.jsonl"
ALT_MONITOR_LOG = Path("/Volumes/One Touch/upbit_agent_logs/monitor_events.jsonl")

# 진입~청산 매칭 최대 허용 시간 (초)
MAX_MATCH_WINDOW_SEC = 7200.0  # 2시간


def _find_log(default: Path, alt: Path, override: Optional[str]) -> str:
    if override:
        return override
    if alt.exists():
        return str(alt)
    if default.exists():
        return str(default)
    raise FileNotFoundError(f"로그 파일을 찾을 수 없습니다: {default} / {alt}")


def load_trades(path: str) -> list[dict]:
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                rows.append(ev)
            except json.JSONDecodeError:
                continue
    return rows


def load_sell_events(path: str) -> list[dict]:
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                if ev.get("status") == "sell_sent":
                    rows.append(ev)
            except json.JSONDecodeError:
                continue
    return rows


def match_entries_exits(
    trades: list[dict],
    sells: list[dict],
    max_window_sec: float = MAX_MATCH_WINDOW_SEC,
) -> list[dict]:
    """
    trades (entry 이벤트)와 sells (청산 이벤트)를 매칭.
    같은 market, sell.ts >= trade.ts, ts 차이 ≤ max_window_sec 인 것 중 가장 가까운 청산 선택.
    """
    # 종목별 진입 이벤트 index
    entry_by_market: dict[str, list[dict]] = {}
    for ev in trades:
        m = ev.get("market", "")
        if m:
            entry_by_market.setdefault(m, []).append(ev)

    # 각 종목 내에서 ts 오름차순 정렬
    for m in entry_by_market:
        entry_by_market[m].sort(key=lambda x: float(x["ts"]))

    used_entry_ids: set[int] = set()
    matched: list[dict] = []

    for sell in sorted(sells, key=lambda x: float(x["ts"])):
        market = sell.get("market", "")
        entry_trigger = sell.get("entry_trigger", "unknown")
        if entry_trigger == "unknown":
            continue  # 에이전트 미매수 포지션 제외

        sell_ts = float(sell["ts"])
        candidates = entry_by_market.get(market, [])
        best_entry = None
        best_id = None
        for i, entry in enumerate(candidates):
            if id(entry) in used_entry_ids:
                continue
            entry_ts = float(entry["ts"])
            if entry_ts > sell_ts:
                break
            if (sell_ts - entry_ts) <= max_window_sec:
                if best_entry is None or entry_ts > float(best_entry["ts"]):
                    best_entry = entry
                    best_id = id(entry)

        if best_entry is None:
            # 매칭 실패: sell만으로 최소한의 행을 생성
            row = _build_row(sell, None)
            matched.append(row)
            continue

        used_entry_ids.add(best_id)
        row = _build_row(sell, best_entry)
        matched.append(row)

    return matched


def _build_row(sell: dict, entry: Optional[dict]) -> dict:
    """진입 특징 + 청산 결과를 합쳐 하나의 라벨 행을 구성."""
    pnl_pct = float(sell.get("pnl_pct") or 0.0)
    net_pnl = float(sell.get("net_pnl_krw_est") or 0.0)
    sell_ts = float(sell["ts"])
    entry_ts = float(entry["ts"]) if entry else sell_ts
    held_sec = max(0.0, sell_ts - entry_ts)

    # held_sec=0 은 데이터 오염 가능성이 있으므로 최소 1초로 보정
    if held_sec < 1.0 and entry is not None:
        held_sec = 1.0

    kst_tz = datetime.timezone(datetime.timedelta(hours=9))
    entry_dt = datetime.datetime.fromtimestamp(entry_ts, tz=kst_tz)

    row: dict = {
        "ts": entry_ts,
        "ts_kst": entry_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "market": sell.get("market", ""),
        "entry_trigger": sell.get("entry_trigger", "unknown"),
        "exit_reason": sell.get("reason", ""),
        # 진입 특징 (trades.jsonl에서)
        "rvi": entry.get("rvi", "") if entry else "",
        "pa": entry.get("pa", "") if entry else "",
        "obp": entry.get("obp", "") if entry else "",
        "best_share": entry.get("best_share", "") if entry else "",
        "spread_pct": entry.get("spread_pct", "") if entry else "",
        "pct_change_60s": entry.get("pct_change_60s", entry.get("pct_change_60s", "")) if entry else "",
        "trade_imbalance": entry.get("trade_imbalance", entry.get("trade_imbalance_raw", "")) if entry else "",
        "trade_imbalance_raw": entry.get("trade_imbalance_raw", "") if entry else "",
        "pullback_ratio": entry.get("pullback_ratio", "") if entry else "",
        "chase_pct": entry.get("chase_pct", "") if entry else "",
        "confirm_rvi_required": entry.get("confirm_rvi_required", "") if entry else "",
        "entry_hour_kst": entry_dt.hour,
        "zone": entry.get("zone", "NONE") if entry else "NONE",
        "scenario_id": entry.get("scenario_id", "S0_BASE") if entry else "S0_BASE",
        "input_state": entry.get("input_state", "unknown") if entry else "unknown",
        "near_spike_age_sec": entry.get("near_spike_age_sec", "") if entry else "",
        "intra_rvi": entry.get("intra_rvi", "") if entry else "",
        "rvi_ladder_stage": entry.get("rvi_ladder_stage", "") if entry else "",
        # 청산 결과 (라벨)
        "label_win": 1 if pnl_pct > 0 else 0,
        "label_net_pnl_krw": round(net_pnl, 2),
        "pnl_pct": round(pnl_pct, 6),
        "held_sec": round(held_sec, 1),
        # 부가 정보
        "entry_price": entry.get("price", "") if entry else "",
        "exit_price": sell.get("price", ""),
        "sell_ts": sell_ts,
    }
    return row


FIELDNAMES = [
    "ts", "ts_kst", "market", "entry_trigger", "exit_reason",
    "rvi", "pa", "obp", "best_share", "spread_pct",
    "pct_change_60s", "trade_imbalance", "trade_imbalance_raw",
    "pullback_ratio", "chase_pct", "confirm_rvi_required",
    "entry_hour_kst", "zone", "scenario_id", "input_state",
    "near_spike_age_sec", "intra_rvi", "rvi_ladder_stage",
    "label_win", "label_net_pnl_krw", "pnl_pct", "held_sec",
    "entry_price", "exit_price", "sell_ts",
]


def main() -> None:
    parser = argparse.ArgumentParser(description="실거래 진입/청산 매칭 라벨링 파이프라인")
    parser.add_argument("--trades-log", type=str, default=None, help="trades.jsonl 경로")
    parser.add_argument("--monitor-log", type=str, default=None, help="monitor_events.jsonl 경로")
    parser.add_argument(
        "--out",
        type=str,
        default=str(ROOT_DIR / "upbit_agent_v6" / "logs" / "ml_entry_labeled.csv"),
        help="출력 CSV 경로",
    )
    parser.add_argument(
        "--append", action="store_true",
        help="기존 CSV에 이어 쓰기 (기본: 덮어쓰기)",
    )
    parser.add_argument(
        "--from-date", type=str, default=None, help="필터 시작일 YYYY-MM-DD (KST)"
    )
    parser.add_argument(
        "--to-date", type=str, default=None, help="필터 종료일 YYYY-MM-DD (KST)"
    )
    args = parser.parse_args()

    # 로그 경로 결정
    try:
        trades_path = _find_log(DEFAULT_TRADES_LOG, ALT_TRADES_LOG, args.trades_log)
        monitor_path = _find_log(DEFAULT_MONITOR_LOG, ALT_MONITOR_LOG, args.monitor_log)
    except FileNotFoundError as e:
        print(f"[오류] {e}")
        sys.exit(1)

    print(f"[trades 경로] {trades_path}")
    print(f"[monitor 경로] {monitor_path}")

    trades = load_trades(trades_path)
    sells = load_sell_events(monitor_path)
    print(f"[진입 이벤트] {len(trades)}건 | [청산 이벤트] {len(sells)}건")

    # 날짜 필터 (sell 기준)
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
        sells = [s for s in sells if from_ts <= float(s["ts"]) <= to_ts]
        print(f"[날짜 필터 후 청산] {len(sells)}건")

    matched = match_entries_exits(trades, sells)
    wins = sum(1 for r in matched if r["label_win"] == 1)
    losses = len(matched) - wins
    print(f"[매칭 결과] {len(matched)}건 (승: {wins}, 패: {losses})")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    mode = "a" if args.append and out_path.exists() else "w"
    write_header = (mode == "w") or not out_path.exists()

    with open(out_path, mode, newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        for row in matched:
            writer.writerow(row)

    print(f"[저장 완료] {out_path} ({len(matched)}행 {'추가' if mode=='a' else '신규'})")


if __name__ == "__main__":
    main()
