from __future__ import annotations

import argparse
import time
from pathlib import Path

from report_entry_trigger_performance import load_entries, load_exits, match_trades, summarize


def _parse_windows(raw: str) -> list[float]:
    out: list[float] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            hours = float(token)
        except ValueError:
            continue
        if hours > 0:
            out.append(hours)
    return out or [24.0, 48.0]


def _filter_since(
    entries, exits, hours: float
) -> tuple[list, list]:
    cutoff = time.time() - (hours * 3600.0)
    return (
        [e for e in entries if e.ts >= cutoff],
        [x for x in exits if x.ts >= cutoff],
    )


def _overall_metrics(summary: dict[str, dict]) -> dict[str, float]:
    trades = 0
    win_numer = 0.0
    pnl_weighted = 0.0
    stop_loss_count = 0
    reason_counts = summary.get("_reason_counts", {})
    for key, row in summary.items():
        if key.startswith("_"):
            continue
        t = int(row.get("trades", 0))
        if t <= 0:
            continue
        trades += t
        win_numer += (float(row.get("win_rate_pct", 0.0)) * t)
        pnl_weighted += (float(row.get("avg_pnl_pct", 0.0)) * t)
    for reason_key, cnt in reason_counts.items():
        if ":stop_loss" in reason_key:
            stop_loss_count += int(cnt)
    if trades == 0:
        return {
            "trades": 0.0,
            "win_rate_pct": 0.0,
            "avg_pnl_pct": 0.0,
            "stop_loss_ratio": 0.0,
        }
    return {
        "trades": float(trades),
        "win_rate_pct": win_numer / trades,
        "avg_pnl_pct": pnl_weighted / trades,
        "stop_loss_ratio": stop_loss_count / trades,
    }


def _recommend(metrics_24h: dict[str, float], metrics_48h: dict[str, float]) -> tuple[str, str]:
    # Prefer recent behavior first; use 48h as stabilizer.
    m = metrics_24h if metrics_24h["trades"] >= 5 else metrics_48h
    if m["trades"] < 5:
        return "balanced", "표본 수가 부족하여 중립 프리셋 권장"
    if m["avg_pnl_pct"] < -0.30 or m["stop_loss_ratio"] > 0.65:
        return "conservative", "평균 손익/손절 비중이 불리하여 보수 프리셋 권장"
    if (
        m["avg_pnl_pct"] > 0.20
        and m["win_rate_pct"] >= 45.0
        and m["stop_loss_ratio"] < 0.50
    ):
        return "aggressive", "승률/평균 손익이 양호하여 공격 프리셋 확장 가능"
    return "balanced", "성과가 과도하게 좋거나 나쁘지 않아 중립 프리셋 유지 권장"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Auto recommendation for aggressive/balanced/conservative preset."
    )
    parser.add_argument(
        "--decisions",
        type=Path,
        default=Path("upbit_agent_v6/logs/decisions.jsonl"),
    )
    parser.add_argument(
        "--trades",
        type=Path,
        default=Path("upbit_agent_v6/logs/trades.jsonl"),
    )
    parser.add_argument(
        "--monitor-events",
        type=Path,
        default=Path("Monitoring_agent/logs/monitor_events.jsonl"),
    )
    parser.add_argument(
        "--windows",
        type=str,
        default="24,48",
        help="Comma-separated hour windows, e.g. 24,48",
    )
    args = parser.parse_args()

    entries = load_entries(args.decisions, args.trades)
    exits = load_exits(args.monitor_events)
    windows = _parse_windows(args.windows)

    print("=== Preset Recommendation Report ===")
    print(f"source entries={len(entries)} exits={len(exits)} windows={windows}")

    metrics_by_window: dict[float, dict[str, float]] = {}
    for hours in windows:
        e_win, x_win = _filter_since(entries, exits, hours)
        matched = match_trades(e_win, x_win)
        summary = summarize(matched)
        metrics = _overall_metrics(summary)
        metrics_by_window[hours] = metrics
        print(
            "[{}h] trades={} win_rate={:.1f}% avg_pnl={:.3f}% stop_loss_ratio={:.1f}%".format(
                int(hours),
                int(metrics["trades"]),
                metrics["win_rate_pct"],
                metrics["avg_pnl_pct"],
                metrics["stop_loss_ratio"] * 100.0,
            )
        )

    m24 = metrics_by_window.get(24.0, {"trades": 0.0, "win_rate_pct": 0.0, "avg_pnl_pct": 0.0, "stop_loss_ratio": 0.0})
    m48 = metrics_by_window.get(48.0, m24)
    preset, reason = _recommend(m24, m48)
    print("---")
    print(f"recommended_preset={preset}")
    print(f"reason={reason}")
    print(f"run: ./scripts/run_{preset}.sh both")


if __name__ == "__main__":
    main()

