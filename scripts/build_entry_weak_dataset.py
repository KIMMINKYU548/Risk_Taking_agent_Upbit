from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any


UPBIT_API_BASE = "https://api.upbit.com"


def _http_get_json(
    url: str,
    params: dict[str, Any] | None = None,
    max_retries: int = 6,
    backoff_sec: float = 0.5,
) -> Any:
    if params:
        query = urllib.parse.urlencode(params)
        url = f"{url}?{query}"
    req = urllib.request.Request(url, method="GET")
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=12.0) as resp:  # nosec B310
                body = resp.read().decode("utf-8")
            return json.loads(body)
        except urllib.error.HTTPError as err:
            attempt += 1
            if attempt > max_retries:
                raise
            if err.code in (429, 500, 502, 503, 504):
                sleep_s = backoff_sec * (2 ** (attempt - 1))
                time.sleep(min(20.0, sleep_s))
                continue
            raise


def _to_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _pct(a: float, b: float) -> float | None:
    if b == 0:
        return None
    return (a - b) / b


def _future_mdd(cur_price: float, future_prices: list[float]) -> float | None:
    if not future_prices or cur_price <= 0:
        return None
    low = min(future_prices)
    return (low / cur_price) - 1.0


def _infer_entry_trigger(raw_trigger: Any, reason: Any, default_trigger: str) -> str:
    trig = str(raw_trigger or "").strip().lower()
    if trig in {"pullback", "breakout"}:
        return trig
    reason_s = str(reason or "").lower()
    if reason_s.startswith("pullback_") or "pullback" in reason_s:
        return "pullback"
    if reason_s.startswith("breakout_") or "breakout" in reason_s:
        return "breakout"
    # default fallback for missing trigger in weak sources.
    d = str(default_trigger or "unknown").strip().lower()
    if d in {"pullback", "breakout"}:
        return d
    return "unknown"


def _fetch_top_krw_markets(
    max_markets: int,
    min_24h_value_krw: float,
    max_retries: int,
    backoff_sec: float,
) -> list[str]:
    market_rows = _http_get_json(
        f"{UPBIT_API_BASE}/v1/market/all",
        {"isDetails": "false"},
        max_retries=max_retries,
        backoff_sec=backoff_sec,
    )
    markets = [str(r.get("market")) for r in market_rows if str(r.get("market", "")).startswith("KRW-")]
    out: list[str] = []
    batch_size = 80
    for i in range(0, len(markets), batch_size):
        batch = markets[i : i + batch_size]
        if not batch:
            continue
        tk = _http_get_json(
            f"{UPBIT_API_BASE}/v1/ticker",
            {"markets": ",".join(batch)},
            max_retries=max_retries,
            backoff_sec=backoff_sec,
        )
        for row in tk:
            m = str(row.get("market") or "")
            acc_val = _to_float(row.get("acc_trade_price_24h")) or 0.0
            if m.startswith("KRW-") and acc_val >= min_24h_value_krw:
                out.append((m, acc_val))  # type: ignore[arg-type]
        time.sleep(0.05)
    out_sorted = sorted(out, key=lambda x: x[1], reverse=True)  # type: ignore[index]
    return [m for m, _ in out_sorted[: max_markets if max_markets > 0 else len(out_sorted)]]


def _fetch_candles_1m(
    market: str,
    total_count: int,
    pause_sec: float,
    max_retries: int,
    backoff_sec: float,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    to_param: str | None = None
    while len(out) < total_count:
        want = min(200, total_count - len(out))
        params: dict[str, Any] = {"market": market, "count": want}
        if to_param:
            params["to"] = to_param
        chunk = _http_get_json(
            f"{UPBIT_API_BASE}/v1/candles/minutes/1",
            params=params,
            max_retries=max_retries,
            backoff_sec=backoff_sec,
        )
        if not chunk:
            break
        out.extend(chunk)
        oldest_utc = chunk[-1].get("candle_date_time_utc")
        if not oldest_utc:
            break
        to_param = str(oldest_utc)
        time.sleep(max(0.0, pause_sec))

    dedup: dict[int, dict[str, Any]] = {}
    for row in out:
        ts = _to_float(row.get("timestamp"))
        if ts is not None:
            dedup[int(ts)] = row
    return [dedup[k] for k in sorted(dedup.keys())]


def main() -> None:
    parser = argparse.ArgumentParser(description="Build weak-labeled entry dataset from API candles + decisions")
    parser.add_argument("--hours", type=float, default=72.0, help="대상 의사결정 로그 최근 시간")
    parser.add_argument("--max-markets", type=int, default=100, help="24h 거래대금 상위 KRW 종목 수")
    parser.add_argument(
        "--min-24h-value-krw",
        type=float,
        default=3_000_000_000.0,
        help="최소 24h 거래대금(KRW)",
    )
    parser.add_argument("--minutes-per-market", type=int, default=4320, help="종목별 1m 캔들 수집 개수")
    parser.add_argument("--pause-sec", type=float, default=0.07)
    parser.add_argument("--max-retries", type=int, default=8)
    parser.add_argument("--backoff-sec", type=float, default=0.6)
    parser.add_argument("--label-ret-60m", type=float, default=0.012)
    parser.add_argument("--label-max-dd-60m", type=float, default=0.015)
    parser.add_argument(
        "--weak-sources",
        type=str,
        default="decision_skip,spike",
        help="약지도 후보 소스 CSV(decision_skip,spike)",
    )
    parser.add_argument(
        "--default-unknown-trigger",
        type=str,
        default="pullback",
        choices=["unknown", "pullback", "breakout"],
        help="trigger 추론 실패 시 기본 trigger",
    )
    parser.add_argument(
        "--max-candidates-per-market",
        type=int,
        default=1500,
        help="마켓별 학습 후보 최대 개수(0=무제한)",
    )
    parser.add_argument(
        "--candidate-min-gap-sec",
        type=float,
        default=20.0,
        help="동일 마켓 후보 최소 시간 간격(초)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
    )
    parser.add_argument(
        "--decisions",
        type=Path,
        default=Path("upbit_agent_v6/logs/decisions.jsonl"),
    )
    parser.add_argument(
        "--spikes",
        type=Path,
        default=Path("upbit_agent_v6/logs/spikes.jsonl"),
    )
    parser.add_argument(
        "--out-csv",
        type=Path,
        default=Path("upbit_agent_v6/logs/ml_entry_weak_dataset.csv"),
    )
    args = parser.parse_args()
    weak_sources = {
        s.strip().lower()
        for s in str(args.weak_sources).split(",")
        if s.strip()
    }

    now_ts = time.time()
    min_ts = now_ts - args.hours * 3600.0
    target_markets = set(
        _fetch_top_krw_markets(
            max_markets=max(1, args.max_markets),
            min_24h_value_krw=max(0.0, args.min_24h_value_krw),
            max_retries=args.max_retries,
            backoff_sec=args.backoff_sec,
        )
    )
    print(f"target_markets={len(target_markets)}")

    decisions = _read_jsonl(args.decisions)
    spikes = _read_jsonl(args.spikes)
    decisions = [r for r in decisions if (_to_float(r.get("ts")) or 0.0) >= min_ts]
    spikes = [r for r in spikes if (_to_float(r.get("ts")) or 0.0) >= min_ts]

    candidates_by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "decision_skip" in weak_sources:
        for row in decisions:
            market = str(row.get("market") or "")
            ts = _to_float(row.get("ts"))
            if not market or ts is None:
                continue
            if market not in target_markets:
                continue
            if row.get("status") != "skip":
                continue
            reason = str(row.get("reason") or "")
            inferred_trigger = _infer_entry_trigger(
                row.get("entry_trigger"),
                reason,
                args.default_unknown_trigger,
            )
            if reason in {"position_exists", "max_open_positions", "loss_cooldown"}:
                continue
            candidates_by_market[market].append(
                {
                    "ts": ts,
                    "market": market,
                    "entry_trigger": inferred_trigger,
                    "source": "decision_skip",
                    "reason": reason,
                    "rvi": _to_float(row.get("rvi")),
                    "pa": _to_float(row.get("pa")),
                    "obp": _to_float(row.get("obp")),
                    "best_share": _to_float(row.get("best_share")),
                    "spread_pct": _to_float(row.get("spread_pct")),
                    "trade_imbalance": _to_float(row.get("trade_imbalance")),
                    "trade_imbalance_raw": _to_float(row.get("trade_imbalance_raw")),
                    "pct_change_60s": _to_float(row.get("pct_change_60s")),
                    "chase_pct": _to_float(row.get("chase_pct")),
                    "zone": str(row.get("zone") or "NONE"),
                    "input_state": str(row.get("input_state") or "unknown"),
                }
            )

    # spike 로그에서 모델 입력과 유사한 피처를 추가 확보
    if "spike" in weak_sources:
        for row in spikes:
            market = str(row.get("market") or "")
            ts = _to_float(row.get("ts"))
            if not market or ts is None:
                continue
            if market not in target_markets:
                continue
            reason = str(row.get("reason") or "spike")
            inferred_trigger = _infer_entry_trigger(
                row.get("entry_trigger"),
                reason,
                args.default_unknown_trigger,
            )
            candidates_by_market[market].append(
                {
                    "ts": ts,
                    "market": market,
                    "entry_trigger": inferred_trigger,
                    "source": "spike",
                    "reason": reason,
                    "rvi": _to_float(row.get("rvi")),
                    "pa": _to_float(row.get("pa")),
                    "obp": _to_float(row.get("obp")),
                    "best_share": _to_float(row.get("best_share")),
                    "spread_pct": _to_float(row.get("spread_pct")),
                    "trade_imbalance": _to_float(row.get("trade_imbalance")),
                    "trade_imbalance_raw": _to_float(row.get("trade_imbalance_raw")),
                    "pct_change_60s": _to_float(row.get("pct_change_60s")),
                    "chase_pct": _to_float(row.get("chase_pct")),
                    "zone": str(row.get("zone") or "NONE"),
                    "input_state": str(row.get("input_state") or "unknown"),
                }
            )

    rng = random.Random(args.seed)
    for market, rows in list(candidates_by_market.items()):
        rows.sort(key=lambda r: float(r["ts"]))
        dedup_rows: list[dict[str, Any]] = []
        last_ts = -1e18
        min_gap = max(0.0, float(args.candidate_min_gap_sec))
        for r in rows:
            ts = float(r["ts"])
            if ts - last_ts < min_gap:
                continue
            dedup_rows.append(r)
            last_ts = ts
        max_n = int(args.max_candidates_per_market)
        if max_n > 0 and len(dedup_rows) > max_n:
            # 시간대 bias 완화를 위해 무작위 샘플링 후 시계열 정렬
            dedup_rows = sorted(rng.sample(dedup_rows, max_n), key=lambda x: float(x["ts"]))
        candidates_by_market[market] = dedup_rows

    out_rows: list[dict[str, Any]] = []
    for idx, (market, cands) in enumerate(candidates_by_market.items(), start=1):
        candles = _fetch_candles_1m(
            market=market,
            total_count=max(600, int(args.minutes_per_market)),
            pause_sec=args.pause_sec,
            max_retries=args.max_retries,
            backoff_sec=args.backoff_sec,
        )
        close = [_to_float(c.get("trade_price")) or 0.0 for c in candles]
        ts_arr = [(_to_float(c.get("timestamp")) or 0.0) / 1000.0 for c in candles]
        if len(candles) < 120:
            print(f"[{idx}/{len(candidates_by_market)}] {market} candles too short={len(candles)}")
            continue
        for cand in cands:
            target_ts = float(cand["ts"])
            i = bisect.bisect_right(ts_arr, target_ts) - 1
            if i < 0 or i + 60 >= len(close):
                continue
            cur = close[i]
            if cur <= 0:
                continue
            fwd_ret_30m = _pct(close[i + 30], cur)
            fwd_ret_60m = _pct(close[i + 60], cur)
            fwd_mdd_60m = _future_mdd(cur, close[i + 1 : i + 61])
            if fwd_ret_60m is None or fwd_mdd_60m is None:
                continue
            label_win = int(
                fwd_ret_60m >= float(args.label_ret_60m)
                and fwd_mdd_60m >= -abs(float(args.label_max_dd_60m))
            )
            out_rows.append(
                {
                    "entry_ts": target_ts,
                    "market": market,
                    "entry_trigger": cand["entry_trigger"],
                    "rvi": cand["rvi"],
                    "pa": cand["pa"],
                    "obp": cand["obp"],
                    "best_share": cand["best_share"],
                    "spread_pct": cand["spread_pct"],
                    "zone": cand["zone"],
                    "entry_hour_kst": int((target_ts // 3600) % 24),
                    "exit_event_count": 0,
                    "exit_reasons": "weak_label",
                    "label_net_pnl_krw": None,
                    "label_first_exit_pnl_pct": fwd_ret_30m,
                    "label_sum_exit_pnl_pct": fwd_ret_60m,
                    "label_win": label_win,
                    "label_has_net_krw": 0,
                    "chase_pct": cand["chase_pct"],
                    "confirm_rvi_required": None,
                    "confirm_cond_breakout": 0,
                    "confirm_cond_rvi": 0,
                    "confirm_cond_obp": 0,
                    "confirm_cond_pct": 0,
                    "pct_change_60s": cand["pct_change_60s"],
                    "trade_imbalance": cand["trade_imbalance"],
                    "trade_imbalance_raw": cand["trade_imbalance_raw"],
                    "input_state": cand["input_state"],
                    "minutes_since_last_entry_market": None,
                    "near_spike_age_sec": 0.0,
                    "pre_skip_120s": 0,
                    "pre_skip_rvi_low_120s": 0,
                    "pre_skip_spread_high_120s": 0,
                    "pre_skip_trade_imbalance_low_120s": 0,
                    "pre_skip_pullback_imbalance_low_120s": 0,
                    "weak_source": cand["source"],
                    "weak_reason": cand["reason"],
                    "weak_fwd_ret_60m": fwd_ret_60m,
                    "weak_fwd_mdd_60m": fwd_mdd_60m,
                }
            )
        print(f"[{idx}/{len(candidates_by_market)}] {market} candidates={len(cands)}")

    fieldnames = [
        "entry_ts",
        "market",
        "entry_trigger",
        "rvi",
        "pa",
        "obp",
        "best_share",
        "spread_pct",
        "zone",
        "entry_hour_kst",
        "exit_event_count",
        "exit_reasons",
        "label_net_pnl_krw",
        "label_first_exit_pnl_pct",
        "label_sum_exit_pnl_pct",
        "label_win",
        "label_has_net_krw",
        "chase_pct",
        "confirm_rvi_required",
        "confirm_cond_breakout",
        "confirm_cond_rvi",
        "confirm_cond_obp",
        "confirm_cond_pct",
        "pct_change_60s",
        "trade_imbalance",
        "trade_imbalance_raw",
        "input_state",
        "minutes_since_last_entry_market",
        "near_spike_age_sec",
        "pre_skip_120s",
        "pre_skip_rvi_low_120s",
        "pre_skip_spread_high_120s",
        "pre_skip_trade_imbalance_low_120s",
        "pre_skip_pullback_imbalance_low_120s",
        "weak_source",
        "weak_reason",
        "weak_fwd_ret_60m",
        "weak_fwd_mdd_60m",
    ]
    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.out_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for row in out_rows:
            w.writerow(row)

    pos = sum(1 for r in out_rows if int(r.get("label_win") or 0) == 1)
    print(f"saved={args.out_csv} rows={len(out_rows)} pos={pos} neg={len(out_rows)-pos}")


if __name__ == "__main__":
    main()
