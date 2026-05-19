from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
from typing import Any

import numpy as np


def _to_float(v: str | None) -> float | None:
    try:
        if v in (None, "", "None"):
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _to_int(v: str | None) -> int | None:
    f = _to_float(v)
    return int(f) if f is not None else None


def _has_stop_loss(exit_reasons: str | None) -> bool:
    if not exit_reasons:
        return False
    return "stop_loss" in str(exit_reasons).split(",")


def _load_rows(path: Path, allowed_triggers: set[str]) -> list[dict[str, Any]]:
    if not path.exists():
        raise SystemExit(f"dataset not found: {path}")
    out: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            trig = str(row.get("entry_trigger", "unknown"))
            if allowed_triggers and trig not in allowed_triggers:
                continue
            win = _to_int(row.get("label_win"))
            sum_exit = _to_float(row.get("label_sum_exit_pnl_pct"))
            net_krw = _to_float(row.get("label_net_pnl_krw"))
            if win is None and sum_exit is None and net_krw is None:
                continue
            out.append(
                {
                    "entry_trigger": trig,
                    "label_win": win,
                    "label_sum_exit_pnl_pct": sum_exit,
                    "label_net_pnl_krw": net_krw,
                    "has_stop_loss": _has_stop_loss(row.get("exit_reasons")),
                    "rvi": _to_float(row.get("rvi")),
                    "obp": _to_float(row.get("obp")),
                    "pa": _to_float(row.get("pa")),
                    "spread_pct": _to_float(row.get("spread_pct")),
                    "trade_imbalance": _to_float(row.get("trade_imbalance")),
                    "chase_pct": _to_float(row.get("chase_pct")),
                    "pct_change_60s": _to_float(row.get("pct_change_60s")),
                    "pre_skip_120s": _to_float(row.get("pre_skip_120s")),
                }
            )
    return out


def _band_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "n": 0,
            "win_rate_pct": None,
            "avg_sum_exit_pnl_pct": None,
            "net_pnl_krw_sum": None,
            "stop_loss_ratio": None,
        }
    wins = [r["label_win"] for r in rows if r["label_win"] is not None]
    sum_exit_vals = [r["label_sum_exit_pnl_pct"] for r in rows if r["label_sum_exit_pnl_pct"] is not None]
    net_vals = [r["label_net_pnl_krw"] for r in rows if r["label_net_pnl_krw"] is not None]
    stop_loss_n = sum(1 for r in rows if r.get("has_stop_loss"))
    return {
        "n": n,
        "win_rate_pct": (100.0 * sum(wins) / len(wins)) if wins else None,
        "avg_sum_exit_pnl_pct": (100.0 * float(np.mean(sum_exit_vals))) if sum_exit_vals else None,
        "net_pnl_krw_sum": float(np.sum(net_vals)) if net_vals else None,
        "stop_loss_ratio": float(stop_loss_n / n),
    }


def _quantile_bands(values: list[float], bins: int) -> list[tuple[float, float]]:
    if not values:
        return []
    qs = np.linspace(0.0, 1.0, bins + 1)
    edges = sorted(set(float(np.quantile(values, q)) for q in qs))
    if len(edges) < 2:
        x = edges[0]
        return [(x, x)]
    return [(edges[i], edges[i + 1]) for i in range(len(edges) - 1)]


def _analyze_feature(
    rows: list[dict[str, Any]], feature: str, bins: int, min_samples: int
) -> dict[str, Any]:
    vals = [float(r[feature]) for r in rows if r.get(feature) is not None]
    bands = _quantile_bands(vals, bins=bins)
    out_bands: list[dict[str, Any]] = []
    for i, (lo, hi) in enumerate(bands):
        if i < len(bands) - 1:
            picked = [r for r in rows if r.get(feature) is not None and lo <= float(r[feature]) < hi]
            label = f"[{lo:.6g}, {hi:.6g})"
        else:
            picked = [r for r in rows if r.get(feature) is not None and lo <= float(r[feature]) <= hi]
            label = f"[{lo:.6g}, {hi:.6g}]"
        metrics = _band_metrics(picked)
        out_bands.append(
            {
                "band": label,
                "lo": lo,
                "hi": hi,
                **metrics,
            }
        )
    eligible = [b for b in out_bands if int(b["n"]) >= min_samples and b["avg_sum_exit_pnl_pct"] is not None]
    if not eligible:
        # Fallback for sparse live labels: keep the view informative with looser sample floor.
        eligible = [
            b for b in out_bands if int(b["n"]) >= max(3, min_samples // 2) and b["avg_sum_exit_pnl_pct"] is not None
        ]
    best = max(eligible, key=lambda x: float(x["avg_sum_exit_pnl_pct"])) if eligible else None
    worst = min(eligible, key=lambda x: float(x["avg_sum_exit_pnl_pct"])) if eligible else None
    return {
        "feature": feature,
        "bands": out_bands,
        "best_band_by_avg_sum_exit_pnl_pct": best,
        "worst_band_by_avg_sum_exit_pnl_pct": worst,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Entry feature band insights for EV-focused tuning")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("upbit_agent_v6/logs/ml_entry_dataset.csv"),
    )
    parser.add_argument(
        "--allowed-triggers",
        type=str,
        default="pullback",
        help="CSV triggers (e.g. pullback or pullback,breakout)",
    )
    parser.add_argument(
        "--bins",
        type=int,
        default=5,
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=12,
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("upbit_agent_v6/logs/entry_feature_insights.json"),
    )
    args = parser.parse_args()

    allowed = {t.strip() for t in str(args.allowed_triggers).split(",") if t.strip()}
    rows = _load_rows(args.dataset, allowed)
    if len(rows) < 20:
        raise SystemExit(f"not enough rows: {len(rows)}")

    features = [
        "rvi",
        "obp",
        "pa",
        "spread_pct",
        "trade_imbalance",
        "chase_pct",
        "pct_change_60s",
        "pre_skip_120s",
    ]
    feature_reports = [
        _analyze_feature(rows, feat, bins=max(3, int(args.bins)), min_samples=max(3, int(args.min_samples)))
        for feat in features
    ]

    overall = _band_metrics(rows)
    report = {
        "dataset": str(args.dataset),
        "allowed_triggers": sorted(allowed) if allowed else [],
        "rows": len(rows),
        "overall": overall,
        "features": feature_reports,
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    with args.out_json.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=True, indent=2)

    print("=== Entry Feature Insights ===")
    print(
        "rows={} win_rate={} avg_sum_exit_pnl_pct={} stop_loss_ratio={}".format(
            report["rows"],
            None if overall["win_rate_pct"] is None else round(float(overall["win_rate_pct"]), 2),
            None
            if overall["avg_sum_exit_pnl_pct"] is None
            else round(float(overall["avg_sum_exit_pnl_pct"]), 4),
            None if overall["stop_loss_ratio"] is None else round(float(overall["stop_loss_ratio"]), 4),
        )
    )
    for fr in feature_reports:
        best = fr.get("best_band_by_avg_sum_exit_pnl_pct")
        worst = fr.get("worst_band_by_avg_sum_exit_pnl_pct")
        print(f"[{fr['feature']}]")
        print(f"  best={best}")
        print(f"  worst={worst}")
    print(f"saved={args.out_json}")


if __name__ == "__main__":
    main()
