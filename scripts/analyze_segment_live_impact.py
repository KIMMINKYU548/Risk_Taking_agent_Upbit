from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any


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


def _to_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _bin_key(score: float) -> str:
    if score < 0.30:
        return "<0.30"
    if score < 0.38:
        return "0.30-0.38"
    if score < 0.52:
        return "0.38-0.52"
    if score < 0.65:
        return "0.52-0.65"
    return ">=0.65"


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze live impact of segment model scores")
    parser.add_argument("--hours", type=float, default=72.0)
    parser.add_argument(
        "--trades",
        type=Path,
        default=Path("upbit_agent_v6/logs/trades.jsonl"),
    )
    parser.add_argument(
        "--monitor",
        type=Path,
        default=Path("Monitoring_agent/logs/monitor_events.jsonl"),
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("upbit_agent_v6/logs/segment_live_impact_report.json"),
    )
    args = parser.parse_args()

    trades = _read_jsonl(args.trades)
    monitor = _read_jsonl(args.monitor)
    max_ts = max([_to_float(r.get("ts")) or 0.0 for r in trades + monitor], default=0.0)
    if max_ts <= 0.0:
        raise SystemExit("no ts found in logs")
    start_ts = max_ts - args.hours * 3600.0

    trades = [r for r in trades if (_to_float(r.get("ts")) or 0.0) >= start_ts]
    monitor = [r for r in monitor if (_to_float(r.get("ts")) or 0.0) >= start_ts]

    entries_by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in trades:
        market = str(row.get("market") or "")
        if not market:
            continue
        entries_by_market[market].append(row)
    for market in entries_by_market:
        entries_by_market[market].sort(key=lambda r: _to_float(r.get("ts")) or 0.0)

    sells_by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in monitor:
        if row.get("status") != "sell_sent":
            continue
        market = str(row.get("market") or "")
        if not market:
            continue
        sells_by_market[market].append(row)
    for market in sells_by_market:
        sells_by_market[market].sort(key=lambda r: _to_float(r.get("ts")) or 0.0)

    rows: list[dict[str, Any]] = []
    for market, ents in entries_by_market.items():
        sells = sells_by_market.get(market, [])
        for i, ent in enumerate(ents):
            st = _to_float(ent.get("ts")) or 0.0
            ed = _to_float(ents[i + 1].get("ts")) if i + 1 < len(ents) else float("inf")
            matched = [s for s in sells if st <= (_to_float(s.get("ts")) or 0.0) < ed]
            pnl_vals = [_to_float(s.get("pnl_pct")) for s in matched]
            pnl_vals = [v for v in pnl_vals if v is not None]
            pnl_sum = sum(pnl_vals) if pnl_vals else None
            score = _to_float(ent.get("segment_model_score"))
            rows.append(
                {
                    "market": market,
                    "entry_trigger": str(ent.get("entry_trigger") or "unknown"),
                    "segment_model_score": score,
                    "segment_order_budget_mult": _to_float(ent.get("segment_order_budget_mult")),
                    "pnl_sum": pnl_sum,
                }
            )

    scored = [r for r in rows if r["segment_model_score"] is not None and r["pnl_sum"] is not None]
    by_bin: dict[str, list[float]] = defaultdict(list)
    for r in scored:
        by_bin[_bin_key(float(r["segment_model_score"]))].append(float(r["pnl_sum"]))

    bin_stats = []
    for k in ["<0.30", "0.30-0.38", "0.38-0.52", "0.52-0.65", ">=0.65"]:
        vals = by_bin.get(k, [])
        if not vals:
            bin_stats.append({"bin": k, "n": 0, "avg_pnl_pct": None, "sum_pnl_pct": None})
            continue
        bin_stats.append(
            {
                "bin": k,
                "n": len(vals),
                "avg_pnl_pct": sum(vals) / len(vals),
                "sum_pnl_pct": sum(vals),
            }
        )

    # Recommendation: block below threshold if low-score bucket is clearly negative.
    threshold_candidates = [0.30, 0.35, 0.38, 0.42, 0.45]
    eval_rows = []
    for th in threshold_candidates:
        kept = [r for r in scored if float(r["segment_model_score"]) >= th]
        blocked = [r for r in scored if float(r["segment_model_score"]) < th]
        kept_pnl = [float(r["pnl_sum"]) for r in kept]
        blocked_pnl = [float(r["pnl_sum"]) for r in blocked]
        eval_rows.append(
            {
                "threshold": th,
                "kept_n": len(kept),
                "kept_avg_pnl_pct": (sum(kept_pnl) / len(kept_pnl)) if kept_pnl else None,
                "kept_sum_pnl_pct": sum(kept_pnl) if kept_pnl else None,
                "blocked_n": len(blocked),
                "blocked_avg_pnl_pct": (sum(blocked_pnl) / len(blocked_pnl)) if blocked_pnl else None,
            }
        )

    viable = [r for r in eval_rows if r["kept_n"] >= 10 and r["kept_sum_pnl_pct"] is not None]
    recommended = max(viable, key=lambda r: float(r["kept_sum_pnl_pct"])) if viable else None

    report = {
        "hours": args.hours,
        "entries": len(rows),
        "scored_with_pnl": len(scored),
        "bin_stats": bin_stats,
        "threshold_eval": eval_rows,
        "recommended_soft_block_threshold": (recommended["threshold"] if recommended else None),
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    with args.out_json.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=True, indent=2)

    print(
        "saved={} entries={} scored_with_pnl={} recommended_soft_block_threshold={}".format(
            args.out_json,
            len(rows),
            len(scored),
            report["recommended_soft_block_threshold"],
        )
    )
    print("bin_stats=", bin_stats)
    print("threshold_eval=", eval_rows)


if __name__ == "__main__":
    main()
