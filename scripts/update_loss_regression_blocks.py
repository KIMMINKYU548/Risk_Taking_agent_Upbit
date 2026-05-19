from __future__ import annotations

import argparse
import csv
import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Any


def _to_float(v: Any) -> float | None:
    try:
        if v in (None, "", "None"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_int(v: Any) -> int | None:
    f = _to_float(v)
    return int(f) if f is not None else None


def _score_row(row: dict[str, str]) -> tuple[float | None, int | None]:
    # 1순위: net_pnl_krw, 2순위: sum_exit_pnl_pct
    net = _to_float(row.get("label_net_pnl_krw"))
    if net is not None:
        win = 1 if net > 0 else 0
        return net, win
    pnl_pct = _to_float(row.get("label_sum_exit_pnl_pct"))
    if pnl_pct is not None:
        win = 1 if pnl_pct > 0 else 0
        # KRW 손익이 없을 때는 pct를 대체 점수로 사용
        return pnl_pct, win
    win = _to_int(row.get("label_win"))
    if win is not None:
        return float(win), win
    return None, None


def main() -> None:
    p = argparse.ArgumentParser(description="손실 회귀 기반 시나리오/시간대 블록 자동 생성")
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument(
        "--out-json",
        type=Path,
        default=Path("upbit_agent_v6/config/loss_regression_blocks.json"),
    )
    p.add_argument("--min-n-scenario", type=int, default=8)
    p.add_argument("--min-n-hour", type=int, default=10)
    p.add_argument("--max-win-rate-pct", type=float, default=38.0)
    p.add_argument("--max-avg-pnl-pct", type=float, default=-0.20)
    p.add_argument(
        "--exclude-scenarios",
        nargs="*",
        default=[],
        help="블록에서 항상 제외할 시나리오 ID 목록 (새 exit 조건 검증 기간 등)",
    )
    args = p.parse_args()
    _exclude_set = set(args.exclude_scenarios or [])

    if not args.dataset.exists():
        raise SystemExit(f"dataset not found: {args.dataset}")

    by_scenario: dict[str, dict[str, float]] = defaultdict(lambda: {"n": 0, "win": 0, "score_sum": 0.0})
    by_hour: dict[int, dict[str, float]] = defaultdict(lambda: {"n": 0, "win": 0, "score_sum": 0.0})

    with args.dataset.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            score, win = _score_row(row)
            if score is None or win is None:
                continue
            sc = str(row.get("scenario_id", "") or "").strip()
            hr = _to_int(row.get("entry_hour_kst"))
            if not sc:
                sc = "UNKNOWN"
            by_scenario[sc]["n"] += 1
            by_scenario[sc]["win"] += win
            by_scenario[sc]["score_sum"] += score
            if hr is not None and 0 <= hr <= 23:
                by_hour[hr]["n"] += 1
                by_hour[hr]["win"] += win
                by_hour[hr]["score_sum"] += score

    blocked_scenarios: list[str] = []
    blocked_hours: list[int] = []
    scenario_metrics: list[dict[str, Any]] = []
    hour_metrics: list[dict[str, Any]] = []

    for sc, m in by_scenario.items():
        n = int(m["n"])
        if n <= 0:
            continue
        wr = float(m["win"]) / n * 100.0
        avg = float(m["score_sum"]) / n
        scenario_metrics.append({"scenario_id": sc, "n": n, "win_rate_pct": wr, "avg_score": avg})
        if n >= args.min_n_scenario and wr <= args.max_win_rate_pct and avg <= args.max_avg_pnl_pct:
            if sc in _exclude_set:
                continue  # 명시적 제외 목록 → 블록 건너뜀
            blocked_scenarios.append(sc)

    for hr, m in by_hour.items():
        n = int(m["n"])
        if n <= 0:
            continue
        wr = float(m["win"]) / n * 100.0
        avg = float(m["score_sum"]) / n
        hour_metrics.append({"hour": hr, "n": n, "win_rate_pct": wr, "avg_score": avg})
        if n >= args.min_n_hour and wr <= args.max_win_rate_pct and avg <= args.max_avg_pnl_pct:
            blocked_hours.append(int(hr))

    scenario_metrics.sort(key=lambda x: x["n"], reverse=True)
    hour_metrics.sort(key=lambda x: x["hour"])
    blocked_scenarios = sorted(set(blocked_scenarios))
    blocked_hours = sorted(set(blocked_hours))

    payload = {
        "generated_ts": time.time(),
        "dataset": str(args.dataset),
        "criteria": {
            "min_n_scenario": args.min_n_scenario,
            "min_n_hour": args.min_n_hour,
            "max_win_rate_pct": args.max_win_rate_pct,
            "max_avg_pnl_pct": args.max_avg_pnl_pct,
        },
        "blocked_scenarios": blocked_scenarios,
        "blocked_hours": blocked_hours,
        "scenario_metrics_top": scenario_metrics[:20],
        "hour_metrics": hour_metrics,
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(payload, ensure_ascii=True, indent=2))
    print(
        f"[loss_blocks] scenarios={len(blocked_scenarios)} hours={len(blocked_hours)} "
        f"saved={args.out_json}"
    )


if __name__ == "__main__":
    main()
