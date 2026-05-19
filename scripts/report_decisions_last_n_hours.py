#!/usr/bin/env python3
"""
decisions*.jsonl 최근 N시간 집계: 스킵 사유 비율 + 마켓별 분포.

대용량 파일은 파일 후미부터 역순 스캔하여 24시간 경계에 도달하면 중단한다.

사용법:
  python scripts/report_decisions_last_n_hours.py
  python scripts/report_decisions_last_n_hours.py --hours 48 --log-dir /path/to/logs
  python scripts/report_decisions_last_n_hours.py --csv-out /tmp/skip_by_market.csv
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_LOG_DIR = ROOT_DIR / "upbit_agent_v6" / "logs"
KST = timezone(timedelta(hours=9))


def _iter_jsonl_reversed(filepath: str, chunk_size: int = 65536):
    with open(filepath, "rb") as f:
        f.seek(0, 2)
        remaining = f.tell()
        buf = b""
        while remaining > 0:
            read_size = min(chunk_size, remaining)
            remaining -= read_size
            f.seek(remaining)
            data = f.read(read_size)
            buf = data + buf
            lines = buf.split(b"\n")
            buf = lines[0]
            for line in reversed(lines[1:]):
                stripped = line.strip()
                if stripped:
                    yield stripped.decode("utf-8", errors="replace")
        if buf.strip():
            yield buf.strip().decode("utf-8", errors="replace")


def _sorted_decisions_files(log_dir: Path) -> list[str]:
    files: list[tuple[float, str]] = []
    for fp in glob.glob(str(log_dir / "decisions*.jsonl")):
        try:
            files.append((os.path.getmtime(fp), fp))
        except OSError:
            pass
    files.sort(key=lambda x: x[0], reverse=True)
    return [fp for _, fp in files]


def _ts(ev: dict) -> float | None:
    ts = ev.get("ts")
    if ts is None:
        return None
    try:
        return float(ts)
    except (TypeError, ValueError):
        return None


def peek_newest_ts_in_dir(log_dir: Path) -> float | None:
    """가장 mtime이 최신인 decisions 파일에서 맨 끝 줄의 ts (로그 신선도 진단용)."""
    files = _sorted_decisions_files(log_dir)
    if not files:
        return None
    for raw in _iter_jsonl_reversed(files[0]):
        try:
            ev = json.loads(raw)
            t = _ts(ev)
            if t is not None:
                return t
        except json.JSONDecodeError:
            continue
    return None


def collect_window(
    log_dir: Path,
    cutoff_ts: float,
) -> tuple[list[dict], float | None, float | None]:
    """cutoff_ts 이상 ts만 수집. (events, oldest_ts, newest_ts)"""
    events: list[dict] = []
    oldest: float | None = None
    newest: float | None = None
    for filepath in _sorted_decisions_files(log_dir):
        try:
            for raw in _iter_jsonl_reversed(filepath):
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                t = _ts(ev)
                if t is None:
                    continue
                if t < cutoff_ts:
                    break
                events.append(ev)
                oldest = t if oldest is None else min(oldest, t)
                newest = t if newest is None else max(newest, t)
        except OSError as e:
            print(f"[warn] skip file {filepath}: {e}", file=sys.stderr)
    return events, oldest, newest


def main() -> int:
    ap = argparse.ArgumentParser(description="decisions.jsonl 최근 N시간 사유·마켓 집계")
    ap.add_argument("--hours", type=float, default=24.0, help="집계 윈도우 (시간, 기본 24)")
    ap.add_argument(
        "--log-dir",
        type=Path,
        default=DEFAULT_LOG_DIR,
        help=f"decisions*.jsonl 디렉터리 (기본: {DEFAULT_LOG_DIR})",
    )
    ap.add_argument("--top-reasons", type=int, default=30, help="사유 상위 N개 출력")
    ap.add_argument("--top-markets", type=int, default=40, help="마켓 표 상위 N개 (이벤트 수 기준)")
    ap.add_argument(
        "--per-market-reasons",
        type=int,
        default=5,
        help="마켓별 스킵 사유 상위 N개",
    )
    ap.add_argument(
        "--csv-out",
        type=Path,
        default=None,
        help="마켓별 요약 CSV 저장 경로 (선택)",
    )
    ap.add_argument(
        "--by-profile",
        action="store_true",
        help="coin_profile/rank_band/atr_band/price_band 필드별 그룹 집계 추가",
    )
    args = ap.parse_args()

    now = time.time()
    cutoff = now - float(args.hours) * 3600.0

    if not args.log_dir.is_dir():
        print(f"[error] log-dir not found: {args.log_dir}", file=sys.stderr)
        return 1

    files = _sorted_decisions_files(args.log_dir)
    if not files:
        print(f"[error] no decisions*.jsonl under {args.log_dir}", file=sys.stderr)
        return 1

    def fmt_ts(t: float | None) -> str:
        if t is None:
            return "-"
        dt = datetime.fromtimestamp(t, tz=KST)
        return dt.strftime("%Y-%m-%d %H:%M:%S KST")

    events, oldest, newest = collect_window(args.log_dir, cutoff)
    total = len(events)
    if total == 0:
        print(f"최근 {args.hours}시간 내 decisions 이벤트 없음 (dir={args.log_dir})")
        print(f"스캔한 파일: {len(files)}개")
        newest_in_log = peek_newest_ts_in_dir(args.log_dir)
        if newest_in_log is not None:
            age_h = (now - newest_in_log) / 3600.0
            print(
                f"로그 내 가장 최근 이벤트 ts: {newest_in_log:.3f} "
                f"({fmt_ts(newest_in_log)})  —  약 {age_h:.1f}시간 전"
            )
            print(
                "→ 에이전트가 꺼져 있거나 로그가 다른 경로(예: 외장하드 심링크)에만 쓰이는 경우 "
                f"`--hours`를 늘리거나 `--log-dir`을 실제 기록 경로로 지정하세요."
            )
        else:
            print("로그 파일이 비어 있거나 ts 필드를 찾을 수 없습니다.")
        return 0

    status_ctr = Counter()
    skip_reasons = Counter()
    market_total = Counter()
    market_skip = Counter()
    market_success = Counter()
    market_fail = Counter()
    market_skip_reasons: dict[str, Counter] = defaultdict(Counter)
    # [2026-04-17] Coin Profile 관측용 그룹별 집계
    profile_status: dict[str, Counter] = defaultdict(Counter)
    profile_skip_reasons: dict[str, Counter] = defaultdict(Counter)
    rank_band_status: dict[str, Counter] = defaultdict(Counter)
    atr_band_status: dict[str, Counter] = defaultdict(Counter)
    price_band_status: dict[str, Counter] = defaultdict(Counter)

    for ev in events:
        st = ev.get("status") or ""
        status_ctr[st] += 1
        m = ev.get("market") or "(no_market)"
        market_total[m] += 1
        if st == "skip":
            r = ev.get("reason") or "(no_reason)"
            skip_reasons[r] += 1
            market_skip[m] += 1
            market_skip_reasons[m][r] += 1
        elif st == "success":
            market_success[m] += 1
        elif st == "fail":
            market_fail[m] += 1
        if args.by_profile:
            cp = ev.get("coin_profile") or "(unprofiled)"
            profile_status[cp][st] += 1
            if st == "skip":
                profile_skip_reasons[cp][ev.get("reason") or "(no_reason)"] += 1
            rb = ev.get("rank_band") or "(unknown)"
            ab = ev.get("atr_band") or "(unknown)"
            pb = ev.get("price_band") or "(unknown)"
            rank_band_status[rb][st] += 1
            atr_band_status[ab][st] += 1
            price_band_status[pb][st] += 1

    skip_total = status_ctr.get("skip", 0)
    success_total = status_ctr.get("success", 0)
    fail_total = status_ctr.get("fail", 0)

    print("=" * 72)
    print("decisions.jsonl — 최근 N시간 집계")
    print("=" * 72)
    print(f"log_dir       : {args.log_dir}")
    print(f"files found   : {len(files)}")
    print(f"window        : 최근 {args.hours}h (now 기준)")
    print(f"ts range      : {fmt_ts(oldest)} ~ {fmt_ts(newest)}")
    print(f"events total  : {total}")
    print()
    print("--- status 요약 ---")
    for k, v in status_ctr.most_common():
        pct = 100.0 * v / total
        print(f"  {k:16s}  {v:8d}  ({pct:5.1f}%)")
    print()

    print(f"--- skip 사유별 (skip 총 {skip_total}건, 전체 대비 비율) ---")
    for r, c in skip_reasons.most_common(args.top_reasons):
        p_skip = 100.0 * c / skip_total if skip_total else 0.0
        p_all = 100.0 * c / total
        print(f"  {c:8d}  {p_skip:5.1f}% of skips  |  {p_all:5.1f}% of all  |  {r}")
    if len(skip_reasons) > args.top_reasons:
        rest = sum(c for _, c in skip_reasons.most_common()[args.top_reasons :])
        print(f"  ... 외 {len(skip_reasons) - args.top_reasons}종 사유, 소계 {rest}건")
    print()

    # 마켓별: 이벤트 많은 순
    print(f"--- 마켓별 (이벤트 상위 {args.top_markets}, 스킵 사유 상위 {args.per_market_reasons}) ---")
    print(
        f"{'market':<16}  {'evts':>7}  {'skip':>7}  {'ok':>5}  {'fail':>5}  "
        f"{'skip%':>6}  top skip reasons"
    )
    print("-" * 72)
    for m, n in market_total.most_common(args.top_markets):
        sk = market_skip.get(m, 0)
        okc = market_success.get(m, 0)
        fl = market_fail.get(m, 0)
        sp_pct = 100.0 * sk / n if n else 0.0
        top_r = market_skip_reasons[m].most_common(args.per_market_reasons)
        top_s = ", ".join(f"{rr}({cc})" for rr, cc in top_r) if top_r else "-"
        print(f"{m:<16}  {n:7d}  {sk:7d}  {okc:5d}  {fl:5d}  {sp_pct:5.1f}%  {top_s}")

    remaining_markets = len(market_total) - min(len(market_total), args.top_markets)
    if remaining_markets > 0:
        rest_ev = sum(n for m, n in market_total.most_common()[args.top_markets :])
        print(f"... 외 마켓 {remaining_markets}개, 이벤트 소계 {rest_ev}건")

    if args.by_profile:
        print()
        print("=" * 72)
        print("Coin Profile 관측 요약 (--by-profile)")
        print("=" * 72)
        print()
        print("--- coin_profile 별 status ---")
        print(f"{'profile':<20}  {'skip':>8}  {'ok':>5}  {'fail':>5}  {'total':>8}  top skip reasons")
        print("-" * 72)
        profile_totals = {cp: sum(c.values()) for cp, c in profile_status.items()}
        for cp in sorted(profile_totals, key=lambda x: -profile_totals[x]):
            sc = profile_status[cp]
            sk = sc.get("skip", 0)
            ok_c = sc.get("success", 0)
            fl = sc.get("fail", 0)
            tot = profile_totals[cp]
            top = profile_skip_reasons[cp].most_common(3)
            top_s = ", ".join(f"{rr}({cc})" for rr, cc in top) if top else "-"
            print(f"{cp:<20}  {sk:8d}  {ok_c:5d}  {fl:5d}  {tot:8d}  {top_s}")
        print()
        for name, table in (
            ("rank_band", rank_band_status),
            ("atr_band", atr_band_status),
            ("price_band", price_band_status),
        ):
            print(f"--- {name} 별 status ---")
            print(f"{'band':<12}  {'skip':>8}  {'ok':>5}  {'fail':>5}  {'total':>8}")
            print("-" * 44)
            band_totals = {b: sum(c.values()) for b, c in table.items()}
            for b in sorted(band_totals, key=lambda x: -band_totals[x]):
                sc = table[b]
                print(
                    f"{b:<12}  {sc.get('skip', 0):8d}  {sc.get('success', 0):5d}  "
                    f"{sc.get('fail', 0):5d}  {band_totals[b]:8d}"
                )
            print()

    if args.csv_out:
        args.csv_out.parent.mkdir(parents=True, exist_ok=True)
        with open(args.csv_out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "market",
                    "events",
                    "skip",
                    "success",
                    "fail",
                    "skip_pct",
                    "top1_reason",
                    "top1_count",
                    "top2_reason",
                    "top2_count",
                    "top3_reason",
                    "top3_count",
                ]
            )
            for m, n in market_total.most_common():
                sk = market_skip.get(m, 0)
                okc = market_success.get(m, 0)
                fl = market_fail.get(m, 0)
                sp_pct = round(100.0 * sk / n, 2) if n else 0.0
                top3 = market_skip_reasons[m].most_common(3)
                row = [m, n, sk, okc, fl, sp_pct]
                for i in range(3):
                    if i < len(top3):
                        row.extend([top3[i][0], top3[i][1]])
                    else:
                        row.extend(["", ""])
                w.writerow(row)
        print()
        print(f"CSV 저장: {args.csv_out}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
