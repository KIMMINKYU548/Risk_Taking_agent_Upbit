from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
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
            # Upbit 공용 API 호출량 제한(429) 및 일시적 5xx 오류는 백오프로 재시도.
            if err.code in (429, 500, 502, 503, 504):
                sleep_s = backoff_sec * (2 ** (attempt - 1))
                time.sleep(min(20.0, sleep_s))
                continue
            raise


def fetch_krw_markets(max_retries: int, backoff_sec: float) -> list[str]:
    rows = _http_get_json(
        f"{UPBIT_API_BASE}/v1/market/all",
        {"isDetails": "false"},
        max_retries=max_retries,
        backoff_sec=backoff_sec,
    )
    markets = [str(r.get("market")) for r in rows if str(r.get("market", "")).startswith("KRW-")]
    return sorted(set(markets))


def fetch_candles_1m(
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
        # Upbit to 파라미터는 해당 시각 이전 데이터 조회에 사용된다.
        to_param = str(oldest_utc)
        time.sleep(max(0.0, pause_sec))

    # newest-first -> oldest-first, dedupe by timestamp
    dedup: dict[int, dict[str, Any]] = {}
    for row in out:
        ts = row.get("timestamp")
        if ts is None:
            continue
        try:
            dedup[int(ts)] = row
        except (TypeError, ValueError):
            continue
    candles = [dedup[k] for k in sorted(dedup.keys())]
    return candles


def _pct(a: float, b: float) -> float | None:
    if b == 0:
        return None
    return (a - b) / b


def _window_stats(prices: list[float]) -> tuple[float | None, float | None]:
    if not prices:
        return None, None
    pmax = max(prices)
    pmin = min(prices)
    if prices[-1] == 0:
        vr = None
    else:
        vr = (pmax - pmin) / prices[-1]
    if pmax == 0:
        mdd = None
    else:
        mdd = (pmin / pmax) - 1.0
    return vr, mdd


def _future_mdd(cur_price: float, future_prices: list[float]) -> float | None:
    if not future_prices or cur_price <= 0:
        return None
    low = min(future_prices)
    return (low / cur_price) - 1.0


def _safe_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        x = float(v)
        if math.isfinite(x):
            return x
    except (TypeError, ValueError):
        return None
    return None


def build_rows_for_market(
    market: str,
    candles: list[dict[str, Any]],
    label_ret_30m: float,
    label_ret_60m: float,
    label_max_dd_30m: float,
    label_max_dd_60m: float,
    label_chop_min_range_60m: float,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    close = [_safe_float(c.get("trade_price")) or 0.0 for c in candles]
    volume = [_safe_float(c.get("candle_acc_trade_volume")) or 0.0 for c in candles]
    value = [_safe_float(c.get("candle_acc_trade_price")) or 0.0 for c in candles]
    ts_ms = [int(_safe_float(c.get("timestamp")) or 0.0) for c in candles]

    for i in range(len(candles)):
        cur_close = close[i]
        if cur_close <= 0:
            continue

        def ret_n(n: int) -> float | None:
            if i - n < 0:
                return None
            return _pct(cur_close, close[i - n])

        win30 = close[max(0, i - 29) : i + 1]
        win60 = close[max(0, i - 59) : i + 1]
        range_30m, mdd_30m = _window_stats(win30)
        range_60m, mdd_60m = _window_stats(win60)
        vol_win30 = volume[max(0, i - 29) : i + 1]
        vol_mean = (sum(vol_win30) / len(vol_win30)) if vol_win30 else 0.0
        vol_z_30m = ((volume[i] - vol_mean) / vol_mean) if vol_mean > 0 else None

        fwd_ret_30m = None
        fwd_ret_60m = None
        fwd_mdd_30m = None
        fwd_mdd_60m = None
        fwd_range_60m = None

        if i + 30 < len(close):
            fwd_ret_30m = _pct(close[i + 30], cur_close)
            fwd_mdd_30m = _future_mdd(cur_close, close[i + 1 : i + 31])
        if i + 60 < len(close):
            fwd_ret_60m = _pct(close[i + 60], cur_close)
            future_60 = close[i + 1 : i + 61]
            fwd_mdd_60m = _future_mdd(cur_close, future_60)
            fwd_range_60m, _ = _window_stats(future_60)

        label_uptrend_30m = None
        if fwd_ret_30m is not None and fwd_mdd_30m is not None:
            label_uptrend_30m = int(
                fwd_ret_30m >= label_ret_30m and fwd_mdd_30m >= -abs(label_max_dd_30m)
            )

        label_uptrend_60m = None
        if fwd_ret_60m is not None and fwd_mdd_60m is not None:
            label_uptrend_60m = int(
                fwd_ret_60m >= label_ret_60m and fwd_mdd_60m >= -abs(label_max_dd_60m)
            )

        label_choppy_uptrend_60m = None
        if (
            label_uptrend_60m is not None
            and fwd_range_60m is not None
        ):
            label_choppy_uptrend_60m = int(
                label_uptrend_60m == 1 and fwd_range_60m >= label_chop_min_range_60m
            )

        ts = ts_ms[i] / 1000.0
        hour_kst = int((ts + 9 * 3600) // 3600) % 24
        rows.append(
            {
                "ts": ts,
                "market": market,
                "open": _safe_float(candles[i].get("opening_price")),
                "high": _safe_float(candles[i].get("high_price")),
                "low": _safe_float(candles[i].get("low_price")),
                "close": cur_close,
                "volume": volume[i],
                "value": value[i],
                "hour_kst": hour_kst,
                "ret_1m": ret_n(1),
                "ret_5m": ret_n(5),
                "ret_15m": ret_n(15),
                "ret_30m": ret_n(30),
                "ret_60m": ret_n(60),
                "range_30m": range_30m,
                "range_60m": range_60m,
                "mdd_30m": mdd_30m,
                "mdd_60m": mdd_60m,
                "vol_z_30m": vol_z_30m,
                "fwd_ret_30m": fwd_ret_30m,
                "fwd_ret_60m": fwd_ret_60m,
                "fwd_mdd_30m": fwd_mdd_30m,
                "fwd_mdd_60m": fwd_mdd_60m,
                "fwd_range_60m": fwd_range_60m,
                "label_uptrend_30m": label_uptrend_30m,
                "label_uptrend_60m": label_uptrend_60m,
                "label_choppy_uptrend_60m": label_choppy_uptrend_60m,
            }
        )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Build segment feature store from all KRW markets")
    parser.add_argument("--markets", type=str, default="", help="CSV markets. empty=all KRW")
    parser.add_argument("--max-markets", type=int, default=0, help="0 means no limit")
    parser.add_argument("--minutes-per-market", type=int, default=1800, help="1m candle count")
    parser.add_argument("--pause-sec", type=float, default=0.07, help="request pause per chunk")
    parser.add_argument("--max-retries", type=int, default=6, help="HTTP 재시도 횟수")
    parser.add_argument("--backoff-sec", type=float, default=0.5, help="HTTP 재시도 초기 백오프(초)")
    parser.add_argument(
        "--out-csv",
        type=Path,
        default=Path("upbit_agent_v6/logs/segment_feature_store.csv"),
    )
    parser.add_argument("--label-ret-30m", type=float, default=0.010)
    parser.add_argument("--label-ret-60m", type=float, default=0.020)
    parser.add_argument("--label-max-dd-30m", type=float, default=0.015)
    parser.add_argument("--label-max-dd-60m", type=float, default=0.020)
    parser.add_argument("--label-chop-min-range-60m", type=float, default=0.020)
    args = parser.parse_args()

    if args.markets.strip():
        markets = [m.strip() for m in args.markets.split(",") if m.strip()]
    else:
        markets = fetch_krw_markets(max_retries=args.max_retries, backoff_sec=args.backoff_sec)

    if args.max_markets > 0:
        markets = markets[: args.max_markets]

    all_rows: list[dict[str, Any]] = []
    print(f"markets={len(markets)} minutes_per_market={args.minutes_per_market}")
    for idx, market in enumerate(markets, start=1):
        try:
            candles = fetch_candles_1m(
                market=market,
                total_count=max(120, args.minutes_per_market),
                pause_sec=args.pause_sec,
                max_retries=args.max_retries,
                backoff_sec=args.backoff_sec,
            )
            rows = build_rows_for_market(
                market=market,
                candles=candles,
                label_ret_30m=args.label_ret_30m,
                label_ret_60m=args.label_ret_60m,
                label_max_dd_30m=args.label_max_dd_30m,
                label_max_dd_60m=args.label_max_dd_60m,
                label_chop_min_range_60m=args.label_chop_min_range_60m,
            )
            all_rows.extend(rows)
            print(f"[{idx}/{len(markets)}] {market} candles={len(candles)} rows={len(rows)}")
        except Exception as err:
            print(f"[{idx}/{len(markets)}] {market} failed: {err}")

    fieldnames = [
        "ts",
        "market",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "value",
        "hour_kst",
        "ret_1m",
        "ret_5m",
        "ret_15m",
        "ret_30m",
        "ret_60m",
        "range_30m",
        "range_60m",
        "mdd_30m",
        "mdd_60m",
        "vol_z_30m",
        "fwd_ret_30m",
        "fwd_ret_60m",
        "fwd_mdd_30m",
        "fwd_mdd_60m",
        "fwd_range_60m",
        "label_uptrend_30m",
        "label_uptrend_60m",
        "label_choppy_uptrend_60m",
    ]
    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.out_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in all_rows:
            writer.writerow(row)

    n30 = sum(1 for r in all_rows if r.get("label_uptrend_30m") == 1)
    n60 = sum(1 for r in all_rows if r.get("label_uptrend_60m") == 1)
    nch = sum(1 for r in all_rows if r.get("label_choppy_uptrend_60m") == 1)
    print(f"saved={args.out_csv} rows={len(all_rows)}")
    print(f"label_uptrend_30m_pos={n30} label_uptrend_60m_pos={n60} label_choppy_uptrend_60m_pos={nch}")
    print(f"generated_at_utc={dt.datetime.now(dt.timezone.utc).isoformat()}")


if __name__ == "__main__":
    main()
